"""Excel statements (.xlsx, .xls) in, the same LoadedStatement as a PDF out.

A sheet already says which figure is in which column, so there is no layout to work out: find the heading
row, name its columns, and hand every row to the same row builder PDFs use (dates, amounts, reversals,
cheque numbers). The balance check then decides, as always.

    is_excel(path)                       -> by what is inside the file, never by its name
    load_excel(path, password, hint)     -> LoadedStatement (hint: Claude's column names, see layout_ai)
    sheet_text(path, password)           -> the sheet's top as Claude is shown it (hidden before it is sent)
    save_unlocked_excel(src, pw, dest)   -> a copy without its password

Transaction.page_no holds the sheet's row number (Statement.place says "row").
"""
from __future__ import annotations

import csv
import io
import re
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace

from analyser.details import read_details
from analyser.detect import UNKNOWN, detect_bank_from_text
from analyser.engine import MAX_SUSPECT_BREAKS, LoadedStatement
from analyser.excel_spread import BREAK, _date_text, join_rows
from analyser.layout_ai import MAX_LINES, LayoutHint, _hide
from analyser.model import Statement
from analyser.new_layout import (
    IFSC_BANKS,
    MIN_ROWS,
    bank_label,
    opening_to_check,
    pool_options,
    reader_section,
    trusted,
)
from analyser.profiles import load_profiles
from analyser.readers.generic import (
    OPENING_PATTERNS,
    ROUNDING,
    CellLine,
    RawRow,
    ReaderOptions,
    _add_row,
    _add_up_section_totals,
    _is_newest_first,
    _read_printed_totals,
    fill_rounded,
    sides_from_minus,
)
from analyser.readers.layout import field_for
from analyser.readers.parse import parse_amount, parse_date
from analyser.unlock import PasswordRequired, StatementError, WrongPassword
from analyser.verify import BalanceBreak, VerifyResult, settle_opening, verify

OLE, ZIP = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", b"PK\x03\x04"  # .xls (and any locked file), .xlsx
MAX_ROWS, MAX_COLS = 100_000, 200
MAX_UNPACKED = 300 * 1024 * 1024  # an .xlsx is a zip: what it may unpack to
MIN_SWAP_ROWS = 3  # fewer entries than this cannot prove that the headings are reversed

NOT_EXCEL = "This is not a real Excel file. Open it in Excel, save it as .xlsx, and send that."
TOO_LARGE = "This Excel file is too large to read. Download a shorter period and send that."
SEVERAL = ("This Excel file has more than one statement in it, each on its own sheet. "
           "Save each sheet as its own file and send those.")

# Other names for a column that our PDF list does not have. The whole heading must match ("Payments", not
# "Payment Mode"); a name that turns out to mean something else fails the balance check.
_UNIT = r"( (amt|amount|inr|rs))*$"
EXTRA_HEADINGS = [
    (r"^bal\b", "balance"),
    (r"^(withdraw\w*|wdls?|money out|outflow|payments?|sent|spent)" + _UNIT, "debit"),
    (r"^(deposit\w*|deps?|money in|inflow|receipts?|received)" + _UNIT, "credit"),
]
_NOTHING = re.compile(r"nill?|null|none|zero|n\.?/?a\.?|\W+", re.I)  # "no amount" written out
_CELL_REF = re.compile(rb'<(?:\w+:)?c\s[^>]*?\br="([A-Z]{1,3})(\d{1,7})"')
_SUMMARY = re.compile(r"\b(total|closing|carried|c/f|page)\b", re.I)

Row = list[str]


# ---------------------------------------------------------------- opening the file

def is_excel(path: str | Path) -> bool:
    try:
        with Path(path).open("rb") as f:
            head = f.read(8)
    except OSError:
        return False
    return head == OLE or head.startswith(ZIP) or _is_text_sheet(path)


# ---------------------------------------------------------------- ".xls" files that are text or a web page

def _is_text_sheet(path: str | Path) -> bool:
    """Some banks' ".xls" is a web page, Excel 2003's XML, or lines of tabs: Excel opens them all the same."""
    if Path(path).suffix.lower() not in (".xls", ".xlsx"):
        return False
    with Path(path).open("rb") as f:
        head = f.read(4096)
    if head.startswith(b"%PDF-"):
        return False
    return head.startswith((b"\xff\xfe", b"\xfe\xff")) or (b"\0" not in head and any(c in head for c in b"\t<,"))


