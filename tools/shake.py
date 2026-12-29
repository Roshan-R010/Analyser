"""The shaker: bend our real statements the way odd layouts bend them, and see if the bot still reads them.

Why
    "Unsupported" comes from strange placement and breakage, not from the bank: an amount printed a little
    lower than its row (BOB), an entry cut by a page break (Federal), a date split in two. We cannot wait
    for customers to send each one. So we take statements that read perfectly, damage their layout in
    the ways real statements are damaged, and watch what the bot does.

How
    A statement's pages become page layouts: every word with its position, plus the ruled lines. The
    shaker reads each page's layout once from the PDF, then for each "shake" makes a bent copy and hands
    it to the bot's own reading path (step 1, the second reading, our other banks' settings), exactly as
    a customer's file would go. Nothing is written to the PDF. Claude is never asked, nothing is sent
    anywhere, and nothing costs money.

Verdicts, best first
    READ      the report is right: same entries and totals as the real statement
    CHECK     a report is sent with "check page X" (some entries off their balances): partly works
    UNSUPP    refused as "format isn't supported": the customer waits for us
    FLAGGED   called SUSPICIOUS: the bot would tell a lender a genuine statement doesn't add up. Harmful.
    WRONG     every balance adds up, but entries or totals differ from the real statement. Harmful:
              nobody would notice.
    CRASH     the reader raised an error (the bot's own guard would refuse the file)
    no-op     the shake found nothing to bend in this statement (e.g. no negative balances)

Usage (from Analyser/)
    .venv\\Scripts\\python.exe tools\\shake.py                          the 3 starting statements, every shake
    .venv\\Scripts\\python.exe tools\\shake.py hdfc1.pdf                one statement
    .venv\\Scripts\\python.exe tools\\shake.py --shakes page_cut,no_rules
    .venv\\Scripts\\python.exe tools\\shake.py --mix 30 --seed 4        also 30 random mixes of 2-3 shakes
    .venv\\Scripts\\python.exe tools\\shake.py --list                   what each shake does
    .venv\\Scripts\\python.exe tools\\shake.py --all                    every statement in the library (slow)

    Results go to out/shake/latest.json (not in git). A run is compared with the one before it: what
    got fixed, what broke, and whether the normal (unbent) read got slower.

What it cannot test
    The shakes bend word positions after the PDF is turned into words. Problems inside that step (letters
    merged into one word by the PDF itself, scans, fonts without text) are out of reach here.
"""
from __future__ import annotations

import argparse
import copy
import json
import logging
import random
import re
import statistics
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import itertools

import pdfplumber.page

from analyser import engine, new_layout, repair, service
from analyser.detect import detect_bank
from analyser.profiles import load_profiles
from analyser.readers.generic import (
    ReaderOptions,
    _groups_by_anchor,
    _groups_by_rules,
    _is_anchor,
)
from analyser.readers.layout import (
    PageGeometry,
    Table,
    Word,
    find_table,
    group_lines,
    is_heading_line,
    page_geometry_sets,
)
from analyser.readers.parse import parse_amount, parse_date
from analyser.unlock import open_statement

OUT = ROOT / "out" / "shake"
EXPECTED = ROOT / "tests" / "expected"
STARTERS = ["hdfc1.pdf", "axis_sample", "sbi_7951_2026-07-01_2026-09-30.pdf"]  # axis_sample: see resolve()

MONEY = ("debit", "credit", "amount")  # an entry's own amount, in whichever column the bank uses
BALANCE = "balance"
SIDE = "drcr"  # a separate Dr/Cr column (Axis)
DATES = ("date", "value_date")
_MONEY_TEXT = re.compile(r"^\(?-?(?:₹|rs\.?|inr)?\s*[\d,]*\d\.\d{1,2}\)?\s*(?:\(?(?:cr|dr)\)?\.?)?$", re.IGNORECASE)
_SUFFIX = re.compile(r"\s*\(?(cr|dr)\)?\.?$", re.IGNORECASE)
_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

READ, CHECK, UNSUPP, FLAGGED, WRONG, CRASH, NOOP = "READ", "CHECK", "UNSUPP", "FLAGGED", "WRONG", "CRASH", "no-op"
RANK = {READ: 0, NOOP: 0, CHECK: 1, UNSUPP: 2, CRASH: 3, FLAGGED: 4, WRONG: 5}
HARMFUL = (FLAGGED, WRONG)


# ====================================================================== a page, seen the way the reader sees it

@dataclass
class Row:
    """One entry on a page: its lines, top to bottom, and the one holding the date (not always the first:
    Axis centres the date between the description's lines)."""
    lines: list  # list[Line] from the bent copy's own words
    anchor: object = None  # the dated Line

    @property
    def top(self) -> float:
        return self.lines[0].top

    @property
    def bottom(self) -> float:
        return max(ln.bottom for ln in self.lines)

    def words(self) -> list[Word]:
        return [w for ln in self.lines for w in ln.words]


@dataclass
class PageView:
    """A bent copy of one page plus what the reader would make of the original: its table, its entries,
    and the usual spacing of its text."""
    no: int  # 1-based
    geo: PageGeometry
    table: Table | None
    start_y: float  # where entries start (below the heading, or the page top on a page without one)
    has_heading: bool
    rows: list[Row] = field(default_factory=list)
    pitch: float = 10.0  # usual distance between the tops of two text lines in the table
    height: float = 7.0  # usual height of a word

    def field(self, w: Word) -> str | None:
        """The column a word sits in, by the reader's own rule (its centre)."""
        if self.table is None:
            return None
        col = self.table.column_of(w)
        return col.field if col else None

    def column(self, fld: str):
        return self.table.by_field().get(fld) if self.table else None

    def heading_words(self, names: tuple[str, ...] = ()) -> list[Word]:
        """The column heading's own words: the heading line and the wrapped lines just above or below it
        that hold no figures. Not the account details printed above the table."""
        if not self.has_heading:
            return []
        above = [ln for ln in self.geo.lines if self.start_y - 4 * self.pitch <= ln.top < self.start_y
                 and ln.bottom <= self.start_y + 0.5]
        main = [ln for ln in above if is_heading_line(ln.text, names)]
        if not main:
            return []
        top, bottom = min(ln.top for ln in main), max(ln.bottom for ln in main)
        keep = [ln for ln in above if ln in main or (not re.search(r"\d", ln.text)
                                                       and (abs(ln.top - bottom) < 14 or abs(top - ln.bottom) < 14))]
        return [w for ln in keep for w in ln.words]


