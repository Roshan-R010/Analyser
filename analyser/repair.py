"""Step 2c: Claude repairs the few entries our reader put together wrong.

A statement that mostly reads (at least MIN_SHARE of its entries add up, at most MAX_SPOTS places break)
after every free reading. For each place that breaks, the entry and AROUND entries either side are shown
to Claude hidden (layout_ai.hide_word: amounts as 9s, words as x, dates and Dr/Cr kept), every printed
word numbered with the column it sits in. Claude answers with moves: these words belong to that entry, in
that column. We make those moves on our own copy of the page layout, with the real words, and read the
whole statement again with the same settings.

What it may never do (the owner's rule: a statement whose own numbers don't add up is never "fixed"):
- change, add or drop a number: a move only takes words that are printed and puts them in another
  entry or column; several words in one move are joined (the halves of a cut number), nothing else;
- touch anything outside the spots shown;
- be kept unless the result adds up better than before: no fewer entries than the spots could account
  for, no new places that break, no entry left unreadable.
Whatever still does not add up afterwards stays exactly as the reader left it: for a bank we know, the
usual rules decide (SUSPICIOUS when the bank's own numbers don't add up); the repair never decides that.
"""
from __future__ import annotations

import copy
import logging
from contextlib import nullcontext
from dataclasses import dataclass, field

from analyser.engine import LoadedStatement
from analyser.layout_ai import hide_word
from analyser.model import Statement
from analyser.readers.generic import (
    RawRow,
    ReaderOptions,
    _entries_above,
    _page_rows,
    read_statement,
)
from analyser.readers.layout import (
    PageGeometry,
    Table,
    Word,
    find_table,
    group_lines,
    page_geometry_sets,
)
from analyser.readers.parallel import page_layouts
from analyser.unlock import open_statement
from analyser.verify import VerifyResult, verify

log = logging.getLogger(__name__)

MIN_SHARE = 0.95  # at least this share of entries must add up already: otherwise it is a layout problem
MAX_SPOTS = 5  # more places that break than this: the layout itself is misread, not a few entries
AROUND = 2  # entries shown either side of one that breaks
MONEY_FIELDS = ("debit", "credit", "amount", "balance")


# ====================================================================== which statements, which places

def _spot_ranges(st: Statement, check: VerifyResult) -> list[tuple[int, int, list[int]]]:
    """(first entry, last entry, entries that break) for each place, near breaks taken together."""
    idx = sorted({b.index for b in check.breaks})
    groups: list[list[int]] = []
    for i in idx:
        if groups and i - groups[-1][-1] <= 2 * AROUND:
            groups[-1].append(i)
        else:
            groups.append([i])
    last = len(st.transactions) - 1
    return [(max(0, g[0] - AROUND), min(last, g[-1] + AROUND), g) for g in groups]


def repairable(st: Statement, check: VerifyResult) -> bool:
    """A few places break in a statement that otherwise adds up: worth showing Claude those places."""
    n = len(st.transactions)
    if check.ok or not n or not check.breaks:
        return False
    if (n - len({b.index for b in check.breaks})) / n < MIN_SHARE:
        return False
    return len(_spot_ranges(st, check)) <= MAX_SPOTS


# ====================================================================== the pages, as the reader saw them

@dataclass
class PageInfo:
    geo: PageGeometry
    table: Table | None
    start_y: float
    rows: list[RawRow] = field(default_factory=list)
    head: list = field(default_factory=list)
    tail: list = field(default_factory=list)


