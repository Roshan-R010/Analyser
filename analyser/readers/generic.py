"""The generic reader: turns any text-based statement PDF into standard transactions.

How it works, page by page:
1. Find the transaction table's heading row and work out the columns.
   Pages without a heading reuse the columns from the previous page.
2. Split the page into rows: by horizontal ruled lines when the page has them,
   otherwise each row starts at a date in the date column.
3. Read each row's cells into a Transaction.

Bank profiles only adjust this (e.g. extra heading names, how wrapped text joins).
"""
from __future__ import annotations

import bisect
import re
from dataclasses import dataclass, field, replace
from datetime import timedelta
from decimal import Decimal

from analyser.model import ZERO, PrintedReturn, Statement, Transaction
from analyser.readers.layout import (
    HEADER_SECOND_LINE,
    Line,
    PageGeometry,
    Table,
    Word,
    find_table,
    is_heading_line,
    page_geometry,
)
from analyser.readers.parse import amount_side, parse_amount, parse_date

OPENING_PATTERNS = re.compile(r"\b(b/?f|brought forward|opening balance|balance forward)\b", re.I)
# In date-anchored mode, a line like this ends the table on that page
STOP_PATTERNS = re.compile(
    r"(generated ?on|page ?\d+ ?(of|/) ?\d+|computer ?generated|system.generated|hdfc ?bank ?limited|"
    r"^total\b|closing ?balance|denotes|statement ?summary|end of statement)", re.I)
TOTALS_PATTERNS = [
    (re.compile(r"total\s*debits?\s*:?\s*(?:rs\.?|inr|₹)?\s*([\d,]+\.\d{2})", re.I), "debit"),
    (re.compile(r"total\s*credits?\s*:?\s*(?:rs\.?|inr|₹)?\s*([\d,]+\.\d{2})", re.I), "credit"),
]
# Balances the bank prints ("OPENING BALANCE 128541.23", "Closing Balance : 65,191.81 Cr")
_AMT = r"(?:rs\.?|inr|₹)?\s*(-?[\d,]+\.\d{2})\s*(cr|dr)?\b"
# A note in brackets may follow the label ("Opening Balance ( Balance B/F )")
OPENING_PRINTED = re.compile(r"opening\s*balance\s*(?:\([^)\n]*\)\s*)?:?\s*" + _AMT, re.I)
# Not a heading row: its figure would be followed by more figures (IDFC's summary row)
CLOSING_PRINTED = re.compile(r"closing\s*balance\s*:?\s*" + _AMT + r"(?!\s*-?[\d,]+\.\d{2})", re.I)
# A bank's own list of returned cheques, printed after the transactions
RETURNS_HEADING = re.compile(r"(cheque|chq)\s*return(ed)?\s*details|returned\s*cheques|"
                             r"dishono?u?red\s*(cheques|instruments)|cheque\s*returns", re.I)
RETURNS_ROW = re.compile(
    r"(?P<type>inward|outward|i/?w|o/?w)?\s*(?:clg|clearing)?\s*(?P<cheque>\d{3,10})\s+"
    r"(?P<amount>[\d,]+(?:\.\d{1,2})?)\s+(?P<date>\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4})\s+(?P<reason>[A-Za-z].*)$",
    re.I)


# Our layout fixes, each with a switch. Always on in the bot; tools/try_2c.py turns one off to bring back
# the failure it fixed, so step 2c (repair.py) can be tried on what a customer really sent.
FIXES = {
    "amounts_off_row": True,  # an amount printed a little lower or higher than its ruled row (BOB)
    "lost_amounts": True,  # an amount no entry took, placed by the balances
    "page_break_join": True,  # an entry cut by a page break put back together (Federal)
    "date_from_value_date": True,  # a date cut short takes the rest from the value date beside it (Federal)
}


@dataclass
class ReaderOptions:
    # How wrapped description lines are joined:
    #   " "    always with a space (default)
    #   "auto" no space when a line runs to the column's right edge (word was cut),
    #          a space otherwise. For banks with narrow, hard-wrapped columns.
    #   "hyphen" no space only after a hyphen: lines wrap between words and after hyphens
    description_join: str = " "
    # A page can start with the rest of the last entry's description (no date, its own ruled band)
    rows_split_across_pages: bool = False
    # Entries posted together all print the balance after the last of them (see verify)
    grouped_balance: bool = False
    extra_columns: list[tuple[str, str]] = field(default_factory=list)  # (heading regex, field)
    # Bank-specific printed totals: a regex with named groups "debit" and "credit"
    totals_pattern: str = ""
    # Letters closer than this (points) vertically are on one line; lower it for tightly set text
    y_tolerance: float = 3
    # Columns whose words are really part of the description (the description runs under a
    # heading that sits to its right, e.g. BOB's "Cheque Number")
    fold_into_description: tuple[str, ...] = ()
    # The bank's "Cheque / Reference No" column holds both: a short number (3-8 digits) is a cheque
    # number, a long one (an IMPS / UPI reference) stays a reference
    short_ref_is_cheque: bool = False
    # The cheque column also holds UPI / IMPS references (Canara): a number longer than this is a reference
    cheque_max_digits: int = 0
    # Read words in drawing order (see page_geometry): long text runs on under the next column
    use_text_flow: bool = False
    # A long description prints on past its cell, through the columns to its right (IDFC)
    description_spills: bool = False
    # One printed totals summary per statement: add them all up when several are merged into one PDF
    totals_per_section: bool = False
    # Heading names of a bank we have no profile for (see layout.heading_rules), to find its heading row
    heading_names: tuple[str, ...] = ()
    # Amounts are printed to one decimal (Union Bank: 96.76 shows as "96.8"); the balances are exact
    amounts_rounded: bool = False
    # Leave out lines inside the table that are not entries: "Carried forward" / "Brought forward" and the
    # column heading printed again. Second reading only (engine.SECOND_METHODS)
    skip_marker_lines: bool = False
    # The date is printed only on the first entry of each day: an entry without one has the last date printed above
    # it. Read this way only when the statement does not add up otherwise (engine.ALONE_METHODS), or by a profile
    date_once_a_day: bool = False

    @classmethod
    def from_profile(cls, raw: dict | None) -> "ReaderOptions":
        cfg = (raw or {}).get("reader") or {}
        extra = [(pat, fld) for pat, fld in (cfg.get("columns") or {}).items()]
        totals = (raw or {}).get("totals") or {}
        return cls(description_join=cfg.get("description_join", " "), extra_columns=extra,
                   totals_pattern=totals.get("pattern", ""), totals_per_section=bool(totals.get("per_section")),
                   description_spills=bool(cfg.get("description_spills", False)), y_tolerance=cfg.get("y_tolerance", 3),
                   fold_into_description=tuple(cfg.get("fold_into_description") or ()),
                   short_ref_is_cheque=bool(cfg.get("short_ref_is_cheque", False)),
                   cheque_max_digits=int(cfg.get("cheque_max_digits", 0)),
                   use_text_flow=bool(cfg.get("use_text_flow", False)),
                   rows_split_across_pages=bool(cfg.get("rows_split_across_pages", False)),
                   grouped_balance=bool(cfg.get("grouped_balance", False)),
                   heading_names=tuple(cfg.get("headings") or ()),
                   amounts_rounded=bool(cfg.get("amounts_rounded", False)),
                   date_once_a_day=bool(cfg.get("date_once_a_day", False)))


