"""The engine: statement PDFs in, checked statements and a report out.

    load_statement(path, password)  -> LoadedStatement (read + balance check)
    build_report(paths_and_passwords, out_pdf) -> report PDF (+ JSON) for one borrower

Front doors (command line now, website and WhatsApp later) only call these.
"""
from __future__ import annotations

import io
import re
from dataclasses import dataclass, field, replace
from itertools import combinations
from pathlib import Path

from analyser.amount_shift import shift_amounts
from analyser.details import read_details
from analyser.detect import UNKNOWN, detect_bank, header_text
from analyser.model import Statement
from analyser.profiles import load_profiles
from analyser.readers.generic import ReaderOptions, read_statement
from analyser.readers.layout import page_geometry
from analyser.readers.parallel import page_layouts
from analyser.unlock import StatementError, open_statement
from analyser.verify import VerifyResult, printed_checks, settle_opening, verify

FIRST_PAGE_DPI = 110
MAX_PAGES = 1000  # longer files are refused at once: about 1 MB of memory a page at worst, on a 2 GB server
MAX_SUSPECT_BREAKS = 5  # a known layout with more broken rows than this (and 20% of rows) is a misread


@dataclass
class LoadedStatement:
    statement: Statement
    check: VerifyResult
    file_name: str = ""
    first_page_png: bytes = field(default=b"", repr=False)  # picture of page 1 for the report
    second_reading: str = ""  # the other method(s) it took to make it add up; "" = read normally
    # A layout no profile covers, read anyway (see new_layout): "pool:<bank whose settings fit>" or "claude"
    new_layout: str = ""
    suggested_profile: dict = field(default_factory=dict, repr=False)  # for the developer to check and save
    header: str = field(default="", repr=False)  # page 1's text above the table (new layouts: to build a profile)
    reader_options: object = field(default=None, repr=False)  # the ReaderOptions it was read with (for 2c)
    # Entries are off: True = every printed figure was read and is in its place, so the statement itself is wrong;
    # False = we may have misread it, so it is never called suspicious; None = not looked at (see whose_mistake)
    own_numbers: bool | None = None

    @property
    def supported(self) -> bool:
        """True when every balance adds up."""
        return self.check.ok

    @property
    def reportable(self) -> bool:
        """A report can be made from it: it adds up, or it is a layout we know whose numbers don't
        (then it is reported as suspicious). An unknown bank, a layout that reads no rows or breaks
        on most of them is a reading failure, not a finding: those are refused."""
        c, st = self.check, self.statement
        if c.ok:
            return True
        if st.bank == UNKNOWN or not st.transactions or st.opening_balance is None:
            return False
        if self.own_numbers:  # the bank's or an editor's mistakes: always reported, however many (the owner, 25 Dec 2026)
            return True
        return len(c.breaks) <= max(MAX_SUSPECT_BREAKS, c.rows_checked // 5)

    @property
    def reader_gap(self) -> bool:
        """Readable, but it does not add up and the reader itself missed something (an amount it could not
        place, a row it could not read): the gap is ours to look at, not a finding about the statement."""
        if self.check.ok or not self.reportable or self.own_numbers:
            return False
        return self.own_numbers is False or self._missed_something()

    def _missed_something(self) -> bool:
        st = self.statement
        missed = set(st.unplaced) | {int(m.group(1)) for w in st.warnings
                                     if re.search(r"skipped|unreadable|no amount", w)
                                     and (m := re.match(r"page (\d+):", w))} | balances_out_of_step(st, self.check)
        # Only where the reader missed something on the same page (or the page before: a row lost at the
        # foot of a page breaks the first row of the next): an unrelated miss elsewhere excuses nothing
        return bool(self.check.breaks) and all(b.page_no in missed or b.page_no - 1 in missed
                                                for b in self.check.breaks)

    @property
    def opening_unclear(self) -> bool:
        """Every entry adds up and only the printed opening balance is another figure: to be compared with
        the original, never suspicious (banks print it in odd places, or after the first entries)."""
        return self.reportable and self.check.only_opening_off

    @property
    def suspicious(self) -> bool:
        return self.reportable and not self.check.ok and not self.reader_gap and not self.opening_unclear


def whose_mistake(loaded: LoadedStatement, geometries) -> None:
    """Entries are off: is it the statement, or our reading? Sets own_numbers. When in doubt it is ours: a lender must
    never be told that a genuine statement is suspicious because of our mistake."""
    if loaded.check.ok or not loaded.check.breaks or loaded.statement.bank == UNKNOWN:
        return
    from analyser.selffix import lay_out, nothing_left
    try:
        sheet = lay_out(geometries, loaded.reader_options)
        loaded.own_numbers = (not loaded._missed_something()
                              and nothing_left(sheet, loaded.statement, loaded.check, sheet.pages, {}))
    except Exception:  # noqa: BLE001 - it could not be shown that the statement is wrong
        loaded.own_numbers = False


def balances_out_of_step(st, check) -> set[int]:
    """Pages where the balances that don't add up are read one entry late or early: with every balance
    on the run moved one entry up (or down), those entries add up. A bank does not print that; our reader
    does, when a balance sits nearer the next row than its own (shaker balance_lower 0.9 on BOB page 7).
    Such a page is our gap to look at, never a finding."""
    tx = st.transactions
    by_page: dict[int, list[int]] = {}
    for b in check.breaks:
        by_page.setdefault(b.page_no, []).append(b.index)

    def adds_up(i: int, k: int) -> bool:
        before, after = i - 1 + k, i + k
        if not (0 <= before < len(tx) and 0 <= after < len(tx)):
            return False
        a, b = tx[before].balance, tx[after].balance
        return a is not None and b is not None and a + tx[i].credit - tx[i].debit == b

    out = set()
    for page, idx in by_page.items():
        if len(idx) < 2:
            continue
        # the run's two ends never add up either way (half on, half off): at least half the rest must
        if any((n := sum(adds_up(i, k) for i in idx)) >= 2 and n * 2 >= len(idx) for k in (1, -1)):
            out.add(page)
    return out


# Other ways of reading a page, tried when a statement does not add up: (what to call it, setting, value).
# None of them touches a figure; they only change how the text on the page is put together.
SECOND_METHODS = (
    ("overlapping text kept apart", "use_text_flow", True),
    ("spilled text put back", "description_spills", True),
    ("tighter line spacing", "y_tolerance", 1.5),
    ("lines that are not entries left out", "skip_marker_lines", True),
)
# Tried last and never mixed with the others: every mix would double the time a suspicious statement takes
ALONE_METHODS = (("date carried down to the entries without one", "date_once_a_day", True),)


def second_options(options: ReaderOptions):
    """(methods, reader options) for each other way to read, in the order they are tried: each method
    alone, then several together."""
    useful = [m for m in SECOND_METHODS
              if (getattr(options, m[1]) > m[2] if m[1] == "y_tolerance" else getattr(options, m[1]) != m[2])]
    for size in range(1, len(useful) + 1):
        for methods in combinations(useful, size):
            yield methods, replace(options, **{setting: value for _, setting, value in methods})
    for method in ALONE_METHODS:
        if getattr(options, method[1]) != method[2]:
            yield (method,), replace(options, **{method[1]: method[2]})


def second_reading(first: Statement, options: ReaderOptions, read) -> tuple[Statement, VerifyResult, str] | None:
    """Read again with each other method, then with several together. `read(options)` gives a Statement.
    Returns (statement, check, methods used) for the first reading that can be trusted, else None."""
    for methods, opt in second_options(options):
        try:
            st = read(opt)
        except Exception:  # a method that cannot cope with this layout is simply not the answer
            continue
        check = verify(st)
        if _trusted(st, check, first):
            return st, check, ", ".join(name for name, _, _ in methods)
    return None


def _trusted(st: Statement, check: VerifyResult, first: Statement) -> bool:
    """Everything adds up, and not because something was left out: no row skipped, no fewer entries,
    and every printed figure the first reading compared is still compared."""
    return (check.ok
            and len(st.transactions) >= len(first.transactions)
            and not any("skipped" in w or "unreadable" in w for w in st.warnings)
            and set(printed_checks(first)) <= set(printed_checks(st))
            and st.merged_sections >= first.merged_sections)


def covering_period(printed_from, printed_to, transactions):
    """The period of several statements merged into one PDF: page 1 prints only the first one's, so it is
    widened to take in every entry."""
    dates = [t.date for t in transactions]
    start = min([d for d in (printed_from, min(dates, default=None)) if d], default=None)
    end = max([d for d in (printed_to, max(dates, default=None)) if d], default=None)
    return start, end


def _page_png(page) -> bytes:
    try:
        img = page.to_image(resolution=FIRST_PAGE_DPI).original
        buf = io.BytesIO()
        img.convert("RGB").save(buf, format="PNG", optimize=True)
        return buf.getvalue()
    except Exception:
        return b""  # the picture is nice to have; never fail the report over it


class UnknownFormat(StatementError):
    """The statement is from a bank (or a layout) we have no profile for."""


class TooLong(StatementError):
    """More pages than can be read safely in one go."""


def load_statement(path: str | Path, password: str | None = None, statement_no: int = 1,
                   with_picture: bool = False, known_only: bool = False) -> LoadedStatement:
    """known_only: refuse a bank we have no profile for straight away, before the slow page reading.
    An Excel file goes to excel.load_excel."""
    from analyser.excel import NOT_EXCEL, is_excel, load_excel
    if is_excel(path):
        return load_excel(path, password)
    if Path(path).suffix.lower() in (".xls", ".xlsx") and Path(path).is_file():
        with Path(path).open("rb") as f:
            if f.read(5) != b"%PDF-":  # some banks' ".xls" is a web page or plain text
                raise StatementError(NOT_EXCEL)
    profiles = {p.id: p for p in load_profiles()}
    with open_statement(path, password) as pdf:
        if len(pdf.pages) > MAX_PAGES:
            raise TooLong(f"This statement has {len(pdf.pages)} pages; the most I can read in one go is "
                          f"{MAX_PAGES}. Download it in parts (a few months each) and send those.")
        bank = detect_bank(pdf).bank
        if known_only and bank == UNKNOWN:
            raise UnknownFormat("unknown bank format")
        raw = profiles[bank].raw if bank != UNKNOWN else None
        options = ReaderOptions.from_profile(raw)
        layouts: dict = {}  # page layouts by the settings that change them, so each is worked out once
        pages = len(pdf.pages)

        def key_of(opt: ReaderOptions) -> tuple[float, bool]:
            return opt.y_tolerance, opt.use_text_flow

        def fetch(keys) -> None:
            """Work out the layouts for these settings, every page parsed once for all of them."""
            keys = [k for k in dict.fromkeys(keys) if k not in layouts]
            found = page_layouts(path, password, pages, keys) if keys else None
            layouts.update(found or dict.fromkeys(keys))  # None: read_statement reads the pages itself

        def read(opt: ReaderOptions) -> Statement:
            fetch([key_of(opt)])
            st = read_statement(pdf, bank, opt, statement_no=statement_no, geometries=layouts[key_of(opt)])
            shift_amounts(st)  # only does anything when the balances don't add up
            return st

        st = read(options)
        check, how = verify(st), ""
        if not check.ok:
            # Every other method's layouts in one pass over the pages, not one pass per method
            fetch(key_of(opt) for _, opt in second_options(options))
        if not check.ok and (again := second_reading(st, options, read)):
            st, check, how = again
        check = settle_opening(st, check)
        details = read_details(header_text(pdf.pages[0].extract_text() or ""), raw)
        picture = _page_png(pdf.pages[0]) if with_picture else b""
        used = replace(options, **{setting: value for name, setting, value in (*SECOND_METHODS, *ALONE_METHODS)
                                   if name in how.split(", ")}) if how else options
        loaded = LoadedStatement(statement=st, check=check, file_name=Path(path).name, first_page_png=picture,
                                 second_reading=how, reader_options=used)
        if check.breaks and bank != UNKNOWN:
            whose_mistake(loaded, layouts.get(key_of(used))
                          or [page_geometry(page, used.y_tolerance, used.use_text_flow) for page in pdf.pages])
    st.account_holder = details.holder
    st.account_no = details.account_no
    st.overdraft = details.overdraft
    # The period printed on the statement wins over the first/last transaction dates
    st.period_from = details.period_from or st.period_from
    st.period_to = details.period_to or st.period_to
    if st.merged_sections > 1:
        st.period_from, st.period_to = covering_period(st.period_from, st.period_to, st.transactions)
    return loaded
