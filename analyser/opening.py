"""Where a statement prints its opening balance, asked of Claude only when the figure we found does not match
the entries and everything else adds up.

The entries prove what the account started with (the first balance, less the first entry). A printed figure
that disagrees may be another one: a summary box with its figures under its labels, the day the account was
opened. Claude sees the first and last page, hidden (digits as 9, words as x, only a statement's labels kept),
and points at the places it could be. We read the figures there from our own copy, and one counts only when it is
exactly what the entries start from, or a balance of the first day (verify.py: some banks print it so). So Claude can clear a figure we picked wrongly, and nothing else.

    find_opening(loaded, path, password, reader) -> bool    (True: found, `loaded` now adds up)
"""
from __future__ import annotations

import logging
import re
from decimal import Decimal

from analyser.layout_ai import (
    CELL,
    DATE,
    MAX_LINES,
    _hide,
    _hide_top,
    _is_entry,
    page_text,
)
from analyser.readers.generic import OPENING_PATTERNS
from analyser.readers.layout import page_geometry
from analyser.unlock import open_statement
from analyser.verify import verify

log = logging.getLogger(__name__)

# How banks name an opening balance, beside the labels layout_ai already keeps. Never a name or a place.
OPENING_WORDS = frozenset("""
b before began begin beginning bf bfwd brought carried commencement earlier f first forward fwd initial last ob
open opened previous prior start started starting this
""".split())
_FIGURE = re.compile(r"(-?)\s*(\d[\d,]*\.\d\d)(?!\d)\s*\(?(cr|dr)?\b", re.I)


def opening_text(path, password: str | None = None) -> str:
    """The first page and the last, as [x=N] cells. Entries are blanked here already (their figures are never
    an opening balance), unless the line itself says "opening balance"."""
    from analyser.excel import is_excel
    if is_excel(path):
        lines = _sheet_lines(path, password)
    else:
        with open_statement(path, password) as pdf:
            pages = [pdf.pages[0]] + ([pdf.pages[-1]] if len(pdf.pages) > 1 else [])
            lines = [line for page in pages for line in page_text(page_geometry(page)).splitlines()]
    return "\n".join(_hide(line, words=True) if _is_entry(line) and not OPENING_PATTERNS.search(CELL.sub("", line))
                     else line for line in lines)


def _sheet_lines(path, password: str | None) -> list[str]:
    from analyser.excel import _as_money, _looks_like_entry, read_sheets
    rows = max(read_sheets(path, password), key=len, default=[])
    if len(rows) > 2 * MAX_LINES:
        rows = rows[:MAX_LINES] + rows[-MAX_LINES:]
    out = []
    for row in rows:
        entry = _looks_like_entry(row) and not OPENING_PATTERNS.search(" ".join(row))
        cells = [f"[x={i * 100}] " + (_hide(_as_money(c), words=True) if entry else _as_money(c).replace("[", "("))
                 for i, c in enumerate(row) if c]
        if cells:
            out.append("  ".join(cells))
    return out


def hide_opening(text: str) -> str | None:
    """The pages as Claude may see them: every digit outside a date is 9, and every word is x but a statement's
    own labels. None (nothing is sent) if a real digit is left."""
    out = []
    for line in text.splitlines():
        entry = _is_entry(line) and not OPENING_PATTERNS.search(CELL.sub("", line))
        out.append("".join(part if CELL.fullmatch(part) else
                           _hide(part, words=True) if entry else _hide_top(part, OPENING_WORDS)
                           for part in CELL.split(line)))
    hidden = "\n".join(out)
    if re.search(r"[0-8]", DATE.sub("", CELL.sub("", hidden))):
        log.warning("Opening balance not asked of Claude: digits left after hiding")
        return None
    return hidden


def figure_at(text: str, line_no: int, cell: int) -> Decimal | None:
    """The one figure in the cell pointed at, on our own copy. None for no figure there, or more than one."""
    lines = text.splitlines()
    if not 1 <= line_no <= len(lines):
        return None
    for x, words in re.findall(r"\[x=(\d+)\] ([^\[]*)", lines[line_no - 1]):
        found = _FIGURE.findall(words)
        if int(x) == cell and len(found) == 1:
            minus, digits, side = found[0]
            value = Decimal(digits.replace(",", ""))
            return -value if minus or side.lower() == "dr" else value
    return None


def find_opening(loaded, path, password: str | None, reader) -> bool:
    st = loaded.statement
    if reader is None or not loaded.opening_unclear:
        return False
    try:
        text = opening_text(path, password)
        hidden = hide_opening(text)
        if hidden is None:
            return False
        printed = f"{abs(st.printed_opening):.2f}"
        tried = [(n, int(x)) for n, line in enumerate(text.splitlines(), 1)
                 for x, words in re.findall(r"\[x=(\d+)\] ([^\[]*)", line)
                 if any(digits.replace(",", "") == printed for _, digits, _ in _FIGURE.findall(words))]
        values = [figure_at(text, *place) for place in reader.opening(hidden, tried)]
    except Exception as e:  # noqa: BLE001 - never worse than without Claude
        log.warning("Opening balance not looked up: %s", type(e).__name__)
        return False
    was, last = st.printed_opening, st.transactions[-1].balance
    # What the entries start from first; then, by verify's rule, a balance of the first day (TMB prints it so)
    for value in sorted((v for v in values if v is not None), key=lambda v: v != st.opening_balance):
        if value == last and value != st.opening_balance:
            continue  # the closing balance: on a one-day statement it is a first-day balance too
        st.printed_opening = value
        check = verify(st)
        if check.ok:
            loaded.check = check
            return True
    st.printed_opening = was
    return False