@dataclass
class CellLine:
    text: str
    x0: float
    x1: float
    top: float = 0.0


@dataclass
class Lost:
    """An amount on the page that no entry took (printed off its row): placed later by the balances."""
    page_no: int
    side: str  # "debit" or "credit"
    value: Decimal


@dataclass
class RawRow:
    cells: dict[str, list[CellLine]]  # field -> lines of text in that cell
    bounds: dict[str, tuple[float, float]]  # field -> column's left and right edge
    page_no: int
    top: float
    lines: list[Line] = field(default_factory=list, repr=False)
    joined: bool = False  # put together from the foot of one page and the top of the next


@dataclass
class PageRows:
    rows: list[RawRow]
    head: list[Line]  # lines at the top of the page, before its first entry (no footer, no page count)
    tail: list[Line]  # lines at the foot of the page that no entry took (ruled pages)
    ruled: bool = False  # entries were told apart by ruled lines


def read_statement(pdf, bank: str = "unknown", options: ReaderOptions | None = None,
                   statement_no: int = 0, geometries: list[PageGeometry] | None = None) -> Statement:
    """geometries: the pages' layouts if already read (see parallel.py); otherwise read here."""
    options = options or ReaderOptions()
    st = Statement(bank=bank, page_count=len(pdf.pages), statement_no=statement_no,
                   grouped_balance=options.grouped_balance)
    table: Table | None = None
    rows: list[RawRow] = []
    lost: list[Lost] = []
    prev_tail: list[Line] = []
    prev_ruled = False
    page_texts: list[str] = []
    last_date: str | None = None
    for page_no, page in enumerate(pdf.pages, start=1):
        geo = geometries[page_no - 1] if geometries else page_geometry(page, options.y_tolerance, options.use_text_flow)
        if options.totals_per_section:
            page_texts.append("\n".join(ln.text for ln in geo.lines))
        found = find_table(geo, options.extra_columns, options.heading_names)
        if found and table is not None and options.skip_marker_lines and _entries_above(geo, table, found):
            found = None  # the heading printed again mid-page: this page carries on the table above it
        if found:
            for c in found.columns:
                if c.field in options.fold_into_description:
                    c.field = "description"
            table = found
            start_y = found.header_bottom
        elif table is None:
            continue  # no table seen yet (cover page, summary page)
        else:
            start_y = 0.0
        if options.date_once_a_day:
            geo, last_date = _dates_carried_down(geo, table, start_y, last_date, page_no, st.warnings)
        carried: set[int] = set()
        if options.rows_split_across_pages and rows and rows[-1].page_no == page_no - 1:
            carried = _add_carried_over(geo, table, start_y, rows[-1])
        page = _page_rows(geo, table, start_y, page_no, options.description_spills, lost,
                          options.heading_names if options.skip_marker_lines else None)
        head = [ln for ln in page.head if id(ln) not in carried]
        if rows and rows[-1].page_no == page_no - 1:
            joined = (_join_at_page_break(rows, prev_tail, head, page.rows, table, options)
                      if FIXES["page_break_join"] else None)
            if joined is None and (page.ruled or prev_ruled):  # as before: an amount no entry took is kept
                lost.extend(_lost_amounts(prev_tail + head, table, page_no))
        elif head and page.ruled:
            lost.extend(_lost_amounts(head, table, page_no))
        rows.extend(page.rows)
        prev_tail, prev_ruled = page.tail, page.ruled

    if table is None:
        st.warnings.append("No transaction table found (format not supported yet)")
        return st

    _give_back_amounts(rows, table, options)
    _leave_out_box(rows, table, options)
    sides_from_minus(rows)
    for row in rows:
        _add_row(st, row, options, lost)
    if _is_newest_first(st.transactions):
        st.transactions.reverse()
    if FIXES["lost_amounts"]:
        _place_lost_amounts(st, lost)
    _read_printed_totals(pdf, st, options)
    if options.totals_per_section:
        _add_up_section_totals(page_texts, st, options.totals_pattern)
    fill_rounded(st, options)
    if st.opening_balance is None and st.transactions and st.transactions[0].balance is not None:
        first = st.transactions[0]
        st.opening_balance = first.balance - first.amount
    if st.transactions:
        st.period_from = st.period_from or st.transactions[0].date
        st.period_to = st.period_to or st.transactions[-1].date
    return st


def _is_newest_first(tx: list[Transaction]) -> bool:
    """Some banks (IOB's newer layout) list the latest entry first. The balance column says which way
    the list runs: each balance is the one beside it plus or minus that row's amount."""
    pairs = list(zip(tx, tx[1:]))
    forward = sum(b.balance is not None and a.balance is not None and a.balance + b.amount == b.balance
                  for a, b in pairs)
    backward = sum(b.balance is not None and a.balance is not None and b.balance + a.amount == a.balance
                   for a, b in pairs)
    return backward > forward


ROUNDING = Decimal("0.05")  # an amount printed to one decimal is at most this far from the real one


WHOLE_ROUNDING = Decimal("0.50")  # the same for one printed to the rupee


def _gaps(tx: list[Transaction]) -> list[Decimal]:
    """How far each balance is from the one before it plus that row's amount."""
    return [b.balance - a.balance - b.amount for a, b in zip(tx, tx[1:])
            if a.balance is not None and b.balance is not None]


def _looks_rounded(tx: list[Transaction]) -> bool:
    """A bank we were not told about prints its amounts to one decimal: every amount is in tenths of a
    rupee, and the balances miss by a few paise. A few bigger gaps (an entry that is really off) do not change
    that: they stay, and show."""
    if not tx or any((t.debit * 10) % 1 or (t.credit * 10) % 1 for t in tx):
        return False
    gaps = [g for g in _gaps(tx) if g]
    return bool(gaps) and (all(abs(g) <= ROUNDING for g in gaps) or _mostly_small(gaps, ROUNDING, 2))