def _views(geos: list[PageGeometry], opt: ReaderOptions) -> list[PageView]:
    """Pages as the reader sees them, worked out on the copies so every word found is the one to bend."""
    views, table = [], None
    for i, geo in enumerate(geos, start=1):
        found = find_table(geo, opt.extra_columns, opt.heading_names)
        if found:
            table, start, heading = found, found.header_bottom, True
        else:
            start, heading = 0.0, False
        v = PageView(i, geo, table, start, heading)
        if table is not None:
            lines = [ln for ln in geo.lines if ln.top > start]
            anchors = [ln for ln in lines if _is_anchor(ln.words, table)]
            if anchors:
                groups = _groups_by_rules(lines, anchors, geo.h_rules) or _groups_by_anchor(lines, anchors)
                ids = {id(a) for a in anchors}
                v.rows = [Row(g, next((ln for ln in g if id(ln) in ids), g[0])) for g in groups if g]
            tops = sorted({round(ln.top, 1) for r in v.rows for ln in r.lines})
            gaps = [b - a for a, b in itertools.pairwise(tops) if 2 < b - a < 40]
            v.pitch = statistics.median(gaps) if gaps else 10.0
            hs = [w.bottom - w.top for r in v.rows for w in r.words()]
            v.height = statistics.median(hs) if hs else 7.0
        views.append(v)
    return views


# ====================================================================== small tools the shakes are made of

def _shift_below(v: PageView, y: float, dy: float) -> None:
    """Push everything below y down by dy (words and ruled lines), to make room for something new."""
    for w in v.geo.words:
        if w.top > y:
            w.top += dy
            w.bottom += dy
    v.geo.h_rules = sorted(r + dy if r > y else r for r in v.geo.h_rules)
    v.geo.v_rules = [(x, t + dy if t > y else t, b + dy if b > y else b) for x, t, b in v.geo.v_rules]


def _new_word(text: str, x0: float, top: float, height: float, char_w: float = 4.2) -> Word:
    return Word(text, x0, x0 + max(char_w, len(text) * char_w), top, top + height)


def _char_width(words: list[Word]) -> float:
    ws = [(w.x1 - w.x0) / len(w.text) for w in words if len(w.text) >= 3]
    return statistics.median(ws) if ws else 4.2


def _put_text(v: PageView, text: str, x0: float, top: float) -> list[Word]:
    """Add a line of text as separate words (split on spaces), starting at x0."""
    cw = _char_width(v.geo.words)
    out, x = [], x0
    for part in text.split():
        w = _new_word(part, x, top, v.height, cw)
        v.geo.words.append(w)
        out.append(w)
        x = w.x1 + cw  # one space
    return out


def _retext(v: PageView, w: Word, text: str, keep: str = "right") -> None:
    """Give a word new text, keeping its right edge (amounts are right-aligned) or its left edge."""
    cw = (w.x1 - w.x0) / max(1, len(w.text))
    width = cw * len(text)
    if keep == "right":
        w.x0 = w.x1 - width
    else:
        w.x1 = w.x0 + width
    w.text = text


def _split_word(v: PageView, w: Word, parts: list[str]) -> list[Word]:
    """Replace one word by several (a date printed as "01 Jul 2026"), spread over the same width."""
    cw = (w.x1 - w.x0) / max(1, len(w.text))
    out, x = [], w.x0
    v.geo.words.remove(w)
    for part in parts:
        nw = Word(part, x, x + cw * len(part), w.top, w.bottom)
        v.geo.words.append(nw)
        out.append(nw)
        x = nw.x1 + cw
    return out


def _rows_picked(v: PageView, share: float, rng: random.Random) -> list[Row]:
    """A share of a page's entries, the same ones for the same seed."""
    if share >= 1:
        return list(v.rows)
    return [r for r in v.rows if rng.random() < share]


def _money_words(v: PageView, row: Row, fields=MONEY + (SIDE,)) -> list[Word]:
    return [w for w in row.words() if v.field(w) in fields and (v.field(w) == SIDE or _MONEY_TEXT.match(w.text))]


def _balance_words(v: PageView, row: Row) -> list[Word]:
    return [w for w in row.words() if v.field(w) == BALANCE and _MONEY_TEXT.match(w.text)]


def _date_words(v: PageView, row: Row) -> list[Word]:
    return [w for w in row.anchor.words if v.field(w) in DATES]


def _rebuild(v: PageView) -> None:
    """Lines are worked out again from the bent words, the way the reader would see them."""
    v.geo.lines = group_lines(v.geo.words)


# ====================================================================== the shakes
# Each takes every page of one statement, how hard to shake, and a random source (seeded, so a run can
# be repeated), bends the copies in place and returns how many things it changed (0: nothing to bend).

ShakeFn = Callable[[list[PageView], object, random.Random], int]


@dataclass
class Shake:
    name: str
    group: str  # placement / breakage / lines / text
    what: str
    strengths: list
    fn: ShakeFn


SHAKES: dict[str, Shake] = {}


def shake(name: str, group: str, what: str, strengths: list):
    def register(fn: ShakeFn) -> ShakeFn:
        SHAKES[name] = Shake(name, group, what, strengths, fn)
        return fn
    return register


# ---------------------------------------------------------------------------- placement

def _move_vertically(views, share, rng, frac, pick) -> int:
    n = 0
    for v in views:
        for row in _rows_picked(v, share, rng):
            for w in pick(v, row):
                dy = frac * v.pitch
                w.top += dy
                w.bottom += dy
                n += 1
    return n


@shake("amounts_lower", "placement", "Each entry's amount (and Dr/Cr) printed lower than its row, by a share "
       "of the line spacing (BOB printed withdrawals across a ruled line).", [0.3, 0.6, 0.9])
def _amounts_lower(views, s, rng):
    return _move_vertically(views, 1, rng, s, _money_words)


@shake("amounts_higher", "placement", "Each entry's amount printed higher than its row.", [0.3, 0.6, 0.9])
def _amounts_higher(views, s, rng):
    return _move_vertically(views, 1, rng, -s, _money_words)


@shake("balance_lower", "placement", "The balance printed lower than its row.", [0.3, 0.6, 0.9])
def _balance_lower(views, s, rng):
    return _move_vertically(views, 1, rng, s, _balance_words)


@shake("balance_higher", "placement", "The balance printed higher than its row.", [0.3, 0.6, 0.9])
def _balance_higher(views, s, rng):
    return _move_vertically(views, 1, rng, -s, _balance_words)