class _Markup(HTMLParser):
    """The rows and cells of an HTML table, or of Excel 2003's XML (Row / Cell, with ss:Index for a gap)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[Row] = []
        self.in_cell = False
        self.skipping = False  # inside <style> or <script>
        self.pad = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script"):
            self.skipping = True
        elif tag in ("tr", "row"):
            self.rows.append([])
            self.in_cell, self.pad = False, 0
        elif tag in ("td", "th", "cell") and self.rows:
            given = dict(attrs)
            row = self.rows[-1]
            row += [""] * self.pad
            index = str(given.get("ss:index") or "")
            if index.isdigit():
                row += [""] * (min(int(index), MAX_COLS) - 1 - len(row))
            span = str(given.get("colspan") or "1")
            self.pad = min(int(span), MAX_COLS) - 1 if span.isdigit() else 0
            self.pad = max(self.pad, 0)
            row.append("")
            self.in_cell = True
        elif tag == "br":
            self.handle_data(" ")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag in ("style", "script"):
            self.skipping = False
        elif tag in ("td", "th", "cell"):
            self.in_cell = False

    def handle_data(self, data):
        if self.skipping:
            return
        if self.in_cell:
            self.rows[-1][-1] += data
        elif data.strip():  # words outside any table: often the customer's details
            self.rows.append([data])


def _text_rows(data: bytes) -> list[Row]:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = data.decode("utf-16", errors="replace")
    else:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("cp1252", errors="replace")
    if re.search(r"<(table|tr|\w*:?workbook)\b", text, re.I):
        parser = _Markup()
        parser.feed(re.sub(r"<(/?)(?:ss|x):(?=\w)", r"<\1", text))
        rows = parser.rows
    else:
        rows = list(csv.reader(io.StringIO(text), delimiter="\t" if "\t" in text else ","))
    return [[_text(c) for c in row] for row in rows]


def _unlocked(path: str | Path, password: str | None) -> bytes:
    """The file's bytes, decrypted when it is locked."""
    import msoffcrypto
    from msoffcrypto.exceptions import DecryptionError, InvalidKeyError

    data = Path(path).read_bytes()
    if not data.startswith(OLE):
        return data
    try:
        office = msoffcrypto.OfficeFile(io.BytesIO(data))
        if not office.is_encrypted():
            return data
    except Exception:  # an odd .xls: let the reader decide
        return data
    # Excel itself opens files locked with this one without asking
    for key in filter(None, (password, "VelvetSweatshop")):
        out = io.BytesIO()
        try:
            office.load_key(password=key)
            office.decrypt(out)
        except (InvalidKeyError, DecryptionError):
            continue
        except Exception:
            raise StatementError(NOT_EXCEL) from None
        if out.getvalue().startswith((OLE, ZIP)):  # a wrong password can also "work" and give rubbish
            return out.getvalue()
    if password:
        raise WrongPassword("Wrong password for this Excel file")
    raise PasswordRequired("This Excel file is password protected")


def save_unlocked_excel(src: str | Path, password: str | None, dest: str | Path) -> None:
    Path(dest).write_bytes(_unlocked(src, password))


def _column_number(letters: bytes) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + ch - 64
    return n


