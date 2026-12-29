"""Amounts read one entry off on a page without rules (printed a little higher than their dated line)
are put back by the balances. An edited amount is not: it stays where it is, and the statement suspicious."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal as D

from analyser.amount_shift import shift_amounts
from analyser.engine import LoadedStatement
from analyser.model import ZERO, Statement, Transaction
from analyser.verify import verify


def statement(shift_page: int | None = None, edited: int | None = None) -> Statement:
    st = Statement(bank="hdfc", opening_balance=D(10000))
    bal = D(10000)
    for i in range(30):
        out = D(100 + 7 * i)
        bal -= out
        st.transactions.append(Transaction(date=date(2026, 4, 1) + timedelta(days=i), description="x",
                                           debit=out, balance=bal, page_no=1 + i // 10))
    if shift_page is not None:  # each entry on the page read with the next one's amount; the first's lost
        rows = [t for t in st.transactions if t.page_no == shift_page]
        for a, b in zip(rows, rows[1:]):
            a.debit = b.debit
        rows[-1].debit = ZERO
    if edited is not None:
        st.transactions[edited].debit += D(50)
    return st


def test_a_page_of_amounts_one_entry_off_is_put_back():
    st = statement(shift_page=2)
    assert len(verify(st).breaks) >= 9
    assert shift_amounts(st) == 1
    check = verify(st)
    assert [b.index for b in check.breaks] == [10]  # only the first entry, whose amount was lost
    assert st.transactions[11].debit == D(177) and st.unplaced == [2]
    ls = LoadedStatement(statement=st, check=check)
    assert ls.reader_gap and not ls.suspicious  # shown as a page to check, never as edited


def test_an_edited_amount_is_never_moved():
    st = statement(edited=14)
    before = [(t.debit, t.credit) for t in st.transactions]
    assert shift_amounts(st) == 0 and [(t.debit, t.credit) for t in st.transactions] == before
    ls = LoadedStatement(statement=st, check=verify(st))
    assert ls.suspicious


def test_a_statement_that_adds_up_is_left_alone():
    st = statement()
    assert shift_amounts(st) == 0 and verify(st).ok