@shake("some_amounts_lower", "placement", "Only some entries' amounts printed lower (a font change in the "
       "middle of a page): share of entries, at 0.6 of the line spacing.", [0.2, 0.5])
def _some_amounts_lower(views, s, rng):
    return _move_vertically(views, s, rng, 0.6, _money_words)


@shake("jitter", "placement", "Every word moved up or down a little at random (columns set in different "
       "fonts sit on slightly different baselines): most it moves, as a share of the line spacing.",
       [0.1, 0.2, 0.3])
def _jitter(views, s, rng):
    n = 0
    for v in views:
        if not v.rows:
            continue
        for w in v.geo.words:
            if w.top > v.start_y:
                dy = rng.uniform(-s, s) * v.pitch
                w.top += dy
                w.bottom += dy
                n += 1
    return n


@shake("amounts_on_last_line", "placement", "In entries over several lines, the amounts and balance printed "
       "on the last line instead of the first: share of entries.", [0.5, 1.0])
def _amounts_on_last_line(views, s, rng):
    n = 0
    for v in views:
        for row in _rows_picked(v, s, rng):
            if len(row.lines) < 2:
                continue
            last = row.lines[-1].top
            for w in _money_words(v, row) + _balance_words(v, row):
                if w.top < last - 0.5:
                    w.bottom += last - w.top
                    w.top = last
                    n += 1
    return n


@shake("amounts_in_middle", "placement", "In entries over several lines, the amounts and balance centred "
       "between the lines (vertically centred cells): share of entries.", [0.5, 1.0])
def _amounts_in_middle(views, s, rng):
    n = 0
    for v in views:
        for row in _rows_picked(v, s, rng):
            if len(row.lines) < 2:
                continue
            mid = (row.top + row.bottom) / 2 - v.height / 2
            for w in _money_words(v, row) + _balance_words(v, row):
                w.bottom += mid - w.top
                w.top = mid
                n += 1
    return n


@shake("date_on_second_line", "placement", "The date printed on an entry's second line, not its first "
       "(one-line entries get a second line): share of entries.", [0.3, 1.0])
def _date_on_second_line(views, s, rng):
    n = 0
    for v in views:
        desc = v.column("description")
        for row in reversed(_rows_picked(v, s, rng)):  # bottom first, so pushing lines down keeps the rest
            dates = _date_words(v, row)
            if not dates:
                continue
            k = row.lines.index(row.anchor)
            if k + 1 >= len(row.lines):
                if desc is None:
                    continue
                y = row.bottom
                _shift_below(v, y, v.pitch)
                target = y + 0.15 * v.pitch
                _put_text(v, "TXN NOTE", desc.x0 + 2, target)
            else:
                target = row.lines[k + 1].top
            for w in dates:
                w.bottom += target - w.top
                w.top = target
                n += 1
    return n


@shake("long_descriptions", "placement", "Descriptions wrapped onto more lines (long UPI references): "
       "(share of entries, extra lines each).", [(0.3, 1), (1.0, 2), (0.5, 4)])
def _long_descriptions(views, s, rng):
    share, extra = s
    n = 0
    for v in views:
        desc = v.column("description")
        if desc is None:
            continue
        for row in reversed(_rows_picked(v, share, rng)):
            y = row.bottom
            _shift_below(v, y, extra * v.pitch)
            for k in range(extra):
                _put_text(v, f"UPI/REF{k}/PAYMENT NOTE", desc.x0 + 2, y + (k + 0.15) * v.pitch)
                n += 1
    return n


# ---------------------------------------------------------------------------- breakage