def _refuse_huge(data: bytes) -> None:
    """The reader lays a sheet out in full up to its last used cell, so one stray cell at the far end would
    take gigabytes: look at where the cells are first."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        if sum(i.file_size for i in z.infolist()) > MAX_UNPACKED:
            raise StatementError(TOO_LARGE)
        for name in z.namelist():
            if name.startswith("xl/worksheets/") and name.endswith(".xml"):
                for m in _CELL_REF.finditer(z.read(name)):
                    if int(m[2]) > MAX_ROWS or _column_number(m[1]) > MAX_COLS:
                        raise StatementError(TOO_LARGE)


def _text(value) -> str:
    """A cell as printed: dates day first, numbers without float noise, spaces tidied."""
    if isinstance(value, str):
        return " ".join(value.split())
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else format(Decimal(repr(value)), "f")
    if isinstance(value, (date, datetime)):
        return f"{value:%d-%m-%Y}"
    return str(value)


def read_sheets(path: str | Path, password: str | None = None) -> list[list[Row]]:
    """Every sheet as rows of cell texts ("" for an empty cell)."""
    from python_calamine import CalamineWorkbook

    data = _unlocked(path, password)
    if not data.startswith((OLE, ZIP)):
        try:
            rows = _text_rows(data) if _is_text_sheet(path) else []
        except (csv.Error, ValueError, AssertionError):
            rows = []
        if not rows:
            raise StatementError(NOT_EXCEL)
        if len(rows) > MAX_ROWS:
            raise StatementError(TOO_LARGE)
        return [rows]
    try:
        if data.startswith(ZIP):
            _refuse_huge(data)
        book = CalamineWorkbook.from_filelike(io.BytesIO(data))
        sheets = [[[_text(v) for v in row] for row in book.get_sheet_by_name(name).to_python(skip_empty_area=False)]
                  for name in book.sheet_names]
    except StatementError:
        raise
    except (KeyboardInterrupt, SystemExit, MemoryError):
        raise
    except BaseException:  # the reader is Rust: a broken file can surface as a panic, not an Exception
        raise StatementError(NOT_EXCEL) from None
    if any(len(rows) > MAX_ROWS for rows in sheets):
        raise StatementError(TOO_LARGE)
    return sheets


# ---------------------------------------------------------------- the table

Columns = dict[int, str]  # column number -> field


def find_columns(row: Row, rules: list[tuple[str, str]]) -> Columns | None:
    """The fields of a heading row; None when the row is not one."""
    if sum(1 for c in row if c) < 3:
        return None
    columns: Columns = {}
    for i, cell in enumerate(row):
        fld = field_for(cell, rules) if 0 < len(cell) <= 40 else "other"
        if fld == "drcr" and "drcr" in columns.values() and columns.get(i - 1) == "balance":
            fld = "balance"  # a second Dr/Cr column, right after the balance: the balance's own side
        elif fld == "other" or (fld != "description" and fld in columns.values()):
            continue
        columns[i] = fld
    got = set(columns.values())
    return columns if {"date", "balance"} <= got and ({"debit", "credit"} <= got or "amount" in got) else None


@dataclass
class Table:
    rows: list[RawRow] = field(default_factory=list)
    head: list[str] = field(default_factory=list)  # lines above the table
    foot: list[str] = field(default_factory=list)  # lines in and under it that are not entries
    below: list[str] = field(default_factory=list)  # those that may hold the account's details
    top: list[Row] = field(default_factory=list)  # the rows above the table, cell by cell
    opening: Decimal | None = None
    cut_dates: int = 0  # dates that go on in the row below ("01-Jul-20" / "26")
    wrapped: bool = False  # descriptions run onto rows of their own
    text_above: bool = False  # descriptions start above the row with the amounts


def _cells(row: Row, columns: Columns) -> dict[str, str]:
    out: dict[str, str] = {}
    for i, fld in columns.items():
        if i < len(row) and row[i]:
            out[fld] = f"{out[fld]} {row[i]}" if fld in out else row[i]
    if re.fullmatch(r"\d{5}(\.\d+)?", out.get("date", "")):  # Excel's own day number, left unformatted
        out["date"] = f"{date(1899, 12, 30) + timedelta(days=int(float(out['date']))):%d-%m-%Y}"
    # The side without money may hold anything: 0.00, "NIL", "--", "not applicable". No digit in it and an
    # amount on the other side: it is empty. (0 and 0.00 are read as the zero they are.)
    for fld, other in (("debit", "credit"), ("credit", "debit")):
        cell = out.get(fld, "")
        if cell and not re.search(r"\d", cell) and (_NOTHING.fullmatch(cell) or parse_amount(out.get(other, ""))):
            del out[fld]
    if _NOTHING.fullmatch(out.get("balance", "")):
        out["balance"] = "0.00"
    if out.get("cheque_no") in ("-", "0"):
        del out["cheque_no"]
    return out


def _raw(cells: dict[str, str], columns: Columns, number: int) -> RawRow:
    # A blank balance is left out: unknown, not zero (see _fill_blank_balances)
    return RawRow(cells={f: [CellLine(cells.get(f, ""), 0, 0)] for f in columns.values()
                         if f != "balance" or f in cells}, bounds={},
                  page_no=number, top=float(number))


def _has_money(cells: dict[str, str]) -> bool:
    return any(re.search(r"\d", cells.get(f, "")) and parse_amount(cells[f]) is not None
               for f in ("debit", "credit", "amount", "balance"))


def _value(cells: dict[str, str], fld: str) -> Decimal:
    return parse_amount(cells.get(fld, "")) or Decimal(0)


def _two_row_heading(row: Row, below: Row, rules: list[tuple[str, str]]) -> Columns | None:
    """A heading whose words run over two rows ("Withdrawal" above "Amount")."""
    if any(re.search(r"\d", c) for c in row + below) or min(sum(map(bool, row)), sum(map(bool, below))) < 3:
        return None
    width = max(len(row), len(below))
    up, down = row + [""] * (width - len(row)), below + [""] * (width - len(below))
    joined, alone = find_columns([f"{a} {b}".strip() for a, b in zip(up, down)], rules), find_columns(below, rules)
    # The row below can be a whole heading by itself: then this row is something else. "Amount | Amount" with
    # "Withdrawal | Deposit" above is not whole: only the two rows together say which is which
    # And one that leaves columns without their name ("Description" above, "date | (Dr) | (Cr) | Balance" below)
    more = joined and alone and len(joined) > len(alone) and alone.items() <= joined.items()
    return joined if not alone or more or "debit" in (joined or {}).values() and "debit" not in alone.values() else None


def _same_day(cells: dict[str, str], before: RawRow | None) -> str:
    """The date of an entry that has none, for a bank that prints a day's date once: the entry before's, and
    only when the balances show that this is an entry (it follows from the one before, or the reverse)."""
    if before is None or "date" in cells or "balance" not in cells or "balance" not in before.cells:
        return ""
    def amounts(get) -> set[Decimal]:
        return {abs(v) for f in ("debit", "credit", "amount") if (v := parse_amount(get(f)))}
    here, there = parse_amount(cells["balance"]), parse_amount(before.cells["balance"][0].text)
    if here is None or there is None:
        return ""
    known = amounts(lambda f: cells.get(f, "")) | amounts(lambda f: before.cells[f][0].text if f in before.cells else "")
    return before.cells["date"][0].text if abs(here - there) in known else ""


def read_spread_table(rows: list[Row], rules: list[tuple[str, str]]) -> Table:
    """The same for a sheet whose entries run over several rows each (excel_spread)."""
    table = Table()
    joined = join_rows(rows, lambda row: find_columns(row, rules))
    if joined is None:
        table.head = ["  ".join(c for c in row if c) for row in rows]
        return table
    table.top = rows[:joined.first_heading]
    table.head = ["  ".join(c for c in row if c) for row in table.top]
    table.text_above = joined.text_above
    for section in joined.sections:
        for entry in section.entries:
            cells = _cells(entry.cells, section.columns)
            row = _raw(cells, section.columns, entry.number)
            if "description" in cells:
                row.cells["description"] = [CellLine(text, 0, 0) for text in cells["description"].split(BREAK)]
            table.rows.append(row)
    table.foot = [re.sub(r"\s+", " ", " ".join(c for c in rows[i] if c)) for i in joined.unused]
    return table


def read_table(rows: list[Row], rules: list[tuple[str, str]]) -> Table:
    table, columns, last, skip = Table(), None, None, False
    for number, row in enumerate(rows, 1):
        if skip:  # the second row of a heading
            skip = False
            continue
        found = find_columns(row, rules)
        if not found and number < len(rows) and (found := _two_row_heading(row, rows[number], rules)):
            skip = True
        if found:  # the heading, or the heading printed again further down
            columns, last = found, None
            continue
        line = "  ".join(c for c in row if c)
        if columns is None:
            table.head.append(line)
            table.top.append(row)
            continue
        cells = _cells(row, columns)
        text = cells.get("description", "")
        if _has_money(cells) and not _SUMMARY.search(line) and not parse_date(cells.get("date", "")):
            when = cells.get("value_date", "") or _same_day(cells, table.rows[-1] if table.rows else None)
            if parse_date(when):
                cells["date"] = when
        if last is not None and not _has_money(cells) and cells.get("date"):
            before = last.cells["date"][0].text
            whole = _date_text([before, cells["date"]])
            table.cut_dates += bool(whole) and not _date_text([cells["date"]]) and parse_date(whole) != parse_date(before)
        if parse_date(cells.get("date", "")) and _has_money(cells):
            last = _raw(cells, columns, number)
            table.rows.append(last)
        elif last is not None and text.strip("- ") and [c for c in row if c] == [text]:
            table.wrapped = True
            last.cells["description"].append(CellLine(text, 0, 0))  # a description wrapped onto a row of its own
        else:
            last = None
            if OPENING_PATTERNS.search(line) and not table.rows and "balance" in cells:
                table.opening = parse_amount(cells["balance"])
            elif "balance" in cells and _has_money(cells) and not (_value(cells, "debit") and _value(cells, "credit")) and not _SUMMARY.search(line) and not OPENING_PATTERNS.search(line):
                table.rows.append(_raw(cells, columns, number))  # the row builder reports it: no readable date
            elif line:
                table.foot.append(re.sub(r"\s+", " ", line))
                # A dated row is part of an entry too
                if line != text and not parse_date(cells.get("date", "")):  # text only in the description column can be an entry's: names other people
                    table.below.append(line)
    return table


# ---------------------------------------------------------------- the statement

def _statement(tables: list[Table], header: str, bank: str, opt: ReaderOptions, swap: bool) -> tuple[Statement, VerifyResult]:
    st = Statement(bank=bank, source="excel", columns_swapped=swap, grouped_balance=opt.grouped_balance,
                   opening_balance=tables[0].opening)
    # A bank that cuts words where a line is full (ICICI) does so here too
    gap = "" if opt.description_join in ("auto", "") else " "
    rows = [replace(row, cells=dict(row.cells)) for table in tables for row in table.rows]
    if sides_from_minus(rows):
        st.columns_swapped = False  # a minus for money in: no heading is wrong
    for row in rows:
        row.cells["description"] = [CellLine(gap.join(ln.text for ln in row.cells.get("description", [])), 0, 0)]
        _add_row(st, row, opt)
    if swap:
        for t in st.transactions:
            t.debit, t.credit = t.credit, t.debit
    if _is_newest_first(st.transactions):
        st.transactions.reverse()
    _printed_figures(st, header, [line for t in tables for line in t.head], "\n".join(line for t in tables for line in t.foot), opt)
    fill_rounded(st, opt)
    if st.transactions:
        first = st.transactions[0]
        if (st.opening_balance is not None and first.balance is not None
                and abs(first.balance - first.amount - st.opening_balance) <= ROUNDING):
            st.opening_balance = None  # the bank's own rounding (SBI): taken from the first entry, as for a PDF
        if st.opening_balance is None and first.balance is not None:
            st.opening_balance = first.balance - first.amount
        st.period_from, st.period_to = first.date, st.transactions[-1].date
        _fill_blank_balances(st)
    return st, settle_opening(st, verify(st))


def _printed_figures(st: Statement, header: str, head: list[str], foot: str, opt: ReaderOptions) -> None:
    """Totals and balances the bank prints around the entries. A figure counts only on its label's own row: in
    a summary with its labels above its amounts, the first amount under "Closing Balance" is another one's."""
    def read(into: Statement, options: ReaderOptions, *texts: str) -> None:
        pages = [SimpleNamespace(extract_text=lambda text=text: text) for text in texts]
        _read_printed_totals(SimpleNamespace(pages=pages), into, options)

    own_opening = None
    if opt.totals_pattern:  # the bank's own pattern knows how its summary runs over the rows
        read(st, opt, header, foot)
        if opt.totals_per_section:  # several statements in one sheet, each with its own summary
            _add_up_section_totals([re.sub(r"[ ]+", " ", "\n".join([*head, foot]))], st, opt.totals_pattern)
        own_opening = st.printed_opening if "(?P<opening>" in opt.totals_pattern else None
    apart = Statement(bank=st.bank)
    read(apart, ReaderOptions(), *("\n|\n".join(text.splitlines()) for text in (header, foot)))
    if not opt.totals_pattern:
        st.printed_total_debit, st.printed_total_credit = apart.printed_total_debit, apart.printed_total_credit
        st.printed_returns = apart.printed_returns
    st.printed_opening, st.printed_closing = own_opening or apart.printed_opening, apart.printed_closing


