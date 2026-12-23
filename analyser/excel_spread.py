"""Excel rows where one entry is spread over several rows, put back as one row each.

A PDF turned into Excel keeps the page's printed lines: the date on one row, the amounts on the next, the
description above and below, a date cut in two ("01-Jul-20" / "26"), the heading and page notes repeated.

    join_rows(rows, name_columns)  -> list[Section]: the columns and the entries under each heading

The row holding the balance is the entry. The rows between two of them are shared out so that every entry gets
one whole date and, where text is printed above and below the amounts, about as much of each. Used as a second
reading only: excel.py keeps it when every balance adds up.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field

from analyser.readers.generic import OPENING_PATTERNS, STOP_PATTERNS
from analyser.readers.parse import parse_amount, parse_date

Row = list[str]
Columns = dict[int, str]
BREAK = "\x1f"  # between the lines of one cell

MAX_HEADING = 4  # rows a heading can run over
MAX_SIDE = 14  # rows of text an entry can have above or below its amounts
MONEY = ("debit", "credit", "amount", "balance")
TEXT = ("date", "value_date", "description", "ref_no", "cheque_no", "code")
NO_DATE = 1000  # what an entry without a whole date costs
SHORT_YEAR = 7  # a two-digit year may be a cut one ("20" of 2026)

_TIME = re.compile(r"\b\d{1,2}:\d{2}(:\d{2})?(\s*[ap]\.?m\b\.?)?", re.I)
_DATE = re.compile(r"\d{1,2}[-/. ]?([a-z]{3,9}|\d{1,2})[-/., ]*(\d{4}|\d{2})", re.I)
_MONTH = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*"
_DATE_PART = re.compile(rf"(?![\d,]+\.\d\d$)\(?[\d\-/.,' ]*({_MONTH})?[\d\-/.,' ]*\)?", re.I)  # not "12,345.36"
_WHOLE_AMOUNT = re.compile(r"\W*[\d,]*\d\.\d{2}\W*(cr|dr)?\W*", re.I)
# How a payment's text starts, at any bank ("UPI/5812" is the rest of one)
_START = re.compile(r"(upi[a-z]*[/\-: ](?!\d{1,6}$)|(neft|imps|rtgs|n?ach|ecs|atm|pos|clg|chq|cash|inf|ift|mmt|trf|bil|cms|cam|emi"
                    r"|wdl|dep|by|to|int|interest|chrg|charges?|s?gst|cgst|sms|cheque|transfer|salary)\b)", re.I)
_SUMMARY = re.compile(r"\b(total|closing|carried|c/f|page)\b", re.I)


@dataclass
class Entry:
    number: int  # the sheet's row with the balance
    cells: Row


@dataclass
class Section:
    columns: Columns
    entries: list[Entry] = field(default_factory=list)


@dataclass
class _Main:
    at: int  # position in the sheet
    columns: Columns
    amounts: list[int] = field(default_factory=list)  # rows that hold only its amount (printed higher or lower)


@dataclass
class Joined:
    sections: list[Section]
    first_heading: int  # rows above it are the account's details
    unused: list[int]  # rows no entry took
    text_above: bool  # text is printed above the amounts too


def _heading_at(rows: list[Row], i: int, name_columns: Callable) -> tuple[Columns, int] | None:
    """The columns of a heading starting at this row, and how many rows it takes."""
    if not any(rows[i]):
        return None
    joined: Row = []
    for k in range(1, MAX_HEADING + 1):
        if i + k > len(rows) or any(re.search(r"\d", c) for c in rows[i + k - 1]):
            return None
        row = rows[i + k - 1]
        width = max(len(joined), len(row))
        joined = [f"{a} {b}".strip() for a, b in zip(joined + [""] * (width - len(joined)), row + [""] * (width - len(row)))]
        columns = name_columns(joined)
        if columns:
            return columns, k
    return None


def _headings(rows: list[Row], name_columns: Callable) -> dict[int, tuple[Columns, int]]:
    out, i = {}, 0
    while i < len(rows):
        found = _heading_at(rows, i, name_columns)
        if not found:
            i += 1
            continue
        # A line above the heading can be joined to it by mistake: drop it while the rest still is a heading
        while found[1] > 1 and (shorter := _heading_at(rows, i + 1, name_columns)) and shorter[1] < found[1] \
                and len(shorter[0]) >= len(found[0]):
            i, found = i + 1, shorter
        columns, k = found
        # What is left of the heading's words: "(Dr)", "Balance", "(dd/mm/yyyy)"
        while k < MAX_HEADING and i + k < len(rows) and _rest_of_heading(rows[i + k], columns):
            row = rows[i + k]
            both = [f"{a} {b}".strip() for a, b in zip(_joined(rows, i, k, len(row)), row)]
            columns = name_columns(both) or columns
            k += 1
        out[i] = columns, k
        i += k
    return out


def _joined(rows: list[Row], i: int, k: int, width: int) -> Row:
    return [" ".join(r[c] for r in rows[i:i + k] if c < len(r) and r[c]) for c in range(width)]


def _rest_of_heading(row: Row, columns: Columns) -> bool:
    cells = [c for c in row if c]
    if not cells or any(re.search(r"\d", c) for c in cells) or OPENING_PATTERNS.search(" ".join(cells)):
        return False
    known = re.compile(r"(\W*\b(date|no|number|id|amt|amount|balance|inr|rs|dr|cr|d+\W+m+\W+y+|wal|it|name|ref|reference"
                       r"|chq|cheque|br)\b\W*)+", re.I)
    return all(known.fullmatch(c) or len(c) <= 12 and i not in columns for i, c in enumerate(row) if c) \
        and any(known.fullmatch(c) for c in cells)


def _number(row: Row, columns: Columns, *fields: str) -> bool:
    """A figure in one of these columns, other than zero for the amounts."""
    for i, fld in columns.items():
        if fld in fields and i < len(row) and re.search(r"\d", row[i]):
            value = parse_amount(row[i])
            if value is not None and (value or fld == "balance"):
                return True
    return False


def _is_part(row: Row, columns: Columns) -> bool:
    """Could these cells be a piece of an entry? Not a footer, a page number or an address line."""
    line = "  ".join(c for c in row if c)
    if not line or STOP_PATTERNS.search(line) or re.search(r"\bpage\b", line, re.I):
        return False
    text = False
    for i, cell in enumerate(row):
        if not cell:
            continue
        fld = columns.get(i)
        if fld in ("date", "value_date"):
            if not _DATE_PART.fullmatch(_TIME.sub("", cell).strip()):
                return False
        elif fld in MONEY and re.search(r"\w", cell) or fld is None and len(cell) > 40:
            return False
        text = text or fld in TEXT
    return text


def _cut_amounts(rows: list[Row], headings: dict) -> list[Row]:
    """Amounts cut in two by a narrow column ("1,23,456." / "19", "1,11,11,1" / "11.48") put back in one cell."""
    rows, columns = [list(r) for r in rows], None
    for at, row in enumerate(rows[:-1]):
        columns = headings[at][0] if at in headings else columns
        below = rows[at + 1]
        for i, fld in (columns or {}).items():
            if fld not in MONEY or i >= len(row) or i >= len(below) or not row[i] or not below[i]:
                continue
            cut = re.search(r"\d[.,]$|,\d{1,2}$", row[i]) or below[i].startswith(".") and "." not in row[i]
            if cut and re.fullmatch(r"[\d,]*\.?\d{0,2}\W*(cr|dr)?\W*", below[i], re.I) and _WHOLE_AMOUNT.fullmatch(row[i] + below[i]):
                row[i], below[i] = row[i] + below[i], ""
    return rows


def _date_text(parts: list[str]) -> str:
    """The date's pieces in one: "02-Jan-" + "2026". Times and a value date in brackets are left out."""
    whole = "".join(re.sub(r"\(.*?\)", "", _TIME.sub("", p)).strip() for p in parts)
    return whole if _DATE.fullmatch(whole) and parse_date(whole) else ""