def _cut_parts(v: PageView, row: Row, mode: str) -> list[Word] | None:
    """The words of an entry that go to the next page, for each way a page break can cut it."""
    if mode == "lines":  # every line below the dated one
        k = row.lines.index(row.anchor)
        return [w for ln in row.lines[k + 1:] for w in ln.words] or None
    if mode == "amounts":
        return _money_words(v, row) + _balance_words(v, row) or None
    if mode == "balance":
        return _balance_words(v, row) or None
    if mode == "all_but_date":
        dates = set(map(id, _date_words(v, row)))
        return [w for w in row.words() if id(w) not in dates] or None
    if mode == "description":  # the description's last line or its second half
        desc = [w for w in row.words() if v.field(w) == "description"]
        return desc[len(desc) // 2:] or None
    return None


def _wrap_points(text: str) -> list[int]:
    """Where a narrow cell can wrap a word onto its next line (and so a page break can fall): after a
    separator (01-NOV- | 2026, 1,23, | 456.00), or before a Cr/Dr (9,99,999.99 | CR). Never mid-letter
    or after the decimal point: a PDF does not split a word anywhere else."""
    points = [i + 1 for i, ch in enumerate(text[:-1]) if ch in ",-/ " and i + 1 < len(text)]
    m = re.search(r"\(?(cr|dr)\)?\.?$", text, re.IGNORECASE)
    if m and m.start() > 0:
        points.append(m.start())
    return sorted({p for p in points if 0 < p < len(text)})


@shake("page_cut", "breakage", "The last entry of every page cut by the page break, the rest on top of the "
       "next page: what goes over (lines, amounts, balance, all but the date, half the description, the "
       "date split mid-word, an amount split mid-word).",
       ["lines", "amounts", "balance", "all_but_date", "description", "date_split", "amount_split"])
def _page_cut(views, mode, rng):
    n = 0
    for here, there in itertools.pairwise(views):
        if not here.rows or not there.rows:
            continue
        row = here.rows[-1]
        moving: list[Word] = []
        if mode in ("date_split", "amount_split"):
            pool = _date_words(here, row) if mode == "date_split" else _money_words(here, row) + _balance_words(here, row)
            pool = [w for w in pool if len(w.text) >= 4]
            if not pool:
                continue
            w = pool[0] if mode == "date_split" else pool[-1]
            cuts = _wrap_points(w.text)
            if not cuts:
                continue
            cut = rng.choice(cuts)
            a, b = w.text[:cut], w.text[cut:]
            cw = (w.x1 - w.x0) / len(w.text)
            rest = Word(b, w.x0 + cw * cut, w.x1, w.top, w.bottom)
            w.text, w.x1 = a, w.x0 + cw * cut
            here.geo.words.append(rest)
            moving = [rest]
        else:
            moving = _cut_parts(here, row, mode) or []
        if not moving:
            continue
        # Room at the top of the next page's table (below its heading, or on a page without one below
        # the page's own header block: just above its first entry), then the moved words placed there
        y0 = min(w.top for w in moving)
        start = there.start_y if there.has_heading else there.rows[0].top - 0.5 * there.pitch
        top = start + 0.3 * there.pitch
        span = max(w.bottom for w in moving) - y0
        _shift_below(there, start, span + there.pitch)
        ids = set(map(id, moving))
        here.geo.words = [w for w in here.geo.words if id(w) not in ids]
        for w in moving:
            w.top, w.bottom = top + (w.top - y0), top + (w.bottom - y0)
            there.geo.words.append(w)
        n += len(moving)
    return n


@shake("heading_repeated", "breakage", "The column heading printed again in the middle of a page (once, "
       "or after every 8 entries).", ["once", "every_8"])
def _heading_repeated(views, mode, rng):
    n = 0
    heading = next((v.heading_words() for v in views if v.has_heading), [])
    if not heading:
        return 0
    h_top = min(w.top for w in heading)
    h_span = max(w.bottom for w in heading) - h_top
    for v in views:
        if len(v.rows) < 3:
            continue
        spots = [len(v.rows) // 2] if mode == "once" else list(range(8, len(v.rows), 8))
        for k in reversed(spots):
            y = v.rows[k - 1].bottom
            _shift_below(v, y, h_span + v.pitch)
            for w in heading:
                v.geo.words.append(Word(w.text, w.x0, w.x1, y + 0.5 * v.pitch + (w.top - h_top),
                                        y + 0.5 * v.pitch + (w.bottom - h_top)))
            n += 1
    return n


@shake("heading_first_page_only", "breakage", "The column heading printed on page 1 only; later pages "
       "start straight with entries.", ["drop"])
def _heading_first_page_only(views, mode, rng):
    n = 0
    for v in views[1:]:
        hw = set(map(id, v.heading_words()))
        if hw:
            v.geo.words = [w for w in v.geo.words if id(w) not in hw]
            n += len(hw)
    return n


_JUNK = {
    "page_count": "Page 3 of 21",
    "note": "This is a computer generated statement and does not require a signature",
    "continued": "Statement continued on next page",
    "stars": "**** **** ****",
}


@shake("junk_line", "breakage", "A line that is not an entry inside the table, in the middle of each page: "
       "a page count, a printed note, 'continued', a row of stars, a 'Carried forward' line repeating the "
       "balance, or a page subtotal with amounts in the money columns.",
       ["page_count", "note", "continued", "stars", "carried_forward", "subtotal"])
def _junk_line(views, mode, rng):
    n = 0
    for v in views:
        if len(v.rows) < 3 or v.table is None:
            continue
        k = len(v.rows) // 2
        above = v.rows[k - 1]
        y = above.bottom
        _shift_below(v, y, v.pitch * 1.2)
        top = y + 0.2 * v.pitch
        desc = v.column("description")
        left = desc.x0 + 2 if desc else v.table.columns[0].x0 + 2
        if mode in _JUNK:
            _put_text(v, _JUNK[mode], left if mode != "page_count" else v.geo.width / 2 - 30, top)
        elif mode == "carried_forward":
            bal = _balance_words(v, above)
            if not bal:
                continue
            _put_text(v, "Carried forward", left, top)
            b = bal[0]
            v.geo.words.append(Word(b.text, b.x0, b.x1, top, top + (b.bottom - b.top)))
        elif mode == "subtotal":
            _put_text(v, "Page Total", left, top)
            for fld in ("debit", "credit"):
                col = v.column(fld)
                if col is None:
                    continue
                total = sum((parse_amount(w.text) or Decimal(0)) for r in v.rows[:k] for w in r.words()
                            if v.field(w) == fld and parse_amount(w.text) is not None)
                text = f"{total:,.2f}"
                v.geo.words.append(_new_word(text, col.x1 - 2 - len(text) * 4.2, top, v.height))
        n += 1
    return n


@shake("forward_lines", "breakage", "The running balance repeated at the page break: 'Carried forward' "
       "under the last entry of each page and 'Brought forward' above the first of the next (older Indian "
       "statements and passbooks), or only one of the two.", ["both", "bottom_only", "top_only"])
def _forward_lines(views, mode, rng):
    n = 0
    for here, there in itertools.pairwise(views):
        if not here.rows or not there.rows or here.table is None:
            continue
        bal = _balance_words(here, here.rows[-1])
        if not bal:
            continue
        b = bal[0]
        desc = here.column("description")
        left = desc.x0 + 2 if desc else here.table.columns[0].x0 + 2
        if mode in ("both", "bottom_only"):
            top = here.rows[-1].bottom + 0.3 * here.pitch
            _shift_below(here, here.rows[-1].bottom, here.pitch * 1.2)
            _put_text(here, "Carried forward", left, top)
            here.geo.words.append(Word(b.text, b.x0, b.x1, top, top + (b.bottom - b.top)))
            n += 1
        if mode in ("both", "top_only"):
            top = there.start_y + 0.3 * there.pitch
            _shift_below(there, there.start_y, there.pitch * 1.2)
            _put_text(there, "Brought forward", left, top)
            there.geo.words.append(Word(b.text, b.x0, b.x1, top, top + (b.bottom - b.top)))
            n += 1
    return n


# ---------------------------------------------------------------------------- ruled lines and columns

@shake("no_rules", "lines", "Ruled lines left out (the statement drawn without its grid): only the "
       "horizontal ones, or all.", ["horizontal", "all"])
def _no_rules(views, mode, rng):
    n = 0
    for v in views:
        n += len(v.geo.h_rules)
        v.geo.h_rules = []
        if mode == "all":
            n += len(v.geo.v_rules)
            v.geo.v_rules = []
    return n


@shake("rule_every_line", "lines", "A ruled line under every text line in the table, so entries over several "
       "lines are cut into bands (a grid drawn per text line).", ["under_each"])
def _rule_every_line(views, mode, rng):
    n = 0
    for v in views:
        if not v.rows:
            continue
        lines = [ln for r in v.rows for ln in r.lines]
        for a, b in itertools.pairwise(lines):
            if b.top > a.bottom:
                v.geo.h_rules.append(round((a.bottom + b.top) / 2, 1))
                n += 1
        v.geo.h_rules = sorted(set(v.geo.h_rules))
    return n


@shake("rules_shifted", "lines", "Every ruled line drawn a little off (up or down), so text sits across "
       "it: shift as a share of the line spacing.", [-0.4, -0.2, 0.2, 0.4])
def _rules_shifted(views, s, rng):
    n = 0
    for v in views:
        if v.rows and v.geo.h_rules:
            v.geo.h_rules = sorted(r + s * v.pitch for r in v.geo.h_rules)
            n += len(v.geo.h_rules)
    return n


@shake("amounts_shifted_x", "lines", "Amounts and balances printed off-centre in their column, sideways by "
       "a share of the column's width (minus: to the left, towards the description).",
       [-0.3, -0.55, 0.3, 0.55])
def _amounts_shifted_x(views, s, rng):
    n = 0
    for v in views:
        for row in v.rows:
            for w in _money_words(v, row, MONEY) + _balance_words(v, row):
                col = v.column(v.field(w))
                if col is None:
                    continue
                dx = s * (col.x1 - col.x0)
                w.x0 += dx
                w.x1 += dx
                n += 1
    return n


@shake("page_offset", "lines", "Each page's content set a little sideways, alternating left and right "
       "(points).", [6, 15])
def _page_offset(views, s, rng):
    n = 0
    for v in views:
        dx = s if v.no % 2 else -s
        for w in v.geo.words:
            w.x0 += dx
            w.x1 += dx
        v.geo.v_rules = [(x + dx, t, b) for x, t, b in v.geo.v_rules]
        n += 1
    return n


@shake("narrow_table", "lines", "The whole page squeezed sideways (a narrower table): scale.", [0.9, 0.8])
def _narrow_table(views, s, rng):
    for v in views:
        for w in v.geo.words:
            w.x0 *= s
            w.x1 *= s
        v.geo.v_rules = [(x * s, t, b) for x, t, b in v.geo.v_rules]
        v.geo.width *= s
    return len(views)


@shake("tight_lines", "lines", "Lines set closer together (a dense statement): spacing scale.", [0.85, 0.72])
def _tight_lines(views, s, rng):
    n = 0
    for v in views:
        if not v.rows:
            continue
        y0 = v.start_y
        for w in v.geo.words:
            if w.top > y0:
                h = w.bottom - w.top
                w.top = y0 + (w.top - y0) * s
                w.bottom = w.top + h
                n += 1
        v.geo.h_rules = sorted(y0 + (r - y0) * s if r > y0 else r for r in v.geo.h_rules)
        v.geo.v_rules = [(x, y0 + (t - y0) * s if t > y0 else t, y0 + (b - y0) * s if b > y0 else b)
                         for x, t, b in v.geo.v_rules]
    return n


# ---------------------------------------------------------------------------- how text is written

@shake("amount_glued", "text", "An entry's amount stuck to the word before it with no space (the PDF ran "
       "them together): share of entries.", [0.2, 1.0])
def _amount_glued(views, s, rng):
    n = 0
    for v in views:
        for row in _rows_picked(v, s, rng):
            for w in _money_words(v, row, MONEY):
                line = next(ln for ln in row.lines if w in ln.words)
                left = [o for o in line.words if o.x1 <= w.x0 + 0.5 and o is not w]
                if not left:
                    continue
                o = max(left, key=lambda o: o.x1)
                o.text, o.x1 = o.text + w.text, w.x1
                v.geo.words.remove(w)
                n += 1
    return n


def _set_suffix(v: PageView, w: Word, mode: str) -> bool:
    raw = w.text
    value = parse_amount(raw)
    if value is None:
        return False
    plain = _SUFFIX.sub("", raw).replace("-", "").strip("()")
    side = "Dr" if value < 0 else "Cr"
    if mode == "glued":
        _retext(v, w, plain + side)
    elif mode == "paren":
        _retext(v, w, f"{plain}({side})")
    elif mode == "word":
        _retext(v, w, plain)
        cw = (w.x1 - w.x0) / max(1, len(plain))
        v.geo.words.append(Word(side, w.x1 + cw, w.x1 + cw * 3, w.top, w.bottom))
    elif mode == "prefix":
        _retext(v, w, plain, keep="right")
        cw = (w.x1 - w.x0) / max(1, len(plain))
        v.geo.words.append(Word(side, w.x0 - cw * 3, w.x0 - cw, w.top, w.bottom))
    elif mode == "none":
        if value < 0:
            _retext(v, w, "-" + plain)
        else:
            _retext(v, w, plain)
    return True


@shake("balance_side", "text", "How the balance shows credit or debit: Cr/Dr stuck on, in brackets, as a "
       "word after it, a word before it, or not at all.", ["glued", "paren", "word", "prefix", "none"])
def _balance_side(views, mode, rng):
    n = 0
    for v in views:
        for row in v.rows:
            for w in _balance_words(v, row):
                n += _set_suffix(v, w, mode)
    return n


@shake("amount_side_word", "text", "A 'Dr' or 'Cr' word printed after each withdrawal or deposit amount.",
       ["after"])
def _amount_side_word(views, mode, rng):
    n = 0
    for v in views:
        for row in v.rows:
            for w in _money_words(v, row, ("debit", "credit")):
                side = "Dr" if v.field(w) == "debit" else "Cr"
                cw = (w.x1 - w.x0) / max(1, len(w.text))
                v.geo.words.append(Word(side, w.x1 + cw, w.x1 + cw * 3, w.top, w.bottom))
                n += 1
    return n


def _group(digits: str, style: str) -> str:
    if style == "none" or len(digits) <= 3:
        return digits
    if style == "western":
        return f"{int(digits):,}"
    head, tail = digits[:-3], digits[-3:]  # Indian: 1,23,45,678
    parts = []
    while len(head) > 2:
        parts.insert(0, head[-2:])
        head = head[:-2]
    if head:
        parts.insert(0, head)
    return ",".join(parts + [tail])


@shake("commas", "text", "Thousands written another way: Western (1,234,567.00), Indian (12,34,567.00) or "
       "no commas at all.", ["western", "indian", "none"])
def _commas(views, style, rng):
    n = 0
    for v in views:
        for row in v.rows:
            for w in _money_words(v, row, MONEY) + _balance_words(v, row):
                m = re.match(r"^(\(?-?(?:₹|rs\.?|inr)?)([\d,]+)(\.\d+)(.*)$", w.text, re.IGNORECASE)
                if not m:
                    continue
                new = m.group(1) + _group(m.group(2).replace(",", ""), style) + m.group(3) + m.group(4)
                if new != w.text:
                    _retext(v, w, new)
                    n += 1
    return n


@shake("negatives", "text", "A balance below zero written another way: in brackets, a trailing minus, or "
       "with Dr (only statements that go below zero).", ["paren", "trailing", "dr"])
def _negatives(views, mode, rng):
    n = 0
    for v in views:
        for row in v.rows:
            for w in _balance_words(v, row):
                value = parse_amount(w.text)
                if value is None or value >= 0:
                    continue
                plain = f"{-value:,.2f}"
                _retext(v, w, {"paren": f"({plain})", "trailing": f"{plain}-", "dr": f"{plain}Dr"}[mode])
                n += 1
    return n


@shake("currency_sign", "text", "A currency sign on every amount: ₹ stuck on, 'Rs.' stuck on, or an 'INR' "
       "word before it.", ["rupee", "rs", "inr_word"])
def _currency_sign(views, mode, rng):
    n = 0
    for v in views:
        for row in v.rows:
            for w in _money_words(v, row, MONEY) + _balance_words(v, row):
                if mode == "rupee":
                    _retext(v, w, "₹" + w.text)
                elif mode == "rs":
                    _retext(v, w, "Rs." + w.text)
                else:
                    cw = (w.x1 - w.x0) / max(1, len(w.text))
                    v.geo.words.append(Word("INR", w.x0 - cw * 4, w.x0 - cw, w.top, w.bottom))
                n += 1
    return n


@shake("no_paise", "text", "Amounts with .00 printed without the paise (1,234 for 1,234.00): the amounts "
       "only, or balances too.", ["amounts", "all"])
def _no_paise(views, mode, rng):
    n = 0
    for v in views:
        for row in v.rows:
            words = _money_words(v, row, MONEY) + (_balance_words(v, row) if mode == "all" else [])
            for w in words:
                m = re.match(r"^(.*\d)\.00(\D*)$", w.text)
                if m:
                    _retext(v, w, m.group(1) + m.group(2))
                    n += 1
    return n


@shake("empty_amount_filled", "text", "The empty withdrawal or deposit cell written as '0.00' or '-' "
       "instead of left blank.", ["0.00", "-"])
def _empty_amount_filled(views, mark, rng):
    n = 0
    for v in views:
        cols = [c for c in (v.column("debit"), v.column("credit")) if c is not None]
        if len(cols) < 2:
            continue
        for row in v.rows:
            for col in cols:
                if any(v.field(w) == col.field for w in row.words()):
                    continue
                x1 = col.x1 - 3
                first_top = row.anchor.top
                v.geo.words.append(Word(mark, x1 - 4.2 * len(mark), x1, first_top, first_top + v.height))
                n += 1
    return n


def _format_date(d: date, style: str) -> list[str]:
    mon = _MONTHS[d.month - 1]
    return {
        "dd/mm/yyyy": [f"{d:%d/%m/%Y}"],
        "dd-mm-yy": [f"{d:%d-%m-%y}"],
        "dd.mm.yyyy": [f"{d:%d.%m.%Y}"],
        "d/m/yyyy": [f"{d.day}/{d.month}/{d.year}"],
        "dd-Mon-yyyy": [f"{d.day:02d}-{mon}-{d.year}"],
        "dd Mon yyyy": [f"{d.day:02d}", mon, f"{d.year}"],
        "dd-MON-yy": [f"{d.day:02d}-{mon.upper()}-{d:%y}"],
        "yyyy-mm-dd": [f"{d:%Y-%m-%d}"],
        "Mon dd, yyyy": [mon, f"{d.day:02d},", f"{d.year}"],
    }[style]


@shake("date_style", "text", "Dates written another way (one word, or several words such as '01 Jul 2026').",
       ["dd/mm/yyyy", "dd-mm-yy", "dd.mm.yyyy", "d/m/yyyy", "dd-Mon-yyyy", "dd Mon yyyy", "dd-MON-yy",
        "yyyy-mm-dd", "Mon dd, yyyy"])
def _date_style(views, style, rng):
    n = 0
    for v in views:
        for row in v.rows:
            for fld in DATES:
                ws = [w for w in row.anchor.words if v.field(w) == fld]
                if not ws:
                    continue
                d = parse_date(" ".join(w.text for w in ws))
                if d is None:
                    continue
                parts = _format_date(d, style)
                # one word stretched over the same space the old date took
                whole = Word(" ".join(w.text for w in ws), ws[0].x0, ws[-1].x1, ws[0].top, ws[0].bottom)
                for w in ws:
                    v.geo.words.remove(w)
                v.geo.words.append(whole)
                _split_word(v, whole, parts)
                n += 1
    return n


# ====================================================================== reading a bent statement

@dataclass
class Library:
    """One real statement: where it is, its password, and what it should read as."""
    name: str
    path: Path
    password: str | None
    expected: dict
    bank: str = ""
    options: ReaderOptions | None = None
    layouts: dict = field(default_factory=dict)  # key -> [PageGeometry], from one parse of the PDF
    texts: dict = field(default_factory=dict)  # (page number, arguments) -> the page's plain text


def resolve(name: str) -> str:
    """A short name from tests/statements/aliases.txt ("axis_sample = <file>.pdf", private: some file
    names are account numbers, which never go into git), or the file name as given."""
    from conftest import STATEMENTS
    aliases = STATEMENTS / "aliases.txt"
    if aliases.is_file():
        for line in aliases.read_text("utf-8").splitlines():
            short, _, file = line.partition("=")
            if not line.lstrip().startswith("#") and short.strip() == name and file.strip():
                return file.strip()
    return name


def load_library_statement(name: str) -> Library:
    import yaml
    from conftest import find_statement, load_passwords
    name = resolve(name)
    path = find_statement(name)
    if path is None:
        sys.exit(f"{name}: not in tests/statements")
    exp_file = EXPECTED / f"{path.stem}.yaml"
    if not exp_file.is_file():
        sys.exit(f"{name}: no tests/expected/{path.stem}.yaml (make it with tools/make_expected.py)")
    return Library(name, path, load_passwords().get(path.name), yaml.safe_load(exp_file.read_text("utf-8")))


def _keys_for(lib: Library) -> list[tuple[float, bool]]:
    """Every page-layout setting the bot may ask for on this statement: its own, the second reading's and
    our other banks'. All are read in one pass over the PDF."""
    opt = lib.options
    keys = [(opt.y_tolerance, opt.use_text_flow)]
    keys += [(o.y_tolerance, o.use_text_flow) for _, o in engine.second_options(opt)]
    for _, o in new_layout.pool_options():
        keys.append((o.y_tolerance, o.use_text_flow))
        keys += [(p.y_tolerance, p.use_text_flow) for _, p in engine.second_options(o)]
    return list(dict.fromkeys(keys))


def parse_once(lib: Library) -> float:
    """Read every page's layout for every setting, once. Returns the seconds it took."""
    t = time.perf_counter()
    profiles = {p.id: p.raw for p in load_profiles()}
    with open_statement(lib.path, lib.password) as pdf:
        lib.bank = detect_bank(pdf).bank
        lib.options = ReaderOptions.from_profile(profiles.get(lib.bank))
        keys = _keys_for(lib)
        sets = [page_geometry_sets(page, keys) for page in pdf.pages]
    lib.layouts = {k: [s[i] for s in sets] for i, k in enumerate(keys)}
    return time.perf_counter() - t


def bend(lib: Library, sh: Shake | None, strength, seed: int) -> tuple[dict, int]:
    """Bent copies of every page, for every setting. The same seed bends the same entries each time."""
    bent, changed = {}, 0
    for key, geos in lib.layouts.items():
        copies = copy.deepcopy(geos)
        if sh is not None:
            views = _views(copies, lib.options)
            rng = random.Random(f"{seed}:{sh.name}:{strength}")
            n = sh.fn(views, strength, rng)
            for v in views:
                _rebuild(v)
            if key == (lib.options.y_tolerance, lib.options.use_text_flow):
                changed = n
        bent[key] = copies
    return bent, changed


def bend_mix(lib: Library, parts: list[tuple[Shake, object]], seed: int) -> tuple[dict, int]:
    bent, changed = {}, 0
    for key, geos in lib.layouts.items():
        copies = copy.deepcopy(geos)
        n = 0
        for sh, strength in parts:
            views = _views(copies, lib.options)  # each shake sees what the one before left
            n += sh.fn(views, strength, random.Random(f"{seed}:{sh.name}:{strength}"))
            for v in views:
                _rebuild(v)
        if key == (lib.options.y_tolerance, lib.options.use_text_flow):
            changed = n
        bent[key] = copies
    return bent, changed


@dataclass
class Result:
    statement: str
    shake: str
    strength: str
    verdict: str
    path: str = ""  # how it was read: direct, second reading (methods), our other banks' settings
    entries: int = 0
    expected_entries: int = 0
    ms: int = 0
    detail: str = ""


def _how(outcome) -> str:
    loaded = outcome.loaded
    if loaded is None:
        return ""
    if outcome.message.endswith(new_layout.POOL_NOTE):
        return "other banks' settings"
    if loaded.second_reading:
        return f"second reading ({loaded.second_reading})"
    return "direct"


def _same_as_expected(st, exp: dict) -> tuple[bool, str]:
    debit = sum((t.debit for t in st.transactions), Decimal(0))
    credit = sum((t.credit for t in st.transactions), Decimal(0))
    diffs = []
    if len(st.transactions) != exp["transactions"]:
        diffs.append(f"{len(st.transactions)} entries, not {exp['transactions']}")
    if debit != Decimal(exp["total_debit"]):
        diffs.append("withdrawals total differs")
    if credit != Decimal(exp["total_credit"]):
        diffs.append("deposits total differs")
    if st.opening_balance is not None and str(st.opening_balance) != "" and \
            Decimal(st.opening_balance) != Decimal(exp["opening_balance"]):
        diffs.append("opening balance differs")
    return not diffs, "; ".join(diffs)


def read_bent(lib: Library, bent: dict, layout_reader=None) -> tuple[object | None, float, str]:
    """The bot's own reading path (step 1, second reading, our other banks' settings; no Claude) on the
    bent pages. Returns (outcome, seconds, crash text)."""
    def layouts(path, password, page_count, keys):
        return {k: bent[k] for k in keys if k in bent} if all(k in bent for k in keys) else None

    real_text = pdfplumber.page.Page.extract_text

    def text_once(page, *a, **k):
        """A page's plain text (printed totals, page 1's details) is not bent: read it once per statement.
        It is nearly all the time of a read here, and the same for every shake."""
        key = (page.page_number, a, tuple(sorted(k.items())))
        if key not in lib.texts:
            lib.texts[key] = real_text(page, *a, **k)
        return lib.texts[key]

    with ExitStack() as stack:
        stack.enter_context(mock.patch.object(pdfplumber.page.Page, "extract_text", text_once))
        stack.enter_context(mock.patch.object(engine, "page_layouts", layouts))
        stack.enter_context(mock.patch.object(new_layout, "page_layouts", layouts))
        stack.enter_context(mock.patch.object(repair, "page_layouts", layouts))
        t = time.perf_counter()
        try:
            outcome = service.read_file(lib.path, lib.password, layout_reader=layout_reader)
        except Exception as e:  # noqa: BLE001 - a crash is a finding, not the end of the run
            return None, time.perf_counter() - t, f"{type(e).__name__}: {e}"[:160]
        return outcome, time.perf_counter() - t, ""


def judge(lib: Library, outcome, crash: str) -> tuple[str, str, int]:
    if outcome is None:
        return CRASH, crash, 0
    st = outcome.loaded.statement if outcome.loaded else None
    entries = len(st.transactions) if st else 0
    if outcome.status == service.SUSPICIOUS:
        check = outcome.loaded.check
        pages = sorted({getattr(b, "page", None) or getattr(b, "page_no", 0) for b in check.breaks})
        return FLAGGED, f"{len(check.breaks)} breaks; pages {pages[:6]}", entries
    if outcome.status == service.CHECK:
        return CHECK, f"{len(outcome.loaded.check.breaks)} entries off", entries
    if outcome.status != service.OK:
        return UNSUPP, outcome.status, entries
    same, why = _same_as_expected(st, lib.expected)
    return (READ, "", entries) if same else (WRONG, why, entries)


def run_one(lib: Library, sh: Shake | None, strength, seed: int, label: str | None = None) -> Result:
    if label is None:
        bent, changed = bend(lib, sh, strength, seed)
    else:
        bent, changed = bend_mix(lib, sh, seed)  # sh is the mix's parts here
    name = label or (sh.name if sh else "none")
    if sh is not None and changed == 0:
        return Result(lib.name, name, str(strength), NOOP, expected_entries=lib.expected["transactions"])
    outcome, secs, crash = read_bent(lib, bent)
    verdict, detail, entries = judge(lib, outcome, crash)
    return Result(lib.name, name, "" if label else str(strength), verdict, _how(outcome) if outcome else "",
                  entries, lib.expected["transactions"], int(secs * 1000), detail)


# ====================================================================== the run

def _mixes(count: int, seed: int, only: list[str]) -> list[tuple[str, list[tuple[Shake, object]]]]:
    rng = random.Random(f"mix:{seed}")
    names = only or list(SHAKES)
    out = []
    for i in range(count):
        picked = rng.sample(names, k=min(len(names), rng.choice([2, 2, 3])))
        parts = [(SHAKES[n], SHAKES[n].strengths[0] if rng.random() < 0.7 else rng.choice(SHAKES[n].strengths))
                 for n in picked]
        out.append((" + ".join(f"{s.name}({st})" for s, st in parts), parts))
    return out


def print_table(results: list[Result]) -> None:
    by_statement: dict[str, list[Result]] = {}
    for r in results:
        by_statement.setdefault(r.statement, []).append(r)
    for name, rs in by_statement.items():
        print(f"\n== {name}")
        print(f"   {'shake':26} {'strength':16} {'verdict':8} {'ms':>6}  how / why")
        for r in rs:
            why = r.detail if r.verdict != READ else r.path
            mark = "!!" if r.verdict in HARMFUL else "  "
            print(f"{mark} {r.shake[:26]:26} {r.strength[:16]:16} {r.verdict:8} {r.ms:>6}  {why}"[:150])


def print_summary(results: list[Result]) -> None:
    tried = [r for r in results if r.verdict != NOOP and r.shake != "none"]
    print("\n== Summary")
    for v in (READ, CHECK, UNSUPP, FLAGGED, WRONG, CRASH):
        n = sum(r.verdict == v for r in tried)
        if n:
            print(f"   {v:8} {n:>4}  ({100 * n / len(tried):.0f}%)")
    print(f"   shakes tried: {len(tried)} · nothing to bend: {sum(r.verdict == NOOP for r in results)}")
    worst: dict[str, int] = {}
    for r in tried:
        if r.verdict != READ:
            worst[r.shake] = worst.get(r.shake, 0) + 1
    if worst:
        print("   most failures: " + " · ".join(f"{k} {n}" for k, n in sorted(worst.items(), key=lambda kv: -kv[1])[:10]))
    base = [r for r in results if r.shake == "none"]
    for r in base:
        print(f"   normal read, {r.statement}: {r.ms} ms ({r.verdict})")


def compare(results: list[Result], before: Path) -> None:
    """What changed since the last run: fixed, newly broken, and the normal read's speed."""
    if not before.is_file():
        return
    old = {(r["statement"], r["shake"], r["strength"]): r for r in json.loads(before.read_text("utf-8"))}
    fixed, broke, slower = [], [], []
    for r in results:
        o = old.get((r.statement, r.shake, r.strength))
        if o is None:
            continue
        if RANK[r.verdict] < RANK[o["verdict"]]:
            fixed.append(f"{r.shake} {r.strength} ({r.statement[:18]}): {o['verdict']} -> {r.verdict}")
        elif RANK[r.verdict] > RANK[o["verdict"]]:
            broke.append(f"{r.shake} {r.strength} ({r.statement[:18]}): {o['verdict']} -> {r.verdict}")
        if r.shake == "none" and o["ms"] and r.ms > o["ms"] * 1.25 + 50:
            slower.append(f"{r.statement}: {o['ms']} -> {r.ms} ms")
    print("\n== Since the last run")
    print(f"   fixed: {len(fixed)} · newly broken: {len(broke)} · normal read slower: {len(slower)}")
    for line in broke + slower:
        print("   ! " + line)
    for line in fixed[:30]:
        print("   + " + line)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("statements", nargs="*", help="library file names (default: the 3 starting statements)")
    ap.add_argument("--shakes", default="", help="comma-separated shake names (default: all)")
    ap.add_argument("--mix", type=int, default=0, help="also this many random mixes of 2-3 shakes")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--all", action="store_true", help="every statement in the library")
    ap.add_argument("--list", action="store_true", help="list the shakes and stop")
    ap.add_argument("--quiet", action="store_true", help="summary only")
    args = ap.parse_args(argv)

    if args.list:
        for group in ("placement", "breakage", "lines", "text"):
            print(f"\n{group.upper()}")
            for s in SHAKES.values():
                if s.group == group:
                    print(f"  {s.name:24} {s.what}\n  {'':24} strengths: {', '.join(map(str, s.strengths))}")
        return 0

    logging.disable(logging.WARNING)
    only = [s.strip() for s in args.shakes.split(",") if s.strip()]
    unknown = [s for s in only if s not in SHAKES]
    if unknown:
        sys.exit(f"unknown shake(s): {', '.join(unknown)} (see --list)")
    names = args.statements or STARTERS
    if args.all:
        from conftest import library_pdfs
        names = [p.name for p in library_pdfs() if (EXPECTED / f"{p.stem}.yaml").is_file()]

    results: list[Result] = []
    for name in names:
        lib = load_library_statement(name)
        secs = parse_once(lib)
        print(f"{name}: {lib.bank}, {len(next(iter(lib.layouts.values())))} pages, "
              f"{len(lib.layouts)} layout settings read in {secs:.1f}s", flush=True)
        run_one(lib, None, "", args.seed)  # warm-up: the page text is read once here, so times compare
        base = run_one(lib, None, "", args.seed)
        results.append(base)
        if base.verdict != READ:
            print(f"   ! the unbent statement does not read as expected ({base.verdict}: {base.detail}); skipped")
            continue
        for sh in (SHAKES[n] for n in (only or SHAKES)):
            for strength in sh.strengths:
                results.append(run_one(lib, sh, strength, args.seed))
        for label, parts in _mixes(args.mix, args.seed, only):
            results.append(run_one(lib, parts, None, args.seed, label=label))

    if not args.quiet:
        print_table(results)
    print_summary(results)
    OUT.mkdir(parents=True, exist_ok=True)
    latest, previous = OUT / "latest.json", OUT / "previous.json"
    if latest.is_file():
        latest.replace(previous)
    latest.write_text(json.dumps([r.__dict__ for r in results], indent=1), "utf-8")
    compare(results, previous)
    print(f"\nSaved: {latest.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":  # the bot's page reading may start worker processes: they import this file
    raise SystemExit(main())