def _fill_blank_balances(st: Statement) -> None:
    """Entries with no balance printed (some banks print it once a day) get the running one, only when the
    next printed balance proves it: otherwise they stay blank, and the balance check says so."""
    running, blank = st.opening_balance, []
    for t in st.transactions:
        if running is None:
            running = t.balance
            continue
        running += t.amount
        if t.balance is None:
            blank.append((t, running))
            continue
        if running == t.balance:
            for entry, balance in blank:
                entry.balance = balance
        running, blank = t.balance, []


# ---------------------------------------------------------------- whose account, at which bank

_END = r"(?=\s{2,}|\s*$)"
_NAMES = [re.compile(p, re.I | re.M) for p in (
    r"^\s*(?:name\s+of\s+(?:the\s+)?(?:account|a/c)?\s*(?:holder|customer)|(?:account|a/c)\s*(?:holder|title)"
    r"|primary\s+holder|customer)(?:'?s)?(?:\s+name)?\s*[:\-]+\s*(?P<h>.+?)" + _END,
    r"transactions?\s+list\s*-\s*(?P<h>.+?)\s*-\s*\d{9,18}\b",  # "Transactions List - NAME - 123456789012"
    r"\b\d{9,18}\s*(?:\(\s*INR\s*\)\s*)?-\s*(?P<h>[A-Z].+?)" + _END,  # "123456789012 ( INR ) - NAME"
)]
_NOT_A_NAME = re.compile(r"\d{3}|@|\b(bank|statement|account|branch|number|period|date|transactions?|details?|mobile|phone|email|nominee"
                         r"|name|type|code|address|ifsc|micr|id|currency)\b", re.I)