def _looks_whole(tx: list[Transaction]) -> bool:
    """The same for amounts printed to the rupee ("97" for 96.76). Many real amounts are whole, so it takes
    several small gaps, over a good part of the entries, and hardly any big ones (those stay, and show)."""
    if not tx or any(t.debit % 1 or t.credit % 1 for t in tx):
        return False
    return _mostly_small(_gaps(tx), WHOLE_ROUNDING)


def _mostly_small(gaps: list[Decimal], limit: Decimal, share: int = 4) -> bool:
    small, big = sum(0 < abs(g) <= limit for g in gaps), sum(abs(g) > limit for g in gaps)
    return small >= 3 and small * 4 >= len(gaps) and big * share <= small


def _fill_rounded_amounts(tx: list[Transaction], limit: Decimal = ROUNDING) -> None:
    """Give an amount printed rounded (to one decimal, or the rupee) its exact paise from the balances around it. Only a gap
    the rounding can explain is filled: anything bigger stays, so the balance check still catches it."""
    for a, b in zip(tx, tx[1:]):
        if a.balance is None or b.balance is None:
            continue
        gap = b.balance - a.balance - b.amount
        if not gap or abs(gap) > limit or (b.debit and b.credit):
            continue
        if b.debit and b.debit - gap > 0:
            b.debit -= gap
        elif b.credit and b.credit + gap > 0:
            b.credit += gap
        elif not b.debit and not b.credit:  # a few paise, printed as "0"
            b.debit, b.credit = max(-gap, ZERO), max(gap, ZERO)


# ---------------------------------------------------------------- rows

def _is_anchor(line_words: list[Word], table: Table) -> bool:
    """Does this line start a transaction (a date in the date column)?"""
    date_col = table.by_field()["date"]
    text = " ".join(w.text for w in line_words if date_col.x0 <= w.xc < date_col.x1)
    if text.startswith("("):
        return False  # "(23-Aug-26)": the value date printed under the date, not a new entry
    if parse_date(text) is not None or re.match(r"\d{1,2}[-/ ][A-Za-z]{3}[-/ ]?$", text):
        return True
    return _is_no_real_date(text) and _has_figures(Line(line_words), table)


_DATE_SHAPE = re.compile(r"^(?=(?:\D*\d){3})\w{1,2}([-/.])\w{1,3}\1(?:\w{4}|\w{2})(?!\S)")


def _is_no_real_date(text: str) -> bool:
    """Printed like a date, but no day there is: 31/02/2026, 2O/02/2026. An entry all the same: read into the one above
    it, its figures would be dropped there without a word (see _leave_out_box)."""
    return bool(_DATE_SHAPE.match(text)) and parse_date(text) is None


def _dated(ln: Line, table: Table) -> bool:
    """A date, real or not, in the date column: no part of a box under the table."""
    date_col = table.by_field()["date"]
    return _is_no_real_date(" ".join(w.text for w in ln.words if date_col.x0 <= w.xc < date_col.x1))


_MONEY_WORD = re.compile(r"^(\(?-?[\d,]*\.\d{1,2}\)?(\(?(cr|dr)\)?)?\.?|\(?(cr|dr)\)?|-)$", re.I)
_SPILL_CHECKED = {"debit": _MONEY_WORD, "credit": _MONEY_WORD, "amount": _MONEY_WORD, "balance": _MONEY_WORD,
                  "cheque_no": re.compile(r"^\d{6}$")}


# At the start of a line only: a payment to "HDFC BANK LIMITED" or a shop called "TOTAL GAS" is an entry
_TOTAL_LINE = re.compile(r"^\W*(?:(?:grand|page|sub)\W*)?total\b|^\W*(?:opening|closing)\s*balance|^\W*statement\s*summary", re.I)
_DITTO = re.compile(r"^\W*(?:do|ditto)?\W*$", re.I)  # nothing, or a mark for "the same": -do-, a quote mark


def _dates_carried_down(geo: PageGeometry, table: Table, start_y: float, last: str | None, page_no: int,
                        warnings: list[str]) -> tuple[PageGeometry, str | None]:
    """The page with the last printed date put on every entry that has none, and the last date for the next page.
    Such an entry is a line with both an amount and a balance and nothing in its date column. Figures printed a
    little under a dated line that has none of its own are that line's, not another entry's."""
    date_col = table.by_field()["date"]
    x, out = (date_col.x0 + date_col.x1) / 2, []
    waiting = False  # the last dated line has no figures yet
    for ln in geo.lines:
        in_date = [w for w in ln.words if date_col.x0 <= w.xc < date_col.x1]
        if ln.top > start_y and _is_anchor(ln.words, table):
            last = " ".join(w.text for w in in_date)
            waiting = "balance" not in _figures_on(ln, table)  # an opening line has a balance and no amount
        elif (ln.top > start_y and _DITTO.match(" ".join(w.text for w in in_date)) and _has_figures(ln, table)
              and not _TOTAL_LINE.match(ln.text) and not MARKER_LINE.search(ln.text)):
            if waiting:
                waiting = False
            elif last is None:
                warnings.append(f"page {page_no}: row without a readable date skipped: no date is printed above it")
            else:
                mark = {id(w) for w in in_date}
                words = [w for w in ln.words if id(w) not in mark]
                words.append(Word(last, x - 0.1, x + 0.1, words[0].top, words[0].bottom))
                ln = Line(sorted(words, key=lambda w: w.x0))
        out.append(ln)
    return replace(geo, lines=out, words=[w for ln in out for w in ln.words]), last


def _has_figures(ln: Line, table: Table) -> bool:
    """An amount and a balance on one line."""
    found = _figures_on(ln, table)
    return "balance" in found and bool(found & {"debit", "credit", "amount"})


def _figures_on(ln: Line, table: Table) -> set[str]:
    """The columns this line has a figure in."""
    return {col.field for w in ln.words if (col := table.column_of(w)) and re.search(r"\d", w.text)
            and parse_amount(w.text) is not None}


def _field_of(word: Word, table: Table, spills: bool) -> str | None:
    """The field a word is read into. Where long descriptions print on past their cell (spills), a word
    that cannot be an amount or a cheque number is a piece of the description."""
    col = table.column_of(word)
    if col is None or col.field == "other":
        return None
    wanted = _SPILL_CHECKED.get(col.field) if spills else None
    return "description" if wanted and not wanted.match(word.text) else col.field