def _column(rows: list[Row], columns: Columns, fld: str) -> list[str]:
    return [r[i] for r in rows for i, f in columns.items() if f == fld and i < len(r) and r[i]]


def join_rows(rows: list[Row], name_columns: Callable[[Row], Columns | None]) -> Joined | None:
    headings = _headings(rows, name_columns)
    if not headings:
        return None
    first = min(headings)
    rows = _cut_amounts(rows, headings)
    mains, loose, above = _sort_rows(rows, headings, first)
    if not mains:
        return None
    # Text above the amounts: as printed above the very first entry (after a page break it can be the rest of
    # the entry before). The same number of rows after every heading: that many each time (SBI). Else centred
    usual = above[0] if above else 0
    centred = usual > 0 and not (len(above) > 2 and above.count(usual) >= 0.95 * len(above))
    gaps = _gaps(mains, loose)
    ends, price = _share_out(rows, mains, gaps, centred, usual)
    if centred and price >= 1.5 * len(mains):  # never as much above as below: not centred after all
        ends, _ = _share_out(rows, mains, gaps, False, usual)

    sections: list[Section] = []
    used: set[int] = set()
    for k, main in enumerate(mains):
        mine = sorted({*gaps[k][ends[k]:], main.at, *gaps[k + 1][:ends[k + 1]]})
        used.update(mine, main.amounts)
        if not sections or sections[-1].columns is not main.columns:
            sections.append(Section(main.columns))
        sections[-1].entries.append(Entry(main.at + 1, _one_row(rows, main, mine)))
    heads = {i + n for i, (_, k) in headings.items() for n in range(k)}
    unused = [i for i in range(first, len(rows)) if i not in used and i not in heads and any(rows[i])]
    above_too = sum(ends[k] < len(gaps[k]) for k in range(len(mains)))
    return Joined(sections, first, unused, usual > 0 or above_too * 4 > len(mains))