def _pages(geos: list[PageGeometry], opt: ReaderOptions) -> list[PageInfo]:
    """Each page's table and entries, worked out exactly as read_statement does (without joining)."""
    out, table = [], None
    markers = opt.heading_names if opt.skip_marker_lines else None
    for page_no, geo in enumerate(geos, start=1):
        found = find_table(geo, opt.extra_columns, opt.heading_names)
        if found and table is not None and opt.skip_marker_lines and _entries_above(geo, table, found):
            found = None
        if found:
            for c in found.columns:
                if c.field in opt.fold_into_description:
                    c.field = "description"
            table, start = found, found.header_bottom
        else:
            start = 0.0
        info = PageInfo(geo, table, start)
        if table is not None:
            pr = _page_rows(geo, table, start, page_no, opt.description_spills, None, markers)
            info.rows, info.head, info.tail = pr.rows, pr.head, pr.tail
        out.append(info)
    return out


# ====================================================================== what Claude is shown

@dataclass
class Spot:
    no: int
    entries: list[int]  # statement entries shown, in order
    broken: list[int]  # those that do not add up
    labels: dict[str, int] = field(default_factory=dict)  # "E1" -> entry index
    anchors: dict[str, tuple[int, object]] = field(default_factory=dict)  # "E1" -> (page index, its dated Line)
    words: dict[int, tuple[int, Word]] = field(default_factory=dict)  # word id -> (page index, the Word)
    dropped: dict[str, str] = field(default_factory=dict)  # "D1" -> why the reader dropped it


def _row_for(pages: list[PageInfo], t) -> tuple[int, RawRow] | None:
    p = t.page_no - 1
    if not 0 <= p < len(pages):
        return None
    row = next((r for r in pages[p].rows if abs(r.top - t.row_top) < 0.01), None)
    return (p, row) if row else None


def _field(info: PageInfo, w: Word) -> str:
    col = info.table.column_of(w) if info.table else None
    return col.field if col else "outside"


def _problem(st: Statement, check: VerifyResult, i: int, row: RawRow | None) -> str:
    b = next(b for b in check.breaks if b.index == i)
    why = "no balance could be read for it" if b.printed is None else "its balance does not follow from the entry before it"
    if row is not None:
        stacked = [f for f in MONEY_FIELDS if len(row.cells.get(f, [])) > 1]
        if stacked:
            why += "; its " + ", ".join(stacked) + " cell holds more than one piece"
        if not any(row.cells.get(f) for f in ("debit", "credit", "amount")):
            why += "; no withdrawal or deposit was read for it"
    return why


def _why_dropped(row: RawRow, info: PageInfo) -> str:
    from analyser.readers.generic import _date, _partial_date
    if _date(row, "date") is None:
        part = "" if _partial_date(row) is None else ", only part of it"
        return f"its date could not be read in full{part}; the missing part may be a loose word nearby"
    return "no withdrawal or deposit could be read for it; its amount may be a loose word nearby"