def _page_rows(geo: PageGeometry, table: Table, start_y: float, page_no: int,
               spills: bool = False, lost: list[Lost] | None = None,
               markers: tuple[str, ...] | None = None) -> PageRows:
    """markers: leave out lines that are not entries (heading names as in ReaderOptions); None keeps all."""
    lines = [Line([w for w in ln.words]) for ln in geo.lines if ln.top > start_y]
    if markers is not None:
        lines = _without_markers(lines, table, markers)
    anchors = [ln for ln in lines if _is_anchor(ln.words, table)]
    if not anchors:
        return PageRows([], _loose(lines), [])

    groups = _groups_by_rules(lines, anchors, geo.h_rules)
    ruled = groups is not None
    if groups is None:
        groups = _groups_by_anchor(lines, anchors)
    taken = {id(ln) for grp in groups for ln in grp}
    first_top, last_top = groups[0][0].top, groups[-1][-1].top
    head = _loose([ln for ln in lines if id(ln) not in taken and ln.top < first_top])
    tail = _loose([ln for ln in lines if id(ln) not in taken and ln.top > last_top])
    if lost is not None:  # the top and foot of the page are handled where pages are joined
        edges = {id(ln) for ln in head + tail}
        lost.extend(_lost_amounts([ln for ln in lines if id(ln) not in taken and id(ln) not in edges],
                                  table, page_no))
    return PageRows([_row_of(grp, table, page_no, spills) for grp in groups], head, tail, ruled)


# "Carried forward 12,345.00", "Brought Fwd", "Balance b/f", "C/F": the running balance repeated at a break
MARKER_LINE = re.compile(r"^\W*(?:balance\s+)?(?:(?:carried|brought)\s*(?:forward|fwd|over)|[bc]\s*/\s*f|"
                         r"balance\s+(?:forward|fwd))\b", re.I)


def _without_markers(lines: list[Line], table: Table, names: tuple[str, ...]) -> list[Line]:
    """Lines inside the table that are not entries left out: a forward line, or the heading printed again
    (and its wrapped second line just below it, which holds no figures). A line with a date in the date
    column is an entry, whatever it says."""
    out, heading_bottom = [], None
    for ln in lines:
        if _is_anchor(ln.words, table):
            out.append(ln)
            heading_bottom = None
            continue
        if MARKER_LINE.match(ln.text):
            continue
        if is_heading_line(ln.text, names):
            heading_bottom = ln.bottom
            continue
        if heading_bottom is not None and ln.top - heading_bottom < HEADER_SECOND_LINE \
                and not re.search(r"\d", ln.text):
            heading_bottom = ln.bottom
            continue
        heading_bottom = None
        out.append(ln)
    return out


def _entries_above(geo: PageGeometry, table: Table, found: Table) -> bool:
    """Dated entries (by the table so far) above the heading found on this page: it is a repeated heading
    in the middle of the table, not where the table starts."""
    return any(_is_anchor(ln.words, table) for ln in geo.lines if ln.bottom < found.header_bottom)


def _loose(lines: list[Line]) -> list[Line]:
    """Lines at a page's edge that may be part of an entry: not a footer, page count or total."""
    out = []
    for ln in lines:
        if STOP_PATTERNS.search(ln.text):
            break
        out.append(ln)
    return out


def _row_of(lines: list[Line], table: Table, page_no: int, spills: bool = False, joined: bool = False) -> RawRow:
    cells: dict[str, list[CellLine]] = {}
    for ln in lines:
        per_field: dict[str, list[Word]] = {}
        for w in ln.words:
            fld = _field_of(w, table, spills)
            if fld:
                per_field.setdefault(fld, []).append(w)
        for fld, ws in per_field.items():
            cells.setdefault(fld, []).append(CellLine(" ".join(w.text for w in ws), ws[0].x0, ws[-1].x1, ln.top))
    bounds = {c.field: (c.x0, c.x1) for c in table.columns}
    return RawRow(cells=cells, bounds=bounds, page_no=page_no, top=lines[0].top if lines else 0.0,
                  lines=list(lines), joined=joined)


# ---------------------------------------------------------------- an entry cut by a page break

_MONEY_FIELDS = ("debit", "credit", "amount", "balance")


@dataclass(frozen=True)
class _Printed:
    """How this statement prints its amounts, seen on the whole entries around a cut one."""
    slack: Decimal = ZERO  # how far a balance may be from the sum: amounts printed to one decimal, or the rupee
    minus: bool = False  # one amount column, and only a minus says it is money out (see sides_from_minus)


def _how_printed(rows: list[RawRow]) -> _Printed:
    texts = [t for r in rows for f in ("debit", "credit", "amount") if (t := _cell(r, f)) and parse_amount(t)]
    sided = any(amount_side(_cell(r, "drcr")) or amount_side(_cell(r, "amount")) for r in rows)
    minus = not sided and any((_money_cell(r, "amount") or ZERO) < 0 for r in rows if "amount" in r.cells)
    places = {len(m.group(1)) if (m := re.search(r"\.(\d+)", t)) else 0 for t in texts}
    slack = {0: WHOLE_ROUNDING, 1: ROUNDING}.get(max(places), ZERO) if len(texts) >= MIN_PRINTED else ZERO
    return _Printed(slack, minus)


MIN_PRINTED = 3  # fewer amounts than this do not show how a statement prints them