def _sort_rows(rows: list[Row], headings: dict, first: int) -> tuple[list[_Main], list[int], list[int]]:
    """The rows with a balance, the rows that may belong to them, and how many text rows stand between each
    heading and its first entry."""
    mains: list[_Main] = []
    loose: list[int] = []
    alone: list[int] = []  # an amount without a balance
    above: list[int] = []
    columns, i, since = None, first, None
    closed = False  # the closing balance is printed: what follows are the bank's totals
    while i < len(rows):
        if i in headings:
            columns, k = headings[i]
            i, since, closed = i + k, 0, False
            continue
        row = rows[i]
        line = " ".join(c for c in row if c)
        near = " ".join([line, *(" ".join(rows[n]) for n in (i - 1, i + 1) if first <= n < len(rows) and n not in headings
                                 and not _number(rows[n], columns, *MONEY))])
        amount = _number(row, columns, "debit", "credit", "amount")
        if _number(row, columns, "balance"):
            opening = not amount and OPENING_PATTERNS.search(near)
            if re.search(r"\bclosing\s+balance\b", line, re.I):
                closed = True
            elif closed and not _date_text(_column([row], columns, "date")):
                pass
            elif opening:
                while loose and loose[-1] >= i - 1 and OPENING_PATTERNS.search(" ".join(rows[loose[-1]])):
                    loose.pop()
            elif not _SUMMARY.search(line) and not (_number(row, columns, "debit") and _number(row, columns, "credit")):
                mains.append(_Main(i, columns))
                if since is not None:
                    above.append(since)
                    since = None
        elif amount:
            if not _SUMMARY.search(line):
                alone.append(i)
        elif _is_part(row, columns) and not OPENING_PATTERNS.search(line):
            loose.append(i)
            since = since + 1 if since is not None else None
        i += 1
    for at in alone:
        _give(rows, mains, loose, at)
    return mains, sorted(loose), above


def _give(rows: list[Row], mains: list[_Main], loose: list[int], at: int) -> None:
    """An amount on a row of its own goes to the entry next to it that has none and whose balance needs it."""
    k = next((n for n, m in enumerate(mains) if m.at > at), len(mains))
    lacking = [n for n in (k - 1, k) if 0 <= n < len(mains) and not mains[n].amounts
               and not _number(rows[mains[n].at], mains[n].columns, "debit", "credit", "amount")]
    if len(lacking) == 2:
        amounts = {abs(parse_amount(c) or 0) for f in ("debit", "credit", "amount") for c in _column([rows[at]], mains[k].columns, f)}
        before, own, after = (parse_amount(_column([rows[mains[n].at]], mains[n].columns, "balance")[0])
                              if 0 <= n < len(mains) else None for n in (k - 2, k - 1, k))
        if after is not None and own is not None and abs(after - own) in amounts:
            lacking = [k]
        elif before is not None and own is not None and abs(own - before) in amounts:
            lacking = [k - 1]
    if len(lacking) == 1:
        mains[lacking[0]].amounts.append(at)
        columns = mains[lacking[0]].columns
        if any(c and columns.get(i) in TEXT for i, c in enumerate(rows[at])):
            loose.append(at)  # its text is shared out like any other row's