_ACCOUNT = re.compile(r"\b(?:account|acct|a/c)\b[^\d\n]{0,25}?(\d{0,6}[X*]{2,}\d{3,6}|\d{9,18})\b", re.I)


_NAME_LABEL = re.compile(r"(?:(?:account|a/c|customer)\s*(?:holder)?(?:'?s)?\s*name|account\s*holder|name)\s*[:\-]*", re.I)
_NUMBER_LABEL = re.compile(r"(?:account|a/c|acct)\.?\s*(?:number|no)\.?\s*[:\-]*", re.I)


def _under(label: re.Pattern, value: re.Pattern, top: list[Row]) -> str:
    """The value in the cell right under a label, for a bank that prints its details as a small table."""
    for row, below in zip(top, top[1:]):
        for i, cell in enumerate(row):
            if cell and label.fullmatch(cell) and i < len(below) and value.fullmatch(below[i]):
                return below[i]
    return ""


def _details(header: str, raw: dict | None, top: list[Row] = ()):
    """Name, account number and period. Labelled names first; a bank's own pattern (made for its PDF, where
    the name can be the first line) last, and never a title line."""
    # The bank's own patterns were made for its PDF, where words are one space apart
    found = read_details(re.sub(r"[ ]+(?::[ ]+(?=\S))?", " ", header) if raw else header, raw)
    more = (m.group("h") for p in _NAMES if (m := p.search(header)))
    under = _under(_NAME_LABEL, re.compile(r"[^\d:]{3,80}"), top)
    names = (re.sub(r"^(M/S|MS|MR|MRS)\.?\s+", "", re.sub(r"[\s:]+", " ", n).strip(" ,-"), flags=re.I)
             for n in (read_details(header).holder, *more, found.holder, under))
    found.holder = next((n for n in names if re.search(r"[A-Za-z]{2}", n) and not _NOT_A_NAME.search(n)), "")
    if not found.account_no and (m := _ACCOUNT.search(header)):
        found.account_no = m.group(1)
    found.account_no = found.account_no or _under(_NUMBER_LABEL, re.compile(r"\d{8,18}"), top)
    return found