def _join_at_page_break(rows: list[RawRow], tail: list[Line], head: list[Line], next_rows: list[RawRow],
                        table: Table, opt: ReaderOptions) -> bool | None:
    """A page break cuts at most one entry: the last of a page and the top of the next. Try that entry put
    back together (lines left at the page's foot, the next page's loose top lines, and its first entry if
    that one does not read whole), as one entry or as two. A joined version is used only when every entry
    it makes is complete and follows from the balances around it while the cut one does not. Changes
    `rows` and `next_rows` in place; True when it joined, None when it left them as they were."""
    _give_back_before_cut(rows, table, opt)
    last = rows[-1]
    first = next_rows[0] if next_rows and not _complete(next_rows[0], table, opt) else None
    top = head + (first.lines if first else [])
    if not top and not tail:
        return None
    before = rows[-2] if len(rows) > 1 else None
    how = _how_printed(rows[:-1] + [r for r in next_rows if r is not first])
    after = next((r for r in next_rows if r is not first), None)
    as_is = [last] + ([first] if first else [])
    by_balance = _has_balance(before) or _has_balance(after)
    if by_balance and not tail and all(_complete(r, table, opt, how) for r in as_is) and _fits(as_is, before, after, how):
        return None
    if not by_balance and _complete(last, table, opt, how) and not tail and not first:
        return None
    ours = last.lines + tail
    spills = opt.description_spills
    rest = first.lines if first else []
    # The next page's loose top lines may start with its own header block ("Page No.: 2", "Account Branch
    # : ...") above the rest of the cut entry: all of them first, then without the topmost, one at a time.
    # Only with balances to go by, which decide; the header lines left out stay where they were (unused).
    # Only for an entry that is really broken: one that is whole and fits keeps today's reading
    broken = not (all(_complete(r, table, opt, how) for r in as_is) and _fits(as_is, before, after, how))
    if by_balance and broken and any(MARKER_LINE.match(ln.text) for ln in ours + head):
        # "Carried forward 12,345.00" printed after the cut entry, or "Brought forward" before its rest: no part of it
        ours = [ln for ln in ours if not MARKER_LINE.match(ln.text)] or ours
        head = [ln for ln in head if not MARKER_LINE.match(ln.text)]
    skips = range(len(head) + 1) if by_balance and broken else range(1)
    for skip in skips:
        top_k = head[skip:] + rest
        both = ours + top_k
        # As one entry, or as two split within this page's lines (as always, tried first), then split
        # inside the next page's top: the cut entry may end inside the next page's first entry (ruled pages
        # group by band, so its rest lands in that band)
        tries = ([[both]] + [[ours[:k], ours[k:] + top_k] for k in range(len(ours) - 1, 0, -1)]
                 + ([[both[:k], both[k:]] for k in range(len(ours) + 1, len(both))] if broken else []))
        for parts in tries:
            made = [_row_of(part, table, last.page_no, spills, joined=True) for part in parts]
            if not all(_complete(r, table, opt, how) for r in made):
                continue
            if by_balance and not _fits(made, before, after, how):
                continue
            if not by_balance and _adds_to_whole_amount(parts[-1], top_k, table, opt):
                continue
            rows[-1:] = made
            if first:
                next_rows.remove(first)
            return True
    return None


def _money_line(ln: Line, table: Table) -> bool:
    """A line holding figures only, all of them in the amount and balance columns."""
    cols = [table.column_of(w) for w in ln.words]
    return bool(cols) and all(c is not None and c.field in (*_MONEY_FIELDS, "drcr") for c in cols) \
        and any(re.search(r"\d", w.text) for w in ln.words)


def _give_back_amounts(rows: list[RawRow], table: Table, opt: ReaderOptions) -> None:
    """An entry whose figures are printed so low or so high that they sit in its neighbour's row: it has none and
    the neighbour has two sets. They go back only when both entries are then whole and both balances follow."""
    how = _how_printed(rows)
    for i in range(len(rows) - 1):
        upper, lower = rows[i], rows[i + 1]
        if upper.page_no != lower.page_no or upper.joined or lower.joined:
            continue
        bare = [not any(_cell(r, f) for f in _MONEY_FIELDS) for r in (upper, lower)]
        if bare == [True, False]:  # printed low: the first figures of the row below
            giver, taker = lower, upper
            line = next((ln for ln in giver.lines if _money_line(ln, table)), None)
        elif bare == [False, True]:  # printed high: the last figures of the row above
            giver, taker = upper, lower
            line = next((ln for ln in reversed(giver.lines) if _money_line(ln, table)), None)
        else:
            continue
        if line is None:
            continue
        gave = _row_of([ln for ln in giver.lines if ln is not line], table, giver.page_no, opt.description_spills)
        took = _row_of(sorted([*taker.lines, line], key=lambda ln: ln.top), table, taker.page_no, opt.description_spills)
        made = [took, gave] if giver is lower else [gave, took]
        if (all(_complete(r, table, opt, how) for r in made)
                and _fits(made, rows[i - 1] if i else None, rows[i + 2] if i + 2 < len(rows) else None, how)):
            rows[i], rows[i + 1] = made


def _give_back_before_cut(rows: list[RawRow], table: Table, opt: ReaderOptions) -> None:
    """The same when the row below is cut by the page break, so it cannot be whole yet: the figures go back up
    when they make the entry above whole and its balance follows from the one before it."""
    if len(rows) < 3 or rows[-2].page_no != rows[-1].page_no or rows[-2].joined or _date(rows[-1], "date"):
        return
    upper, cut, how = rows[-2], rows[-1], _how_printed(rows[:-2])
    line = next((ln for ln in cut.lines if _money_line(ln, table)), None)
    if line is None or any(_cell(upper, f) for f in _MONEY_FIELDS):
        return
    took = _row_of([*upper.lines, line], table, upper.page_no, opt.description_spills)
    if _complete(took, table, opt, how) and _fits([took], rows[-3], None, how):
        rows[-2:] = [took, _row_of([ln for ln in cut.lines if ln is not line], table, cut.page_no, opt.description_spills)]


def _leave_out_box(rows: list[RawRow], table: Table, opt: ReaderOptions) -> None:
    """A summary printed right under the table ("Withdrawals 16,000.00 | Closing 29,000.00") is read into the last
    entry of that page, whose amounts then don't read, or read wrong. Its lines are left out from the bottom up, only until the
    entry is whole and its balance follows from the entry before it: nothing is guessed."""
    how = _how_printed(rows)
    for i, row in enumerate(rows):
        last_on_page = i == len(rows) - 1 or rows[i + 1].page_no != row.page_no
        if not last_on_page or i == 0 or row.joined or len(row.lines) < 2:
            continue
        if _complete(row, table, opt, how) and _fits([row], rows[i - 1], rows[i + 1] if i + 1 < len(rows) else None, how):
            continue
        for k in range(len(row.lines) - 1, 0, -1):
            if _dated(row.lines[k], table):
                break
            made = _row_of(row.lines[:k], table, row.page_no, opt.description_spills)
            if _complete(made, table, opt, how) and _fits([made], rows[i - 1], None, how):
                rows[i] = made
                break


def _has_balance(row: RawRow | None) -> bool:
    return row is not None and bool(_cell(row, "balance")) and _money_cell(row, "balance") is not None


def _signed(row: RawRow, how: _Printed = _Printed()):
    """The entry's amount, money in positive."""
    if "amount" in row.cells and how.minus:
        return _money_cell(row, "amount")
    if "amount" in row.cells:
        amount, side = _money_cell(row, "amount"), amount_side(_cell(row, "drcr")) or amount_side(_cell(row, "amount"))
        return None if amount is None or not side else (-abs(amount) if side == "dr" else abs(amount))
    debit, credit = _debit_cell(row), _money_cell(row, "credit")
    return None if debit is None or credit is None else credit - debit


