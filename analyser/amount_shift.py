"""Amounts read one entry off, put back by the balances.

On a page with no ruled lines, our reader starts an entry at its dated line. An amount printed a little
higher than that line is read into the entry above it; one printed well lower can be read into the entry
below. Then a whole run of entries breaks, each holding its neighbour's amount, while every balance is
where it should be.

When that happens, try the run's amounts one entry later (and one entry earlier). Keep it only when every
entry of the run then adds up exactly, every amount of the run is used once, and no amount is left over.
No figure changes: only which entry a printed amount belongs to. A statement whose own numbers do not add
up cannot be made to add up this way, so it is never hidden (see the tests).

Runs only when a reading does not add up, so a normal read costs nothing more.
"""
from __future__ import annotations

from analyser.model import ZERO, Statement
from analyser.verify import verify

MIN_ENTRIES = 4  # on a page: fewer than this is not a run read one entry off


def shift_amounts(st: Statement) -> int:
    """Put back pages whose amounts were read one entry off. Changes `st` in place; returns how many pages.

    Page by page (each page starts its own entries): try every amount on the page one entry later (an
    amount printed higher went into the entry above) and one entry earlier (printed lower). Kept only when
    no amount is pushed off the page and every entry of the page that gets an amount adds up exactly. The
    entry left with none (its amount printed above the page's first entry, lost with the heading) stays
    not adding up, and its page is marked as one our reader missed something on: it is shown as a place
    to check, never as a sign the statement was changed."""
    tx = st.transactions
    check = verify(st)
    if check.ok or not tx:
        return 0
    broken = {b.page_no for b in check.breaks}
    saved = [(t.debit, t.credit) for t in tx], list(st.unplaced)
    fixed = 0
    carry = None  # an amount pushed off the foot of the page before: the first entry of this page's
    for page in sorted({t.page_no for t in tx}):
        idx = [i for i, t in enumerate(tx) if t.page_no == page]
        incoming, carry = carry, None
        if page not in broken and incoming is None:
            continue
        if len(idx) < MIN_ENTRIES or idx != list(range(idx[0], idx[-1] + 1)):
            if incoming is not None:
                return _undo(st, saved)  # an amount carried over must land: else nothing is kept
            continue
        lo, hi = idx[0], idx[-1]
        old = [(t.debit, t.credit) for t in tx[lo:hi + 1]]
        done = False
        for k in (1, -1) if incoming is None else (1,):
            pushed = old[-1] if k == 1 else old[0]
            if k == -1 and pushed != (ZERO, ZERO):
                continue
            first = incoming if (k == 1 and incoming is not None) else (ZERO, ZERO)
            new = [old[j - k] if 0 <= j - k < len(old) else first for j in range(len(old))]
            empty = lo if k == 1 else hi  # the entry that gets no amount from this page
            if all(_adds_up_at(st, i, new[i - lo]) for i in range(lo, hi + 1) if i != empty):
                for t, (debit, credit) in zip(tx[lo:hi + 1], new, strict=True):
                    t.debit, t.credit = debit, credit
                if not _adds_up_at(st, empty, new[empty - lo]):
                    st.unplaced = sorted(set(st.unplaced) | {page})
                if k == 1 and pushed != (ZERO, ZERO):
                    carry = pushed
                fixed += 1
                done = True
                break
        if incoming is not None and not done:
            return _undo(st, saved)
    if carry is not None:
        return _undo(st, saved)
    # Kept only when what still breaks is all on pages marked as ours: else a statement we could not
    # read could come out looking edited (SUSPICIOUS). Then everything goes back as it was.
    if fixed and not {b.page_no for b in verify(st).breaks} <= set(st.unplaced):
        return _undo(st, saved)
    return fixed


def _undo(st: Statement, saved) -> int:
    for t, (debit, credit) in zip(st.transactions, saved[0], strict=True):
        t.debit, t.credit = debit, credit
    st.unplaced = saved[1]
    return 0


def _adds_up_at(st: Statement, i: int, amount) -> bool:
    tx = st.transactions
    before = tx[i - 1].balance if i > 0 else st.opening_balance
    debit, credit = amount
    return before is not None and tx[i].balance is not None and before - debit + credit == tx[i].balance