def _bank_in_notes(notes: str) -> str:
    """The one bank named in the lines around the entries ("Within ICICI Bank"); "" for none or several."""
    names = {p.id: p.name for p in load_profiles()} | {n: n for n in IFSC_BANKS.values()}
    found = {}
    for bank, name in names.items():
        if re.search(rf"\b{re.escape(name)}\b", notes, re.I):
            found.setdefault(name.lower(), bank)
    return next(iter(found.values())) if len(found) == 1 else ""


def _read(tables: list[Table], header: str, bank: str, opt: ReaderOptions, unknown: bool = False) -> tuple[Statement, VerifyResult]:
    """As labelled; when that does not add up, the other ways banks write it, each kept only when every single
    balance then follows: entries posted together sharing one balance (a bank we don't know; for the others the
    profile says), and debit and credit exchanged (Axis's CSV prints the two headings the wrong way round)."""
    st, check = _statement(tables, header, bank, opt, swap=False)
    if not check.ok and unknown and not opt.grouped_balance:
        other, other_check = _statement(tables, header, bank, replace(opt, grouped_balance=True), swap=False)
        if trusted(other, other_check):
            return other, other_check
    if not check.ok and len(tables[0].rows) >= MIN_SWAP_ROWS:
        other, other_check = _statement(tables, header, bank, opt, swap=True)
        if trusted(other, other_check) and len(other.warnings) == 0:
            return other, other_check
    return st, check