def _fits(made: list[RawRow], before: RawRow | None, after: RawRow | None, how: _Printed = _Printed()) -> bool:
    """Each entry's balance follows from the one before it, or (newest-first statements) leads into the
    one after it."""
    chain = [before, *made, after]
    for i in range(1, len(chain) - 1):
        row, prev, nxt = chain[i], chain[i - 1], chain[i + 1]
        bal, amount = _money_cell(row, "balance"), _signed(row, how)
        if bal is None or amount is None:
            return False
        forward = _has_balance(prev) and abs(_money_cell(prev, "balance") + amount - bal) <= how.slack
        backward = _has_balance(nxt) and abs(_money_cell(nxt, "balance") + amount - bal) <= how.slack
        if not (forward or backward):
            return False
    return True


def _adds_to_whole_amount(part: list[Line], top: list[Line], table: Table, opt: ReaderOptions) -> bool:
    """Without balances to go by: the next page's lines would add to an amount this page already printed
    in full (a "brought forward" line under the balance, not the rest of a cut number)."""
    ids = {id(ln) for ln in top}
    before = _row_of([ln for ln in part if id(ln) not in ids], table, 0, opt.description_spills)
    after = _row_of([ln for ln in part if id(ln) in ids], table, 0, opt.description_spills)
    return any(_cell(before, f) and parse_amount(_cell(before, f)) and _cell(after, f) for f in _MONEY_FIELDS)


def _complete(row: RawRow, table: Table, opt: ReaderOptions, how: _Printed = _Printed()) -> bool:
    """Everything an entry needs reads: a date, an amount, and the balance (unless the bank prints one
    balance for several entries)."""
    fields = {c.field for c in table.columns}
    if (_date(row, "date") or _partial_date(row)) is None:
        return False
    if "amount" in fields:
        if _money_cell(row, "amount") is None or not (
                how.minus or amount_side(_cell(row, "drcr")) or amount_side(_cell(row, "amount"))):
            return False
    else:
        debit, credit = _money_cell(row, "debit"), _money_cell(row, "credit")
        if debit is None or credit is None or not (debit or credit):
            return False
    return "balance" not in fields or opt.grouped_balance or (_cell(row, "balance") and _money_cell(row, "balance") is not None)


def _money_cell(row: RawRow, fld: str):
    """An amount cell; in an entry joined across a page break, the halves of a cut number go together."""
    value = parse_amount(_cell(row, fld))
    if value is None and row.joined:
        value = parse_amount("".join(ln.text for ln in row.cells.get(fld, [])))
    return value


def _debit_cell(row: RawRow):
    """The withdrawal cell. "250.00(Dr)" there is money out, not a reversal: only a minus or brackets around the
    number make it negative."""
    value, text = _money_cell(row, "debit"), _cell(row, "debit")
    if value is not None and value < 0 and amount_side(text) == "dr" and not re.search(r"[-−–]|\([\d,.]+\)", text):
        return -value
    return value


def sides_from_minus(rows: list[RawRow]) -> bool:
    """One amount column with no Dr / Cr anywhere and a minus on some amounts: the minus is money out. (The
    balance check still decides.) True when the sides were taken from the minus."""
    amounts = [(r, _money_cell(r, "amount")) for r in rows if "amount" in r.cells]
    if (not any(value is not None and value < 0 for _, value in amounts)
            or any(amount_side(_cell(r, "drcr")) or amount_side(_cell(r, "amount")) for r, _ in amounts)):
        return False
    for r, value in amounts:
        r.cells["drcr"] = [CellLine("" if value is None else "dr" if value < 0 else "cr", 0, 0)]
    return True


def fill_rounded(st: Statement, options: ReaderOptions) -> None:
    """Rounded amounts get their paise back from the balances. The bank's printed totals may be the sum of the
    rounded amounts: matched as printed first, then counted as the exact ones."""
    tx = st.transactions
    limit = (WHOLE_ROUNDING if _looks_whole(tx) else ROUNDING if options.amounts_rounded or _looks_rounded(tx) else None)
    if limit is None:
        return
    printed = sum((t.debit for t in tx), ZERO), sum((t.credit for t in tx), ZERO)
    _fill_rounded_amounts(tx, limit)
    opening = st.opening_balance if st.opening_balance is not None else st.printed_opening
    if opening is not None and tx[0].balance is not None:  # the first entry has no balance before it but this
        _fill_rounded_amounts([Transaction(date=tx[0].date, description="", balance=opening), tx[0]], limit)
    if st.printed_total_debit == printed[0]:
        st.printed_total_debit = sum((t.debit for t in tx), ZERO)
    if st.printed_total_credit == printed[1]:
        st.printed_total_credit = sum((t.credit for t in tx), ZERO)


def _add_carried_over(geo: PageGeometry, table: Table, start_y: float, last: RawRow) -> set[int]:
    """Description lines at the top of a page that finish the previous page's last entry: they sit in
    a ruled band of their own, hold no date and nothing outside the description column."""
    lines = [ln for ln in geo.lines if ln.top > start_y]
    if not lines:
        return set()
    end = next((y for y in geo.h_rules if y >= lines[0].bottom - 1), None)
    if end is None:
        return set()
    band = [ln for ln in lines if ln.bottom <= end + 1]
    if any(_is_anchor(ln.words, table) or any(_field_of(w, table, False) != "description" for w in ln.words)
           for ln in band):
        return set()
    last.cells.setdefault("description", []).extend(
        CellLine(ln.text, ln.words[0].x0, ln.words[-1].x1) for ln in band)
    return {id(ln) for ln in band}


