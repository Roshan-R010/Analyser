"""Statements whose own numbers don't add up: what is wrong and exactly where.

A statement in a layout we know (a bank profile read it) but whose balances or printed totals
fail the check is still reported, marked SUSPICIOUS. For each statement this lists the entries
where the running balance stops following from the entry before, with the page, and what
that pattern usually means. It can also be a layout detail we read wrongly, so the wording
says "compare with the original" rather than accusing anyone.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from analyser.fmt import inr, inr2


MARKED = "So this statement is marked as suspicious."
FRESH_COPY = "Please get a fresh statement directly from the bank."
CHECK_OPENING = "Please check the opening balance with the original statement."
MAX_PLACES = 2  # places explained, in the message and in the report; of all the others only the page and line (the owner)
MAX_FINDINGS = 2
MANY_BREAKS = 3  # this many broken rows (or a printed-total mismatch) makes it "highly" suspicious


def check_pages(loaded) -> list[int]:
    """Every page of the PDF to compare by hand: where a balance does not follow, and where a row could
    not be read (the break then shows up on the next row, which may be on the next page)."""
    pages = {b.page_no for b in loaded.check.breaks}
    pages |= {int(m.group(1)) for w in loaded.statement.warnings if (m := re.match(r"page (\d+):", w))}
    return sorted(pages)


def gap_amount(check) -> Decimal:
    """How much the balances are off in all: each broken row's printed balance against what it should be."""
    return sum((abs(b.printed - b.expected) for b in check.breaks if b.printed is not None), Decimal(0))


def page_list(pages: list[int]) -> str:
    """"3, 9-11, 20"."""
    runs: list[list[int]] = []
    for p in pages:
        if runs and p == runs[-1][1] + 1:
            runs[-1][1] = p
        else:
            runs.append([p, p])
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in runs)


def lines_off(loaded) -> list[str]:
    """Every entry that is off as "Page 3: lines 5, 8-9": its place among the entries of that page, from the top."""
    st = loaded.statement
    if st.place != "page":  # a sheet's rows have numbers of their own
        return [f"Rows {page_list(sorted({b.page_no for b in loaded.check.breaks}))}"]
    tops: dict[int, list[tuple[float, int]]] = {}
    for i, t in enumerate(st.transactions):
        tops.setdefault(t.page_no, []).append((t.row_top or 0, i))
    line_of = {i: n for rows in tops.values() for n, (_, i) in enumerate(sorted(rows), 1)}
    by_page: dict[int, set[int]] = {}
    for b in loaded.check.breaks:
        by_page.setdefault(st.transactions[b.index].page_no, set()).add(line_of[b.index])
    return [f"Page {p}: line{'s' if len(n) > 1 else ''} {page_list(sorted(n))}" for p, n in sorted(by_page.items())]


def opening_differs(st) -> str:
    return (f"The entries start from {_rupees(st.opening_balance)}, "
            f"but the opening balance says {_rupees(st.printed_opening)}.")


@dataclass
class Finding:
    page_no: int
    date: date
    description: str
    previous: Decimal | None  # balance before this entry (as printed on the row before)
    debit: Decimal
    credit: Decimal
    expected: Decimal  # previous balance + credit - debit
    printed: Decimal | None  # balance the statement prints on this row
    hint: str

    @property
    def difference(self) -> Decimal | None:
        return None if self.printed is None else abs(self.printed - self.expected)


@dataclass
class Place:
    """One place that does not add up, in plain words: the message and page 1 both print these."""
    where: str
    lines: list[str]
    gap: str = ""


def _rupees(x: Decimal) -> str:
    return f"-₹{inr2(-x)}" if x < 0 else f"₹{inr2(x)}"


def _place(f: Finding, place: str) -> Place:
    where = f"{place.title()} {f.page_no} · {f.date:%d %b %Y}"
    did = f"received {_rupees(f.credit)}" if f.credit else f"paid {_rupees(f.debit)}"
    had = f"They had {_rupees(f.previous)} and {did}."
    if f.printed is None:
        return Place(where, [had, f"It should leave {_rupees(f.expected)}, but no balance is printed."])
    return Place(where, [had, f"It should leave {_rupees(f.expected)}, but it says {_rupees(f.printed)}."],
                 f"{_rupees(f.difference)} is {'missing' if f.printed < f.expected else 'extra'}.")


def _totals(st, check) -> list[str]:
    """What the statement's own printed figures say against its entries (verify() decides that they differ)."""
    def differs(start: str) -> bool:
        return any(p.startswith(start) for p in check.problems)
    out = []
    if differs("Total debit"):
        out.append(f"The payments add up to {_rupees(sum((t.debit for t in st.transactions), Decimal(0)))}, "
                   f"but the statement's total says {_rupees(st.printed_total_debit)}.")
    if differs("Total credit"):
        out.append(f"The money received adds up to {_rupees(sum((t.credit for t in st.transactions), Decimal(0)))}, "
                   f"but the statement's total says {_rupees(st.printed_total_credit)}.")
    if differs("Opening balance worked"):
        out.append(opening_differs(st))
    if differs("Closing balance"):
        out.append(f"The last entry leaves {_rupees(st.transactions[-1].balance)}, "
                   f"but the statement's closing balance says {_rupees(st.printed_closing)}.")
    return out or list(check.problems)


