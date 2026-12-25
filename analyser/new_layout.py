"""Reading a statement our profiles don't cover: a bank we have no profile for, or a known bank whose
layout changed. Used only after the normal reading has refused the file.

    Step 2a (free): read it with each of our banks' reader settings in turn. Many banks print the same
                    kind of table, so one of them often fits.
    Step 2b (Claude): Claude names the columns from page 1's text (see layout_ai), and our reader reads
                    every page with those names.

Either way every figure comes from the PDF, and the statement is used only when every balance adds up.

    load_new_layout(path, password, hint=None) -> LoadedStatement | None
    first_page_text(path, password)            -> page 1 as Claude is shown it
    build_profile(loaded)                      -> a ready profile for the developer to check and add
"""
from __future__ import annotations

import re
from dataclasses import fields, replace
from pathlib import Path

from analyser.details import read_details
from analyser.detect import UNKNOWN, detect_bank, header_text
from analyser.engine import (
    MAX_PAGES,
    LoadedStatement,
    TooLong,
    _page_png,
    covering_period,
    second_options,
)
from analyser.layout_ai import MAX_LINES, LayoutHint, page_text
from analyser.model import Statement
from analyser.profiles import load_profiles
from analyser.readers.generic import ReaderOptions, read_statement
from analyser.readers.layout import page_geometry, page_geometry_sets
from analyser.readers.parallel import page_layouts
from analyser.repair import repairable
from analyser.selffix import read_well
from analyser.unlock import open_statement
from analyser.verify import VerifyResult, settle_opening, verify

MIN_ROWS = 3  # fewer entries than this adding up proves nothing about the layout
SKIPPED_SHARE = 50  # at most one row in this many may be skipped (a footer line looking like an entry)

POOL_NOTE = "New bank layout, read automatically: check the name and a few entries."
CLAUDE_NOTE = "New bank layout, set up automatically: check the name and a few entries."

# The first four letters of an IFSC code name the bank (for a bank we have no profile for)
IFSC_BANKS = {
    "SBIN": "State Bank of India", "PUNB": "Punjab National Bank", "UBIN": "Union Bank of India",
    "BKID": "Bank of India", "CBIN": "Central Bank of India", "UCBA": "UCO Bank", "PSIB": "Punjab & Sind Bank",
    "KARB": "Karnataka Bank", "SIBL": "South Indian Bank", "CSBK": "CSB Bank", "DLXB": "Dhanlaxmi Bank",
    "INDB": "IndusInd Bank", "RATN": "RBL Bank", "DCBL": "DCB Bank", "JAKA": "J&K Bank", "AUBL": "AU Small Finance Bank",
    "ESFB": "Equitas Small Finance Bank", "UJVN": "Ujjivan Small Finance Bank", "IDIB": "Indian Bank",
    "BARB": "Bank of Baroda", "CNRB": "Canara Bank", "IOBA": "Indian Overseas Bank", "MAHB": "Bank of Maharashtra",
    "HDFC": "HDFC Bank", "ICIC": "ICICI Bank", "UTIB": "Axis Bank", "KKBK": "Kotak Mahindra Bank",
    "YESB": "Yes Bank", "IDFB": "IDFC FIRST Bank", "FDRL": "Federal Bank", "KVBL": "Karur Vysya Bank",
    "CIUB": "City Union Bank", "TMBL": "Tamilnad Mercantile Bank", "DBSS": "DBS Bank India",
    "SVCB": "SVC Co-operative Bank", "TJSB": "TJSB Sahakari Bank", "NKGS": "NKGSB Co-op Bank",
    "SRCB": "Saraswat Bank", "COSB": "Cosmos Bank", "APGB": "Andhra Pradesh Grameena Vikas Bank",
    "PKGB": "Pragathi Krishna Gramin Bank", "KVGB": "Karnataka Vikas Grameena Bank", "TNSC": "TN State Apex Co-op Bank",
}
IFSC = re.compile(r"\b([A-Z]{4})0[A-Z0-9]{6}\b")