def _groups_by_rules(lines: list[Line], anchors: list[Line], rules: list[float]) -> list[list[Line]] | None:
    """Rows = spaces between horizontal ruled lines. None if the rules don't fit."""
    if len(rules) < 2:
        return None
    band_of = {}
    for ln in lines:
        y = (ln.top + ln.bottom) / 2
        i = bisect.bisect(rules, y)
        band_of[id(ln)] = i if 0 < i < len(rules) else None
    # The page's last entry can be cut before its closing line is drawn: it runs from the last rule to the
    # footer. (Without this the whole page fell back to dates alone, and an amount printed a little high went
    # into the entry above.)
    # By its middle, like every other row: figures printed across the last rule must not fall between the two
    under = [ln for ln in lines if (ln.top + ln.bottom) / 2 >= rules[-1]]
    under_ids = {id(ln) for ln in under}
    if sum(id(a) in under_ids for a in anchors) == 1 and len(anchors) > 2:
        for ln in _loose(under):
            band_of[id(ln)] = len(rules)
    anchor_bands = [band_of[id(a)] for a in anchors]
    if None in anchor_bands or len(set(anchor_bands)) != len(anchor_bands):
        return None  # an anchor outside the rules, or two transactions in one band
    groups: dict[int, list[Line]] = {b: [] for b in anchor_bands}
    for ln in lines:
        b = band_of[id(ln)]
        # A line that starts above a rule but has its middle below it, in a band with no date (BOB: a
        # withdrawal printed lower than its row, across an extra rule inside that row), belongs above
        if not FIXES["amounts_off_row"]:
            pass
        elif b not in groups and b is not None and b - 1 in groups and ln.top < rules[b - 1]:
            b -= 1
        # The same printed higher: only a line of amounts, crossing the rule below into a dated band
        elif (b not in groups and b is not None and b + 1 in groups and b < len(rules)
              and ln.bottom > rules[b] and _only_amounts(ln)):
            b += 1
        if b in groups:
            groups[b].append(ln)
    return [groups[b] for b in sorted(groups)]


def _groups_by_anchor(lines: list[Line], anchors: list[Line]) -> list[list[Line]]:
    """Rows start at each dated line and run until the next one."""
    anchor_ids = {id(a) for a in anchors}
    groups: list[list[Line]] = []
    for ln in lines:
        if id(ln) in anchor_ids:
            groups.append([ln])
        elif groups:
            if STOP_PATTERNS.search(ln.text):
                break
            groups[-1].append(ln)
    return groups


_AMOUNT = re.compile(r"^\(?-?[\d,]*\d\.\d{2}\)?(\(?(cr|dr)\)?)?$", re.I)  # a whole amount, paise included


def _only_amounts(line: Line) -> bool:
    return bool(line.words) and all(_AMOUNT.match(w.text) for w in line.words)


def _lost_amounts(lines: list[Line], table: Table, page_no: int) -> list[Lost]:
    """Amounts in the withdrawal / deposit columns on lines no entry took."""
    out = []
    for ln in lines:
        for w in ln.words:
            col = table.column_of(w)
            if col and col.field in ("debit", "credit") and _AMOUNT.match(w.text):
                value = parse_amount(w.text)
                if value:
                    out.append(Lost(page_no, col.field, abs(value)))
    return out


def _place_lost_amounts(st: Statement, lost: list[Lost]) -> None:
    """Give each lost amount to the one entry that has no amount and whose balance needs exactly it.
    An amount two entries could take, or none, stays lost: the balance check then shows the gap."""
    tx = st.transactions
    for item in list(lost):
        fits = []
        for i, t in enumerate(tx):
            if t.debit or t.credit or t.balance is None or t.page_no != item.page_no:
                continue
            before = tx[i - 1].balance if i else st.opening_balance
            if before is None:
                continue
            change = t.balance - before
            if change == (-item.value if item.side == "debit" else item.value):
                fits.append(t)
        if len(fits) != 1:
            continue
        t = fits[0]
        if item.side == "debit":
            t.debit = item.value
        else:
            t.credit = item.value
        lost.remove(item)
        st.warnings[:] = [w for w in st.warnings if w != _no_amount_warning(t.page_no, t.date, t.description)]
    st.unplaced = sorted({item.page_no for item in lost})


def _no_amount_warning(page_no: int, when, description: str) -> str:
    return f"page {page_no}: row with no amount on {when}: {description[:60]!r}"


def _split_stacked(row: RawRow, lost: list[Lost] | None) -> None:
    """Two whole amounts stacked in one withdrawal / deposit cell: the next entry's amount, printed
    higher, ran into this one. Keep the one on this entry's date line; the other is placed later."""
    date_lines = row.cells.get("date") or []
    if not date_lines or lost is None:
        return
    anchor = date_lines[0].top
    for fld in ("debit", "credit"):
        lines = row.cells.get(fld) or []
        if len(lines) < 2 or not all(_AMOUNT.match(ln.text) for ln in lines):
            continue
        keep = min(lines, key=lambda ln: abs(ln.top - anchor))
        for ln in lines:
            if ln is not keep and (value := parse_amount(ln.text)):
                lost.append(Lost(row.page_no, fld, abs(value)))
        row.cells[fld] = [keep]


# ---------------------------------------------------------------- transactions

WRAP_SLACK = 8.0  # a line ending this close to the column's text edge was cut mid-word


def _cell(row: RawRow, fld: str, join: str = " ") -> str:
    lines = row.cells.get(fld, [])
    if join == "hyphen":
        out = ""
        for ln in lines:
            cut = out.endswith("-") and not out.endswith(" -")
            out += ln.text if cut or not out else " " + ln.text
        return out.strip()
    if join != "auto" or len(lines) < 2:
        return (" " if join == "auto" else join).join(ln.text for ln in lines).strip()
    # Text sits inside the column with the same padding on both sides
    left, right = row.bounds[fld]
    pad = max(0.0, min(ln.x0 for ln in lines) - left)
    text_edge = right - pad
    out = lines[0].text
    for prev, ln in zip(lines, lines[1:]):
        cut = prev.x1 >= text_edge - WRAP_SLACK or prev.text.endswith(("-", "/"))
        out += ("" if cut else " ") + ln.text
    return out.strip()


def _date(row: RawRow, fld: str):
    lines = [ln.text for ln in row.cells.get(fld, [])]
    return parse_date(" ".join(lines)) or parse_date("".join(lines))


_DATE_SHAPES = ("%d%b%Y", "%d%b%y", "%d%m%Y", "%d%m%y", "%Y%m%d")
NEAR_VALUE_DATE = 3  # a transaction date is at most this many days from its value date


def _partial_date(row: RawRow):
    """A date cut short (a page break took the rest: "01-NOV-", "01-NO", even "0"): the date a few days
    either side of the value date beside it that starts with what is printed. More than one fits: the
    value date itself if it is one of them, else none."""
    printed = re.sub(r"[^0-9A-Za-z]", "", "".join(ln.text for ln in row.cells.get("date", []))).upper()
    value = _date(row, "value_date")
    if not printed or not re.search(r"\d", printed) or value is None:
        return None
    near = [value + timedelta(days=k) for k in range(-NEAR_VALUE_DATE, NEAR_VALUE_DATE + 1)]
    fits = {d for d in near for shape in _DATE_SHAPES if d.strftime(shape).upper().startswith(printed)}
    if len(fits) == 1:
        return fits.pop()
    return value if value in fits else None