def _gaps(mains: list[_Main], loose: list[int]) -> list[list[int]]:
    """The loose rows before each entry, and after the last."""
    gaps: list[list[int]] = [[] for _ in range(len(mains) + 1)]
    k = 0
    for at in loose:
        while k < len(mains) and mains[k].at < at:
            k += 1
        gaps[k].append(at)
    return gaps


def _share_out(rows: list[Row], mains: list[_Main], gaps: list[list[int]], centred: bool, usual: int) -> tuple[list[int], int]:
    """How many of each gap's rows go to the entry above it: the cheapest way over the whole sheet."""
    starts = {i for m, gap in zip([*mains, mains[-1]], gaps) for i in gap
              if any(_START.match(c) for c in _column([rows[i]], m.columns, "description"))}
    texts = [bool(_column([rows[m.at]], m.columns, "description")) for m in mains]
    main_starts = [any(_START.match(c) for c in _column([rows[m.at]], m.columns, "description")) for m in mains]

    def cost(k: int, above: list[int], below: list[int]) -> int:
        main = mains[k]
        dates = _column([rows[i] for i in (*above, main.at, *below)], main.columns, "date")
        whole = _date_text(dates)
        price = NO_DATE if not whole else 0 if re.search(r"\d{4}$", whole) else SHORT_YEAR
        # The start of a payment's text inside an entry is probably the next entry's
        price += 3 * sum(i in starts for i in above[1:])
        price += 3 * (bool(above) and main_starts[k])
        price += 3 * sum(i in starts for i in (below if above or texts[k] else below[1:]))
        return price + (2 * abs(len(above) - len(below)) + abs(len(above) - usual) if centred else 2 * abs(len(above) - usual))

    # best[t]: the cost so far when the entry before leaves the gap's rows from t on to this one
    # Rows left out in front of the first entry cost a little: they are probably its own
    best: dict[int, int] = {t: 3 * t for t in range(max(0, len(gaps[0]) - MAX_SIDE), len(gaps[0]) + 1)}
    steps: list[dict[int, int]] = []
    for k in range(len(mains)):
        after, came, reach = {}, {}, min(MAX_SIDE, len(gaps[k + 1]))
        for t, so_far in best.items():
            above = gaps[k][t:]
            if len(above) > MAX_SIDE:
                continue
            for end in range(reach + 1):
                total = so_far + cost(k, above, gaps[k + 1][:end])
                if end not in after or total < after[end]:
                    after[end], came[end] = total, t
        best = after
        steps.append(came)
        if not best:  # a gap too long for its entries: start again behind it
            size = len(gaps[k + 1])
            best, steps[-1] = {size: 0}, {size: len(gaps[k])}
    # At the sheet's end, rows left over are the bank's notes: they cost nothing
    end = min(best, key=lambda t: (best[t], -t if not centred else t))
    ends = [end]
    for came in reversed(steps):
        ends.append(came.get(ends[-1], 0))
    return ends[::-1], best[end]


def _one_row(rows: list[Row], main: _Main, mine: list[int]) -> Row:
    """The entry's cells, each column's pieces together."""
    parts = [rows[i] for i in mine]
    out = [""] * max(len(rows[i]) for i in (*mine, *main.amounts))
    for i in range(len(out)):
        fld = main.columns.get(i)
        cells = [r[i] for r in parts if i < len(r) and r[i]]
        if fld in MONEY:
            cells = [rows[n][i] for n in (main.at, *main.amounts) if i < len(rows[n]) and re.search(r"\d", rows[n][i])][:1]
        if fld == "description":
            out[i] = BREAK.join(cells)
        elif fld == "date":
            out[i] = _date_text(cells)
        elif fld == "value_date":
            out[i] = _date_text(cells) or " ".join(cells)
        else:
            out[i] = "".join(cells)
    return out