def _unread(st: Statement, check: VerifyResult, tables: list[Table]) -> None:
    """Entries with an amount and a balance but no readable date were left out. When they stand together at the
    start or the end, the rest still adds up: count each as a row that does not, so it is never called complete."""
    skipped = {int(m.group(1)) for w in st.warnings if (m := re.match(r"page (\d+): row without a readable date", w))}
    known = {b.page_no for b in check.breaks}
    for table in tables:
        for row in table.rows:
            if row.page_no not in skipped - known:
                continue
            cells = {f: lines[0].text for f, lines in row.cells.items() if lines}
            balance = _value(cells, "balance")
            # Words or a piece of a date: an entry. Neither: the bank's own totals under the table
            entry = cells.get("description") or re.search(r"\d", cells.get("date", ""))
            if entry and balance and (_value(cells, "amount") or _value(cells, "debit") or _value(cells, "credit")):
                index = max(0, sum(t.page_no < row.page_no for t in st.transactions) - 1)
                check.breaks.append(BalanceBreak(index, row.page_no, "", "", balance, balance))
    check.breaks.sort(key=lambda b: b.index)


def load_excel(path: str | Path, password: str | None = None, hint: LayoutHint | None = None) -> LoadedStatement:
    """Read and balance-check. An unknown bank keeps the bank "unknown" unless every balance adds up.
    One row an entry first. When that does not add up, or shows signs of entries running over several rows,
    they are put together (excel_spread): kept when everything then adds up."""
    sheets, name = read_sheets(path, password), Path(path).name
    plain, tables = _load(sheets, name, hint, read_table)
    cut = any(t.cut_dates for t in tables)
    if plain.check.ok and not cut and not any(t.foot or t.wrapped for t in tables):
        return plain
    spread, spread_tables = _load(sheets, name, hint, read_spread_table)
    whole = spread.check.ok and not any("unreadable" in w for w in spread.statement.warnings)
    if not plain.check.ok or cut:
        if whole:
            return spread
        if cut:  # dates we know are wrong ("01-Jul-20" of 2026): not to be used
            plain.statement.bank, plain.new_layout = UNKNOWN, ""
        return plain
    if whole and len(spread.statement.transactions) > len(plain.statement.transactions):
        return spread  # one row an entry missed some of them
    # Both add up: the same figures with the text above the amounts too
    if whole and any(t.text_above for t in spread_tables) and _money(plain) == _money(spread):
        return spread
    return plain


def _money(loaded: LoadedStatement) -> list[tuple]:
    return [(t.debit, t.credit, t.balance) for t in loaded.statement.transactions]