def _add_row(st: Statement, row: RawRow, opt: ReaderOptions, lost: list[Lost] | None = None) -> None:
    where = f"page {row.page_no}"
    txn_date = _date(row, "date") or (_partial_date(row) if FIXES["date_from_value_date"] else None)
    if txn_date is None:
        st.warnings.append(f"{where}: row without a readable date skipped: {_cell(row, 'description')[:60]!r}")
        if _is_no_real_date(_cell(row, "date")):
            st.skipped.append((len(st.transactions), row.page_no, ""))
        return

    balance = _money_cell(row, "balance") if "balance" in row.cells else None
    description = _cell(row, "description", opt.description_join)

    if "amount" in row.cells:
        amount = _money_cell(row, "amount")
        side = amount_side(_cell(row, "drcr")) or amount_side(_cell(row, "amount"))
        if amount is None or not side:
            st.warnings.append(f"{where}: unreadable amount on {txn_date}: {_cell(row, 'amount')!r}")
            st.skipped.append((len(st.transactions), row.page_no, txn_date.isoformat()))
            return
        debit, credit = (abs(amount), ZERO) if side == "dr" else (ZERO, abs(amount))
    else:
        _split_stacked(row, lost)
        debit = _debit_cell(row)
        credit = _money_cell(row, "credit")
        if debit is None or credit is None:
            st.warnings.append(
                f"{where}: unreadable amount on {txn_date}: "
                f"debit {_cell(row, 'debit')!r} credit {_cell(row, 'credit')!r}")
            st.skipped.append((len(st.transactions), row.page_no, txn_date.isoformat()))
            return
        st.reversal_total += abs(min(debit, ZERO)) + abs(min(credit, ZERO))
        # A negative amount is a reversal: it moves the balance the other way
        debit, credit = (max(debit, ZERO) + max(-credit, ZERO), max(credit, ZERO) + max(-debit, ZERO))

    if debit == ZERO and credit == ZERO:
        if not st.transactions and balance is not None and OPENING_PATTERNS.search(description):
            st.opening_balance = balance
            return
        st.warnings.append(_no_amount_warning(row.page_no, txn_date, description))

    ref_no, cheque_no = _ref_and_cheque(_cell(row, "ref_no", ""), _cell(row, "cheque_no", ""), opt)

    st.transactions.append(Transaction(
        date=txn_date,
        value_date=_date(row, "value_date"),
        description=description,
        ref_no=ref_no,
        cheque_no=cheque_no,
        code=_cell(row, "code", ""),
        debit=debit,
        credit=credit,
        balance=balance,
        bank=st.bank,
        statement_no=st.statement_no,
        page_no=row.page_no,
        row_top=row.top,
    ))


def _ref_and_cheque(ref_no: str, cheque_no: str, opt: ReaderOptions) -> tuple[str, str]:
    """Sort the reference and cheque columns into (reference, cheque number)."""
    if opt.short_ref_is_cheque and not cheque_no and re.fullmatch(r"\d{3,8}", ref_no):
        ref_no, cheque_no = "", ref_no
    if opt.cheque_max_digits and re.fullmatch(r"\d+", cheque_no):
        if not cheque_no.strip("0"):
            cheque_no = ""
        elif len(cheque_no.lstrip("0")) > opt.cheque_max_digits:  # "001234567890" is a cheque
            ref_no, cheque_no = ref_no or cheque_no, ""
    return ref_no, cheque_no


def _money(text: str, side: str | None = None) -> Decimal:
    value = Decimal(text.replace(",", ""))
    return -value if (side or "").lower() == "dr" else value


def _read_printed_totals(pdf, st: Statement, options: ReaderOptions) -> None:
    """Totals and balances the bank prints itself, used as extra checks."""
    first = pdf.pages[0].extract_text() or ""
    # The totals can sit before a last page of notices: read the last few pages, end first
    tail_pages = [p.extract_text() or "" for p in pdf.pages[-3:]][::-1]
    wanted = options.totals_pattern or r"total|closing\s*balance"
    last = next((t for t in tail_pages if re.search(wanted, t, re.I)), tail_pages[0])
    if options.totals_pattern:
        m = re.search(options.totals_pattern, last, re.I) or re.search(options.totals_pattern, first, re.I)
        if m and m.groupdict().get("opening"):  # printed with the totals, at the end of the statement
            st.opening_balance = st.printed_opening = _money(m.group("opening"))
        if m:
            st.printed_total_debit = _money(m.group("debit"))
            st.printed_total_credit = _money(m.group("credit"))
    else:
        for pattern, side in TOTALS_PATTERNS:
            m = pattern.search(last)
            if m:
                if side == "debit":
                    st.printed_total_debit = _money(m.group(1))
                else:
                    st.printed_total_credit = _money(m.group(1))
    m = OPENING_PRINTED.search(first)
    if m and st.printed_opening is None:
        st.printed_opening = _money(m.group(1), m.group(2))
    closings = next((c for c in (list(CLOSING_PRINTED.finditer(t)) for t in [last, *tail_pages]) if c), [])
    if closings:
        st.printed_closing = _money(closings[-1].group(1), closings[-1].group(2))
    st.printed_returns = read_returns_table("\n".join(tail_pages[::-1]))


def _add_up_section_totals(page_texts: list[str], st: Statement, pattern: str) -> None:
    """Several statements merged into one PDF each print their own totals: the file's are the sum."""
    # Some layouts repeat the summary on every page: the same figures are one statement
    found = list({m.group(0): m for text in page_texts for m in re.finditer(pattern, text, re.I)}.values())
    if len(found) > 1:
        st.merged_sections = len(found)
        st.printed_total_debit = sum((_money(m.group("debit")) for m in found), ZERO)
        st.printed_total_credit = sum((_money(m.group("credit")) for m in found), ZERO)


def read_returns_table(text: str) -> list[PrintedReturn]:
    """Rows of a printed "Cheque Return Details" table, if the statement has one."""
    out: list[PrintedReturn] = []
    m = RETURNS_HEADING.search(text)
    if not m:
        return out
    misses = 0
    for line in text[m.end():].splitlines():
        row = RETURNS_ROW.search(line.strip())
        if not row:
            misses += 1
            if out and misses > 2:  # the table has ended
                break
            continue
        misses = 0
        d = parse_date(row.group("date"))
        amount = parse_amount(row.group("amount"))
        if d is None or amount is None:
            continue
        kind = (row.group("type") or "inward").lower()
        out.append(PrintedReturn(date=d, cheque_no=row.group("cheque").lstrip("0") or "0", amount=amount,
                                 reason=row.group("reason").strip(), inward=kind.startswith("i")))
    return out