@dataclass
class SuspiciousStatement:
    statement_no: int
    bank: str
    file_name: str
    rows: int
    breaks: int
    level: str  # "high" or "watch"
    findings: list[Finding] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)  # printed totals / opening / closing that disagree
    what_might_be_wrong: list[str] = field(default_factory=list)
    pages: str = ""  # every page to check by hand, e.g. "3, 9-11"
    place: str = "page"  # what those numbers count: a PDF's pages or a sheet's rows
    off_by: Decimal = Decimal(0)  # the broken rows' differences, added up
    places: list[Place] = field(default_factory=list)  # the first MAX_PLACES, in plain words
    totals: list[str] = field(default_factory=list)  # printed totals that disagree, in plain words
    account_end: str = ""  # last 4 digits, to tell two statements apart
    pages_not_told: bool = False  # there are pages to check that `places` does not name
    lines: list[str] = field(default_factory=list)  # every entry that is off, "Page 3: lines 5, 8-9"
    unread_pages: str = ""  # pages to check by hand on which no entry is off: a row there could not be read

    @property
    def more_places(self) -> int:
        return max(0, self.breaks - len(self.places))

    @property
    def more(self) -> int:
        return max(0, self.breaks - len(self.findings))


def _hint(idx: int, t, prev_t, finding: Finding, place: str = "page") -> str:
    if finding.printed is None:
        return "No balance is printed on this row."
    if idx == 0:
        return "The first entry does not follow from the opening balance."
    if place == "page" and prev_t is not None and prev_t.page_no != t.page_no:
        return f"First entry on page {t.page_no}: it does not follow the last entry of page {prev_t.page_no}."
    if finding.previous is not None and finding.printed == finding.previous + t.debit - t.credit and t.debit != t.credit:
        return "Looks like the debit and credit were swapped on this row."
    if finding.printed == finding.previous:
        return "The balance did not move although the entry has an amount."
    return "The balance printed here is not what the entries above it add up to."


def build_suspicion(loaded: list) -> list[SuspiciousStatement]:
    """One entry for each statement that failed its check but was still readable."""
    out = []
    for ls in loaded:
        # a gap our reader left, or an opening balance to compare, is not a finding
        if ls.check.ok or getattr(ls, "reader_gap", False) or getattr(ls, "opening_unclear", False):
            continue
        st, check = ls.statement, ls.check
        tx = st.transactions
        findings = []
        for b in check.breaks[:MAX_FINDINGS]:
            t = tx[b.index]
            prev_t = tx[b.index - 1] if b.index > 0 else None
            previous = b.expected - t.credit + t.debit
            f = Finding(page_no=t.page_no, date=t.date, description=t.description[:90], previous=previous,
                        debit=t.debit, credit=t.credit, expected=b.expected, printed=b.printed, hint="")
            f.hint = _hint(b.index, t, prev_t, f, st.place)
            findings.append(f)

        notes = []
        if check.breaks:
            isolated = len(check.breaks) < max(1, check.rows_checked // 50)
            notes.append(
                f"{len(check.breaks)} of {check.rows_checked} entries do not follow from the entry before them. "
                + ("Every other entry continues correctly, which fits a changed amount or balance on those entries, "
                   "or entries removed at that point." if isolated else
                   "That many is more than a single edit: the statement may have been rewritten in several places."))
        if any(b.printed is None for b in check.breaks):
            notes.append("Some rows print no balance, so they cannot be checked.")
        for p in check.problems:
            if "Total debit" in p or "Total credit" in p:
                notes.append("The bank's own printed totals differ from the sum of the entries: entries may have "
                             "been added, removed or changed.")
                break
        notes.append("It can also be a detail of this bank's layout that we read wrongly. Compare the places "
                     "listed here with the original statement.")
        high = len(check.breaks) >= MANY_BREAKS or any("Total" in p for p in check.problems)
        out.append(SuspiciousStatement(
            statement_no=st.statement_no, bank=st.bank, file_name=ls.file_name, rows=check.rows_checked,
            breaks=len(check.breaks), level="high" if high else "watch", findings=findings,
            problems=list(check.problems), what_might_be_wrong=notes,
            pages=page_list(check_pages(ls)), place=st.place, off_by=gap_amount(check),
            places=[_place(f, st.place) for f in findings[:MAX_PLACES]],
            totals=_totals(st, check) if check.problems else [], account_end=st.account_no[-4:],
            pages_not_told=bool(set(check_pages(ls)) - {f.page_no for f in findings[:MAX_PLACES]}),
            lines=lines_off(ls) if len(check.breaks) > MAX_PLACES else [],
            unread_pages=page_list(sorted(set(check_pages(ls)) - {b.page_no for b in check.breaks}))))
    return out



def suspicion_flag(s: SuspiciousStatement) -> str:
    """The one line for the flags list."""
    if not s.breaks:
        return f"SUSPICIOUS: statement {s.statement_no}: its printed totals do not match its entries"
    return (f"SUSPICIOUS: statement {s.statement_no} does not add up on {s.place}"
            f"{'s' if ',' in s.pages or '-' in s.pages else ''} {s.pages}")


def opening_flag(ls) -> str:
    return f"Statement {ls.statement.statement_no}: {opening_differs(ls.statement)} {CHECK_OPENING}"


def check_by_hand_flag(ls) -> str:
    """The one flags-list line for a statement our reader could not match in full: where to look, no verdict."""
    st, breaks = ls.statement, ls.check.breaks
    first = st.transactions[breaks[0].index] if breaks else None
    at = f"; first at {st.place} {first.page_no}, {first.date:%d %b %Y}" if first else ""
    pages = page_list(check_pages(ls))
    return (f"Statement {st.statement_no}: {len(breaks)} of {ls.check.rows_checked} entries could not be matched "
            f"to the balance before them{_off(ls.check)}{at}. Check {st.place if ',' not in pages and '-' not in pages else st.place + 's'} "
            f"{pages} against the original.")


def _off(check) -> str:
    amount = gap_amount(check)
    return f" (₹{inr(amount)} in all)" if amount else ""