def pool_options() -> list[tuple[str, ReaderOptions]]:
    """Our generic reader, then each bank's reader settings, every one also knowing the heading names
    all our banks taught us. (name, options), cheapest and most general first."""
    profiles = load_profiles()
    all_columns = [rule for p in profiles for rule in ReaderOptions.from_profile(p.raw).extra_columns]
    out, seen = [("generic", ReaderOptions(extra_columns=all_columns))], set()
    for p in profiles:
        opt = ReaderOptions.from_profile(p.raw)
        opt = replace(opt, extra_columns=opt.extra_columns + [r for r in all_columns if r not in opt.extra_columns],
                      totals_pattern="", totals_per_section=False)  # another bank's printed totals mean nothing here
        key = repr(replace(opt, extra_columns=[]))
        if key not in seen and opt != out[0][1]:
            seen.add(key)
            out.append((p.id, opt))
    out.append(("one date a day", replace(out[0][1], date_once_a_day=True)))
    return out


def bank_label(header: str, known: str) -> str:
    """What to call the bank in the report: its profile id if we know it, else its name from the IFSC code."""
    if known != UNKNOWN:
        return known
    for code in IFSC.findall(header):
        if code in IFSC_BANKS:
            return IFSC_BANKS[code]
    return "New bank"


def trusted(st: Statement, check: VerifyResult) -> bool:
    """Every balance adds up over enough entries, and hardly any line that looked like an entry was skipped."""
    return check.ok and _enough_read(st)


def opening_to_check(st: Statement, check: VerifyResult) -> bool:
    """As trusted, but the printed opening balance is another figure than the entries start from."""
    return check.only_opening_off and _enough_read(st)


def _enough_read(st: Statement) -> bool:
    skipped = sum("skipped" in w or "unreadable" in w for w in st.warnings)
    return len(st.transactions) >= MIN_ROWS and skipped * SKIPPED_SHARE <= len(st.transactions)


def first_page_text(path: str | Path, password: str | None = None) -> str:
    """Page 1 as Claude is shown it; when page 1 is short (a cover page), the top of page 2 too."""
    with open_statement(path, password) as pdf:
        geos = [page_geometry(pdf.pages[0])]
        if len(pdf.pages) > 1 and len(geos[0].lines) < MAX_LINES // 2:
            geos.append(page_geometry(pdf.pages[1]))
    parts = [page_text(geos[0])]
    if len(geos) > 1:
        parts.append(page_text(geos[1], MAX_LINES - len(geos[0].lines)))
    return "\n".join(parts)


def load_new_layout(path: str | Path, password: str | None = None, hint: LayoutHint | None = None,
                    with_picture: bool = False, near_miss: bool = False,
                    closest: bool = False) -> LoadedStatement | None:
    """Read with our banks' settings (no hint) or with Claude's column names (hint). The first reading
    whose balances all add up wins, then one where only the printed opening balance is off; None when none does. near_miss: when none does, the reading closest to
    adding up (a few spots off, see repair.repairable), not added up, for step 2c to repair; None when
    none is that close. closest: when none does, the one with the most entries that follow, however many are off, for the
    self-fix (selffix_run.py)."""
    if hint is not None:
        base = hint.options()
        tries = [("claude", base)] + [("claude", opt) for _, opt in second_options(base)]
    else:
        tries = pool_options()
    with open_statement(path, password) as pdf:
        pages = len(pdf.pages)
        if pages > MAX_PAGES:
            raise TooLong(f"This statement has {pages} pages; the most I can read in one go is {MAX_PAGES}.")
        known = detect_bank(pdf).bank
        header = header_text(pdf.pages[0].extract_text() or "")
        bank = bank_label(header, known)
        if hint is not None and bank == "New bank":  # the IFSC code beats Claude's guess (it once said Karnataka for KKBK)
            bank = hint.bank_name
        keys = list(dict.fromkeys((opt.y_tolerance, opt.use_text_flow) for _, opt in tries))
        layouts = page_layouts(path, password, pages, keys)
        if layouts is None:  # a short statement: each page parsed once here, for every setting
            sets = [page_geometry_sets(page, keys) for page in pdf.pages]
            layouts = {key: [s[k] for s in sets] for k, key in enumerate(keys)}
        found, opening, near, most = None, None, None, 0
        for how, opt in tries:
            try:
                st = read_statement(pdf, bank, opt, geometries=layouts[(opt.y_tolerance, opt.use_text_flow)])
            except Exception:  # a setting that cannot cope with this layout is simply not the answer
                continue
            check = settle_opening(st, verify(st))
            if trusted(st, check):
                found = st, check, how, opt
                break
            if opening is None and opening_to_check(st, check):  # another setting may still read it all
                opening = st, check, how, opt
            if near_miss and repairable(st, check) and (near is None or len(check.breaks) < len(near[1].breaks)):
                near = st, check, how, opt
            if closest and (well := read_well(st)) > most:
                near, most = (st, check, how, opt), well
        found = found or opening or near
        if found is None:
            return None
        st, check, how, opt = found
        own = next((p.raw for p in load_profiles() if p.id == known), None)
        details = read_details(header, own)
        picture = _page_png(pdf.pages[0]) if with_picture else b""
    if hint is not None:  # Claude's name was checked against the page; it wins (the account number is ours)
        details.holder = hint.holder or details.holder
        details.period_from = hint.period_from or details.period_from
        details.period_to = hint.period_to or details.period_to
    st.account_holder, st.account_no, st.overdraft = details.holder, details.account_no, details.overdraft
    st.period_from = details.period_from or st.period_from
    st.period_to = details.period_to or st.period_to
    if st.merged_sections > 1:
        st.period_from, st.period_to = covering_period(st.period_from, st.period_to, st.transactions)
    return LoadedStatement(statement=st, check=check, file_name=Path(path).name, first_page_png=picture,
                           new_layout="claude" if hint is not None else f"pool:{how}",
                           suggested_profile={"reader": reader_section(opt)}, header=header, reader_options=opt)