def build_spots(st: Statement, check: VerifyResult, pages: list[PageInfo]) -> tuple[list[Spot], str] | None:
    """The places to show and their text for Claude, hidden. None if a place cannot be found on its page
    or a word cannot be hidden safely (then nothing is sent)."""
    spots, parts, next_id = [], [], 1
    taken = {(t.page_no - 1, round(t.row_top, 2)) for t in st.transactions}

    def dropped(p: int, rows: list[RawRow]) -> list[RawRow]:
        """Rows our reader threw away (no full date, no amount): the entry a page break cut is often one."""
        return [r for r in rows if (p, round(r.top, 2)) not in taken]

    for no, (first, last, broken) in enumerate(_spot_ranges(st, check), start=1):
        spot = Spot(no, list(range(first, last + 1)), broken)
        line_label: dict[int, str] = {}
        regions: dict[int, list] = {}
        for k, i in enumerate(spot.entries, start=1):
            found = _row_for(pages, st.transactions[i])
            if found is None:
                return None
            p, row = found
            label = f"E{k}"
            spot.labels[label] = i
            dated = next((ln for ln in row.lines if any(_field(pages[p], w) == "date" for w in ln.words)), row.lines[0])
            spot.anchors[label] = (p, dated)
            for ln in row.lines:
                line_label[id(ln)] = label
            regions.setdefault(p, []).extend(row.lines)
        # Rows the reader dropped next to the entries shown, and at the edge of the page before or after
        # (where a page break cuts): shown as entries D1, D2... that words can be moved into
        near: list[tuple[int, RawRow]] = []
        for p in sorted(regions):
            info, lines = pages[p], regions[p]
            top, bottom = min(ln.top for ln in lines), max(ln.bottom for ln in lines)
            near += [(p, r) for r in dropped(p, info.rows) if top - 40 <= r.top <= bottom + 40]
            if p > 0 and pages[p - 1].rows:
                near += [(p - 1, r) for r in dropped(p - 1, pages[p - 1].rows[-1:])]
            if p + 1 < len(pages) and pages[p + 1].rows:
                near += [(p + 1, r) for r in dropped(p + 1, pages[p + 1].rows[:1])]
        seen_rows = set()
        for k, (p, row) in enumerate(near, start=1):
            if id(row) in seen_rows:
                continue
            seen_rows.add(id(row))
            label = f"D{len(seen_rows)}"
            spot.dropped[label] = _why_dropped(row, pages[p])
            dated = next((ln for ln in row.lines if any(_field(pages[p], w) == "date" for w in ln.words)), row.lines[0])
            spot.anchors[label] = (p, dated)
            spot.labels[label] = -1
            for ln in row.lines:
                line_label[id(ln)] = label
            regions.setdefault(p, []).extend(row.lines)
        # The loose lines around: between the entries shown, and at the page's top and foot when an entry
        # shown is the first or last on its page (where a page break cuts)
        for p in sorted(regions):
            info, lines = pages[p], regions[p]
            top, bottom = min(ln.top for ln in lines), max(ln.bottom for ln in lines)
            ids = {id(r) for r in info.rows}
            shown = {id(r) for i in spot.entries if (f := _row_for(pages, st.transactions[i])) and f[0] == p for r in [f[1]]}
            extra = [ln for ln in info.head + info.tail if top - 40 <= ln.top <= bottom + 40]
            first_shown = info.rows and (id(info.rows[0]) in shown or line_label.get(id(info.rows[0].lines[0]), "").startswith("D"))
            last_shown = info.rows and (id(info.rows[-1]) in shown or line_label.get(id(info.rows[-1].lines[0]), "").startswith("D"))
            if first_shown:
                extra += info.head
                if p > 0:
                    extra += pages[p - 1].tail
            if last_shown:
                extra += info.tail
                if p + 1 < len(pages):
                    extra += pages[p + 1].head
            del ids
            for ln in extra:
                if id(ln) not in line_label:
                    line_label[id(ln)] = "loose"
                    owner = next((q for q, pi in enumerate(pages) if ln in pi.head or ln in pi.tail), p)
                    regions.setdefault(owner, []).append(ln)
        text = [f"Spot {no}: " + "; ".join(
            f"E{spot.entries.index(i) + 1} does not add up ({_problem(st, check, i, _row_for(pages, st.transactions[i])[1])})"
            for i in broken)
            + "".join(f"; {label} was dropped by the reader ({why})" for label, why in spot.dropped.items())]
        for p in sorted(regions):
            text.append(f"page {p + 1}")
            seen = set()
            for ln in sorted(regions[p], key=lambda ln: ln.top):
                if id(ln) in seen:
                    continue
                seen.add(id(ln))
                cells = []
                for w in sorted(ln.words, key=lambda w: w.x0):
                    hidden = hide_word(w.text)
                    if hidden is None:
                        log.warning("Repair not sent to Claude: a word could not be hidden")
                        return None
                    spot.words[next_id] = (p, w)
                    cells.append(f"[w{next_id} {_field(pages[p], w)}] {hidden}")
                    next_id += 1
                text.append(f"  {line_label[id(ln)]:5} | " + "  ".join(cells))
        spots.append(spot)
        parts.append("\n".join(text))
    return spots, "\n\n".join(parts)


# ====================================================================== making Claude's moves

