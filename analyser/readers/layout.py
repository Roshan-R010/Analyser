"""Page geometry: words, text lines, ruled lines, and the transaction table's columns.

Nothing here knows about any particular bank. Columns are found from the heading
row's words; a bank profile can add heading names the generic list doesn't know.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

LINE_TOLERANCE = 2.0  # words whose tops differ by less than this are on one line
COLUMN_GAP = 6.0  # a horizontal gap wider than this separates heading columns
STRAY_GAP = 25.0  # a heading word this far from every main-line heading starts a column of its own
HEADER_SECOND_LINE = 14.0  # max distance to a wrapped second heading line

# Heading text -> field. Checked in order; the first match wins.
FIELD_RULES: list[tuple[str, str]] = [
    (r"^(s ?no|sl ?no|sr ?no|serial.*)$", "other"),
    (r"^(cod|code|tran ?code|txn ?code|trn ?code)$", "code"),
    (r"value ?(date|dt)", "value_date"),
    (r"^(dr ?cr|cr ?dr|type|dr cr)$", "drcr"),
    (r"(chq|cheque|instrument).*(ref)|(ref).*(chq|cheque)", "ref_no"),
    (r"chq|cheque|instrument", "cheque_no"),
    (r"\bref|reference|\b(transaction|tran|txn) ?id\b|utr", "ref_no"),
    (r"balance", "balance"),
    (r"withdrawal|debit|\bdr\b|paid out", "debit"),
    (r"deposit|credit|\bcr\b|paid in", "credit"),
    (r"amount|amt", "amount"),
    (r"date|\bdt\b", "date"),
    (r"particular|narration|description|remark|detail", "description"),
]

# Used to recognise the heading row itself: at least 3 of these groups present
HEADING_GROUPS = [
    r"\bdate\b",
    r"balance\b",
    r"\b(debit|withdrawal)",
    r"\b(credit|deposit)",
    r"\b(particulars|narration|description|remarks|details)\b",
]


@dataclass(slots=True)  # slots: a 400-page statement has a quarter of a million words
class Word:
    text: str
    x0: float
    x1: float
    top: float
    bottom: float

    @property
    def xc(self) -> float:
        return (self.x0 + self.x1) / 2

    @property
    def yc(self) -> float:
        return (self.top + self.bottom) / 2


@dataclass(slots=True)
class Line:
    words: list[Word]

    @property
    def top(self) -> float:
        return min(w.top for w in self.words)

    @property
    def bottom(self) -> float:
        return max(w.bottom for w in self.words)

    @property
    def text(self) -> str:
        return " ".join(w.text for w in self.words)


@dataclass
class Column:
    name: str  # heading text, e.g. "Withdrawal (Dr)"
    field: str  # standard field, e.g. "debit"
    x0: float  # words whose centre falls in [x0, x1) belong to this column
    x1: float


@dataclass
class Table:
    columns: list[Column]
    header_bottom: float  # y below which the transactions start on this page

    def by_field(self) -> dict[str, Column]:
        return {c.field: c for c in self.columns if c.field != "other"}

    def column_of(self, word: Word) -> Column | None:
        for c in self.columns:
            if c.x0 <= word.xc < c.x1:
                return c
        return None


@dataclass
class PageGeometry:
    words: list[Word]
    lines: list[Line]
    h_rules: list[float]  # y positions of horizontal ruled lines
    v_rules: list[tuple[float, float, float]]  # (x, top, bottom) of vertical ruled lines
    width: float
    height: float = 0.0
    extra: dict = field(default_factory=dict)


def page_geometry(page, y_tolerance: float = 3, use_text_flow: bool = False, close: bool = True) -> PageGeometry:
    """y_tolerance: how far apart (points) letters may sit and still be one word's line. Statements
    that set 6-point text on 6-point lines need a smaller value, or neighbouring lines get mixed.
    use_text_flow: build words in the order the PDF draws them, not left to right. Needed when text runs
    on unseen past its cell and under the next one, or the two merge into one word."""
    raw = page.extract_words(keep_blank_chars=False, use_text_flow=use_text_flow, y_tolerance=y_tolerance)
    words = [Word(w["text"], w["x0"], w["x1"], w["top"], w["bottom"]) for w in raw]
    h, v = [], []
    for e in page.edges:
        if e["orientation"] == "h" and (e["x1"] - e["x0"]) > 20:
            h.append(round(e["top"], 1))
        elif e["orientation"] == "v" and (e["bottom"] - e["top"]) > 5:
            v.append((round(e["x0"], 1), e["top"], e["bottom"]))
    geo = PageGeometry(words=words, lines=group_lines(words), h_rules=_dedupe(h),
                       v_rules=v, width=page.width, height=page.height)
    # pdfplumber keeps every letter of a page it has read until the file is closed: 200 pages took 1.9 GB.
    # Everything needed is in `geo` now, so let the page go (it is parsed again if anyone asks for it).
    if close:
        page.close()
    return geo


def page_geometry_sets(page, keys) -> list[PageGeometry]:
    """The page's layout for each (y_tolerance, use_text_flow) in `keys`, from one parse of the page.
    Parsing is nearly all the cost (about 98%); grouping the letters into words again is cheap."""
    geos = [page_geometry(page, y, flow, close=False) for y, flow in keys]
    page.close()
    return geos


def group_lines(words: list[Word]) -> list[Line]:
    lines: list[Line] = []
    for w in sorted(words, key=lambda w: (w.top, w.x0)):
        if lines and abs(lines[-1].words[0].top - w.top) < LINE_TOLERANCE:
            lines[-1].words.append(w)
        else:
            lines.append(Line([w]))
    for ln in lines:
        ln.words.sort(key=lambda w: w.x0)
    return lines


def _dedupe(values: list[float], tol: float = 1.0) -> list[float]:
    out: list[float] = []
    for v in sorted(values):
        if not out or v - out[-1] > tol:
            out.append(v)
    return out


def normalise_heading(text: str) -> str:
    t = re.sub(r"[^a-z0-9 ]+", " ", text.lower())
    return re.sub(r"\s+", " ", t).strip()


def field_for(heading: str, extra_rules: list[tuple[str, str]] | None = None) -> str:
    name = normalise_heading(heading)
    for pattern, fld in (extra_rules or []) + FIELD_RULES:
        if re.search(pattern, name):
            return fld
    return "other"


def heading_rules(named: dict[str, str]) -> tuple[tuple[str, ...], list[tuple[str, str]]]:
    """Heading names a bank prints, by field (from Claude reading page 1 of a bank we have no profile for):
    the names to recognise its heading row by, and rules that put each column in its field. Longer names
    are checked first, so a "Date" column never takes over "Value Date"."""
    names = tuple(sorted({normalise_heading(h) for h in named if normalise_heading(h)}, key=len, reverse=True))
    rules = [(rf"^{re.escape(normalise_heading(h))}\b", fld)
             for h, fld in sorted(named.items(), key=lambda kv: len(normalise_heading(kv[0])), reverse=True)
             if normalise_heading(h)]
    return names, rules


def _heading_score(text: str, names: tuple[str, ...] = ()) -> int:
    """How many column headings a line holds: our usual words, or the names a bank was given."""
    low = text.lower()
    usual = sum(bool(re.search(g, low)) for g in HEADING_GROUPS)
    if not names:
        return usual
    norm = normalise_heading(text)
    return max(usual, sum(bool(re.search(rf"(^|\s){re.escape(n)}(\s|$)", norm)) for n in names))


def is_heading_line(text: str, names: tuple[str, ...] = ()) -> bool:
    return _heading_score(text, names) >= 3


def find_table(geo: PageGeometry, extra_rules: list[tuple[str, str]] | None = None,
               names: tuple[str, ...] = ()) -> Table | None:
    """Find the transaction table's heading row on this page and build its columns.
    names: heading names a new bank prints (see heading_rules), so its heading row is recognised."""
    for i, line in enumerate(geo.lines):
        # The heading may wrap over up to three lines ("Withdra" / "wal" / "(Dr)"), so the words that
        # name the columns can be spread across them
        wrapped = [line]
        starts = not re.search(r"\d", line.text) and _heading_score(line.text, names) >= 2
        for nxt in geo.lines[i + 1:i + 3] if starts else []:
            if nxt.top - wrapped[-1].top > HEADER_SECOND_LINE or re.search(r"\d", nxt.text):
                break
            wrapped.append(nxt)
        if not is_heading_line(" ".join(ln.text for ln in wrapped), names):
            continue
        heading_lines = [line]
        for nxt in geo.lines[i + 1:i + 3]:
            gap = nxt.top - heading_lines[-1].top
            if gap > HEADER_SECOND_LINE or re.search(r"\d", nxt.text):
                break
            # A ruled line closes the heading: what is below it is the first entry (Yes Bank), even
            # when it sits close and has no digits
            if (is_heading_line(" ".join(ln.text for ln in heading_lines), names)
                    and _ruled_between(geo.h_rules, heading_lines[-1], nxt)):
                break
            heading_lines.append(nxt)
        # A short line just above the heading can belong to it ("Cheque" over "/Reference No")
        above = geo.lines[i - 1] if i > 0 else None
        if above and not (line.top - above.top <= HEADER_SECOND_LINE and not re.search(r"\d", above.text)
                          and len(above.words) <= 3):
            above = None
        table = _build_columns(geo, heading_lines, extra_rules, above)
        if table:
            return table
    return None


def _ruled_between(rules: list[float], above: Line, below: Line) -> bool:
    return any(above.bottom - 1 <= y <= below.top + 1 for y in rules)


def _stray_heading_groups(words: list[Word], groups: list[list[Word]]) -> list[list[Word]]:
    """Heading words on the lines above/below the main heading line that sit well away from every main-line
    heading: they name a column the main line leaves blank (BOM: "Cheque" / "/Reference No"). Words that
    touch each other horizontally form one heading."""
    stray = sorted((w for w in words
                    if all(w.x0 > g[-1].x1 + STRAY_GAP or w.x1 < g[0].x0 - STRAY_GAP for g in groups)),
                   key=lambda w: w.x0)
    clusters: list[list[Word]] = []
    for w in stray:
        if clusters and w.x0 <= max(x.x1 for x in clusters[-1]) + COLUMN_GAP:
            clusters[-1].append(w)
        else:
            clusters.append([w])
    return clusters


def _build_columns(geo: PageGeometry, heading_lines: list[Line],
                   extra_rules: list[tuple[str, str]] | None, above: Line | None = None) -> Table | None:
    first = heading_lines[0]
    bottom = heading_lines[-1].bottom

    # Column bands: from vertical ruled lines crossing the heading, if there are enough
    xs = sorted({x for x, t, b in geo.v_rules if t <= first.bottom and b >= first.top})
    xs = _dedupe(xs, tol=2.0)
    groups: list[list[Word]] = []
    bands: list[tuple[float, float]] = []
    extra_words = (above.words if above else []) + [w for ln in heading_lines[1:] for w in ln.words]
    if len(xs) >= 4:
        for a, b in zip(xs, xs[1:]):
            ws = [w for w in first.words if a <= w.xc < b]
            if not ws:  # a ruled column whose heading sits on the line above or below ("Cheque" / "/Reference No")
                ws = [w for w in extra_words if a <= w.xc < b]
            if ws:
                groups.append(ws)
                bands.append((a, b))
    else:
        for w in first.words:
            if groups and w.x0 - groups[-1][-1].x1 < COLUMN_GAP:
                groups[-1].append(w)
            else:
                groups.append([w])
        strays = _stray_heading_groups(extra_words, groups)
        if strays:
            groups = sorted(groups + strays, key=lambda g: min(w.x0 for w in g))
        # Boundaries halfway between neighbouring headings
        for k, g in enumerate(groups):
            left = 0.0 if k == 0 else (groups[k - 1][-1].x1 + g[0].x0) / 2
            right = geo.width if k == len(groups) - 1 else (g[-1].x1 + groups[k + 1][0].x0) / 2
            bands.append((left, right))

    in_stray = {id(w) for g in groups for w in g if w not in first.words}
    names = [" ".join(w.text for w in sorted(g, key=lambda w: (round(w.top), w.x0))) for g in groups]
    # Wrapped heading words (e.g. "Withdrawal" / "(Dr)") join the column above them
    for ln in heading_lines[1:]:
        for w in ln.words:
            if id(w) in in_stray:
                continue
            for k, (a, b) in enumerate(bands):
                if a <= w.xc < b:
                    names[k] += " " + w.text
                    break

    columns, seen = [], set()
    for name, (a, b) in zip(names, bands):
        fld = field_for(name, extra_rules)
        if fld in seen:
            fld = "other"  # keep the first column for each field
        seen.add(fld)
        columns.append(Column(name=name, field=fld, x0=a, x1=b))

    fields = {c.field for c in columns}
    has_amounts = {"debit", "credit"} <= fields or "amount" in fields
    if "date" not in fields or "balance" not in fields or not has_amounts:
        return None
    return Table(columns=columns, header_bottom=bottom)