def lacks_details(st: Statement) -> bool:
    """A free reading that found no holder name, or a bank only Claude can name from the page."""
    return not st.account_holder or st.bank == "New bank"


def fill_details(loaded: LoadedStatement, hint: LayoutHint) -> None:
    """A free reading that added up but found no holder name (Claude's is checked against the page) or no bank."""
    st = loaded.statement
    st.account_holder = st.account_holder or hint.holder
    if st.bank == "New bank" and hint.bank_name:
        st.bank = hint.bank_name
        for t in st.transactions:
            t.bank = hint.bank_name


# Reader settings a profile can hold (generic.ReaderOptions.from_profile), and their names in the file
_SWITCHES = {"description_join": "description_join", "rows_split_across_pages": "rows_split_across_pages",
             "grouped_balance": "grouped_balance", "y_tolerance": "y_tolerance", "fold_into_description": "fold_into_description",
             "short_ref_is_cheque": "short_ref_is_cheque", "cheque_max_digits": "cheque_max_digits",
             "use_text_flow": "use_text_flow", "description_spills": "description_spills",
             "date_once_a_day": "date_once_a_day"}


def reader_section(opt: ReaderOptions) -> dict:
    """The `reader:` part of a profile that reads the way `opt` does (printed totals left out: those
    patterns belong to the bank they came from)."""
    default = ReaderOptions()
    section: dict = {}
    if opt.extra_columns:
        section["columns"] = dict(opt.extra_columns)
    if opt.heading_names:
        section["headings"] = list(opt.heading_names)
    known = {f.name for f in fields(ReaderOptions)}
    for attr, key in _SWITCHES.items():
        value = getattr(opt, attr)
        if attr in known and value != getattr(default, attr):
            section[key] = list(value) if isinstance(value, tuple) else value
    return section


def holder_pattern(header: str, holder: str) -> str:
    """A pattern that finds the holder's name where this statement prints it ("Customer Name: ..."), or ""
    when the name sits on a line without a label (then the generic patterns have to do)."""
    if not holder:
        return ""
    for line in header.splitlines():
        at = line.upper().find(holder.upper())
        label = line[:at].strip() if at >= 0 else ""
        if at < 0 or not re.search(r"[A-Za-z]{2}", label):
            continue
        rest = line[at + len(holder):].split()
        end = rf"\s+{re.escape(rest[0])}" if rest else r"\s*$"
        pattern = rf"{re.escape(label)}\s*(?P<h>.+?){end}"
        if read_details(header, {"details": {"holder": pattern}}).holder.upper() == holder.upper():
            return pattern
    return ""


def build_profile(loaded: LoadedStatement) -> dict:
    """The profile for the developer to check and add to readers/profiles/: name, how to recognise the bank (its IFSC code),
    where the holder's name is, and the reader settings that made every balance add up."""
    st = loaded.statement
    codes = IFSC.findall(loaded.header)
    name = st.bank if st.bank != "New bank" else (f"Bank {codes[0]}" if codes else "New bank")
    profile: dict = {"id": re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or "new_bank", "name": name}
    if codes:
        profile["detect"] = {"header": [rf"\b{codes[0]}0\w{{6}}\b"]}
    if pattern := holder_pattern(loaded.header, st.account_holder):
        profile["details"] = {"holder": pattern}
    profile["reader"] = loaded.suggested_profile.get("reader", {})
    return profile