MAX_OPTIONS = 3  # Claude's best answer and up to two others per place: each is read again, the balances decide


def _valid_moves(spot: Spot, moves_in: list, pages: list[PageInfo]) -> list[tuple[list[int], str, str]] | None:
    """One list of Claude's moves for one place, checked: words of this place, used once, into an entry
    of this place (or NEW, with its date among the moves) and a column its page has. None when anything
    is off (that answer is dropped)."""
    moves, used = [], set()
    for m in moves_in or []:
        if not isinstance(m, dict):
            return None
        words, entry, column = m.get("words") or [], m.get("entry"), m.get("column")
        if not words or any(w not in spot.words or w in used for w in words):
            return None
        if entry == "NEW":
            p = spot.words[words[0]][0]
        elif entry in spot.labels:
            p, _ = spot.anchors[entry]
        else:
            return None
        fields = {c.field for c in pages[p].table.columns} if pages[p].table else set()
        if column not in fields - {"other"}:
            return None
        used.update(words)
        moves.append((words, entry, column))
    if any(e == "NEW" for _, e, _ in moves) and not any(e == "NEW" and c == "date" for _, e, c in moves):
        return None
    return moves or None


def _options(spot: Spot, answer: dict, pages: list[PageInfo]) -> list[list]:
    if answer.get("verdict") != "moves":
        return []
    lists = [answer.get("moves")] + list(answer.get("alternatives") or [])
    out = [m for m in (_valid_moves(spot, x, pages) for x in lists[:MAX_OPTIONS]) if m]
    return out


def _apply(spot: Spot, moves, pages: list[PageInfo]) -> set[int]:
    """Make the moves on the page copies. Returns the pages changed."""
    changed = set()
    new_at = None  # where a NEW entry starts: its date's own place
    for words, entry, column in moves:
        if entry == "NEW" and column == "date":
            p0, w0 = spot.words[words[0]]
            new_at = (p0, w0.top)
    for words, entry, column in moves:
        parts = [spot.words[w] for w in words]
        text = "".join(w.text for _, w in parts)
        width = sum(w.x1 - w.x0 for _, w in parts)
        if entry == "NEW":
            p, top = new_at
        else:
            p, anchor = spot.anchors[entry]
            top = anchor.top
        col = next(c for c in pages[p].table.columns if c.field == column)
        if column in MONEY_FIELDS:  # amounts sit right-aligned in their column
            x1 = col.x1 - 1.5
            x0 = max(col.x0 + 0.5, x1 - width)
        else:
            x0 = col.x0 + 1.5
            x1 = min(col.x1 - 0.5, x0 + width)
        height = parts[0][1].bottom - parts[0][1].top
        for q, w in parts:
            pages[q].geo.words = [o for o in pages[q].geo.words if o is not w]
            changed.add(q)
        pages[p].geo.words.append(Word(text, x0, x1, top, top + height))
        changed.add(p)
    for q in changed:
        pages[q].geo.lines = group_lines(pages[q].geo.words)
    return changed


# ====================================================================== the whole step

@dataclass
class RepairResult:
    loaded: LoadedStatement  # the repaired statement, or the one given when nothing was kept
    fixed: list[Spot] = field(default_factory=list)
    left: list[Spot] = field(default_factory=list)
    asked: bool = False  # Claude was called
    verdicts: list[str] = field(default_factory=list)  # Claude's word per place, for the owner


def _skipped(st: Statement) -> int:
    return sum("skipped" in w or "unreadable" in w for w in st.warnings)


def _better(st, check, new, new_check, spots: int) -> bool:
    """Kept only when fewer entries break, none on a page that did not break before, no entry is lost
    beyond what the places could account for, no row more is skipped, and no new problem appears."""
    return (len(new_check.breaks) < len(check.breaks)
            and {b.page_no for b in new_check.breaks} <= {b.page_no for b in check.breaks}
            and len(new.transactions) >= len(st.transactions) - spots
            and _skipped(new) <= _skipped(st) and not (new_check.problems and not check.problems))