def _load(sheets: list[list[Row]], name: str, hint: LayoutHint | None, read_rows) -> tuple[LoadedStatement, list[Table]]:
    # Every bank's heading names are tried: a cell under a heading can't be mistaken the way a PDF word can
    rules = (hint.options().extra_columns if hint else []) + pool_options()[0][1].extra_columns + EXTRA_HEADINGS
    read = [read_rows(rows, rules) for rows in sheets]
    tables = [t for t in read if t.rows]
    lines = [line for t in read for line in t.head] if tables else [
        "  ".join(c for c in row if c) for rows in sheets for row in rows[:MAX_LINES]]
    header = "\n".join(_with_colon(line) for line in lines)

    known = detect_bank_from_text(header, "").bank
    raw = next((p.raw for p in load_profiles() if p.id == known), None)
    details = _details(header, raw, [row for t in tables for row in t.top])
    if not details.holder and not details.account_no and any(t.below for t in tables):
        # Nothing above the table: the details are between or under the entries. General patterns only: a
        # bank's own can take the first line there is as the name
        header = "\n".join([header, *(_with_colon(line) for t in tables for line in t.below)])
        details = _details(header, None)
        if known == UNKNOWN:
            known = detect_bank_from_text(header, "").bank
            raw = next((p.raw for p in load_profiles() if p.id == known), None)
    if known == UNKNOWN and bank_label(header, known) == "New bank":
        named = _bank_in_notes("\n".join([header, *(line for t in tables for line in t.below)]))
        known = named if any(p.id == named for p in load_profiles()) else UNKNOWN
        raw = next((p.raw for p in load_profiles() if p.id == known), None)
    else:
        named = ""
    opt = ReaderOptions.from_profile(raw)
    if not tables:
        st = Statement(bank=known, source="excel", warnings=["No transaction table found"])
        return LoadedStatement(statement=st, check=verify(st), file_name=name, header=header), []

    bank = bank_label(header, known)
    if bank == "New bank" and named:
        bank = named
    if hint is not None and bank == "New bank":  # the IFSC code beats Claude's guess
        bank = hint.bank_name
    st, check = _read(tables, header, bank, opt, known == UNKNOWN)
    if len(tables) > 1 and not check.ok and all(_read([t], "", bank, opt, known == UNKNOWN)[1].ok for t in tables):
        raise StatementError(SEVERAL)
    _unread(st, check, tables)

    new_layout = ""
    if known == UNKNOWN or hint is not None:
        if trusted(st, check) or opening_to_check(st, check):
            new_layout = "claude" if hint is not None else "pool:excel"
        elif known == UNKNOWN and check.breaks and len(st.transactions) >= MIN_ROWS and len(check.breaks) <= max(
                MAX_SUSPECT_BREAKS, check.rows_checked // 5) and len(check.breaks) * 2 < check.rows_checked:
            # The columns are right, a few rows don't fit: a report that says which rows to check. Never
            # suspicious: we don't know this bank's file well enough to rule out our own reading.
            st.unplaced = sorted({b.page_no for b in check.breaks})
        elif known == UNKNOWN:
            st.bank = UNKNOWN
    # Ours comes from a label we know; Claude only sees x where the name is, and can point at the wrong line
    st.account_holder = details.holder or (hint.holder if hint else "")
    st.account_no, st.overdraft = details.account_no, details.overdraft
    st.period_from = details.period_from or (hint.period_from if hint else None) or st.period_from
    st.period_to = details.period_to or (hint.period_to if hint else None) or st.period_to
    used = hint.options() if hint else opt
    return LoadedStatement(statement=st, check=check, file_name=name, new_layout=new_layout, header=header,
                           suggested_profile={"reader": reader_section(used)} if new_layout else {},
                           reader_options=used), tables


def _with_colon(line: str) -> str:
    """A label and its value in cells of their own ("Account Name", "RAMESH"), joined the way a PDF prints
    them ("Account Name : RAMESH"), so the same patterns find them."""
    cells = line.split("  ")
    out = cells[0]
    for prev, cell in zip(cells, cells[1:]):
        out += "  " if prev.rstrip().endswith((":", "-")) or cell.lstrip().startswith((":", "-")) else "  :  "
        out += cell
    return out


# ---------------------------------------------------------------- what Claude is shown

def sheet_text(path: str | Path, password: str | None = None) -> str:
    """The top of the sheet with the most rows, in the form Claude gets a PDF page: [x=N] cells, one line a row
    (x is the column number times 100). Goes through hide_private before it is sent."""
    rows = max(read_sheets(path, password), key=len, default=[])
    return "\n".join(_lines(rows))


def _lines(rows: list[Row]) -> Iterator[str]:
    """From the first entry on, everything but dates is hidden here already, whatever the row looks like:
    hide_private finds the entries by dates and amounts as a PDF prints them, and number cells differ."""
    shown, entries = 0, False
    for row in rows:
        entries = entries or _looks_like_entry(row)
        cells = [f"[x={i * 100}] " + (_hide(_as_money(c), words=True) if entries else c.replace("[", "("))
                 for i, c in enumerate(row) if c]
        # hide_private keeps the words of a line naming the bank: no other cell may share that line
        alone = not entries and re.search(r"\bbank\b", " ".join(row), re.I)
        for line in (cells if alone else ["  ".join(cells)] if cells else []):
            if shown == MAX_LINES:
                return
            shown += 1
            yield line


def _looks_like_entry(row: Row) -> bool:
    cells = [c for c in row if c]
    dated = [c for c in cells if parse_date(c) or re.fullmatch(r"\d{5}", c)]
    return len(cells) >= 4 and bool(dated) and any(c not in dated and parse_amount(c) for c in cells)


def _as_money(cell: str) -> str:
    """4000 and 12345.5 as a PDF prints them (4000.00), so Claude and hide_private see an amount."""
    return f"{Decimal(cell):.2f}" if re.fullmatch(r"-?\d+(\.\d+)?", cell) else cell