def repair(path, password, loaded: LoadedStatement, reader, geometries: list[PageGeometry] | None = None,
           left_is_ours: bool = False, pdf=None) -> RepairResult:
    """Try step 2c on a loaded statement. `reader`: a LayoutReader (its .repair asks Claude). left_is_ours:
    places still off afterwards are our reader's (a new layout): they go to the report as pages to check.
    For a bank we know they stay as read, and the usual rules decide what they mean."""
    st, check, opt = loaded.statement, loaded.check, loaded.reader_options
    result = RepairResult(loaded)
    if reader is None or opt is None or not repairable(st, check):
        return result
    key = (opt.y_tolerance, opt.use_text_flow)
    with (nullcontext(pdf) if pdf is not None else open_statement(path, password)) as doc:
        if geometries is None:
            found = page_layouts(path, password, len(doc.pages), [key])
            geometries = found[key] if found else [page_geometry_sets(pg, [key])[0] for pg in doc.pages]
        geos = copy.deepcopy(geometries)
        pages = _pages(geos, opt)
        built = build_spots(st, check, pages)
        if built is None:
            return result
        spots, text = built
        answer = reader.repair(text)
        result.asked = True
        if not isinstance(answer, dict):
            return result
        by_no = {a.get("spot"): a for a in answer.get("spots") or [] if isinstance(a, dict)}
        options = []
        for spot in spots:
            a = by_no.get(spot.no) or {}
            result.verdicts.append(f"{a.get('verdict', 'no answer')}: {str(a.get('why', ''))[:120]}")
            options.append(_options(spot, a, pages))
        if not any(options):
            result.left = spots
            return result
        # Try 1: every place's best answer; tries 2 and 3: each place's next answer where it has one
        best = None
        for k in range(max(len(o) for o in options)):
            work_geos, work_pages, work_spots = copy.deepcopy((geos, pages, spots))
            tried = []
            for spot, opts, wspot in zip(spots, options, work_spots):
                if opts:
                    _apply(wspot, opts[min(k, len(opts) - 1)], work_pages)
                    tried.append(spot)
            try:
                new = read_statement(doc, st.bank, opt, statement_no=st.statement_no, geometries=work_geos)
            except Exception:  # noqa: BLE001, S112 - a repair that breaks the reader is simply not kept
                continue
            new_check = verify(new)
            if _better(st, check, new, new_check, len(spots)) and (best is None or len(new_check.breaks) < len(best[1].breaks)):
                best = new, new_check, tried
            if best is not None and best[1].ok:
                break
    if best is None:
        result.left = spots
        log.info("Repair not kept: no answer made it add up better")
        return result
    new, new_check, tried = best
    new_pages = {b.page_no for b in new_check.breaks}
    for spot in spots:
        spot_pages = {st.transactions[i].page_no for i in spot.broken}
        (result.fixed if spot in tried and not (spot_pages & new_pages) else result.left).append(spot)
    for name in ("account_holder", "account_no", "overdraft", "period_from", "period_to", "opening_balance"):
        if getattr(new, name, None) in (None, "") and getattr(st, name, None) not in (None, ""):
            setattr(new, name, getattr(st, name))
    new.repaired_pages = sorted({st.transactions[i].page_no for s in result.fixed for i in s.broken})
    if left_is_ours:
        new.unplaced = sorted(set(new.unplaced) | new_pages)
    result.loaded = LoadedStatement(statement=new, check=new_check, file_name=loaded.file_name,
                                    first_page_png=loaded.first_page_png, second_reading=loaded.second_reading,
                                    new_layout=loaded.new_layout, suggested_profile=loaded.suggested_profile,
                                    header=loaded.header, reader_options=opt,
                                    own_numbers=loaded.own_numbers if new_check.breaks else None)
    log.info("Repair kept: %s of %s places fixed", len(result.fixed), len(spots))
    return result
