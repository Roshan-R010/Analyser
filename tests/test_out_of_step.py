"""A run of balances read one entry late or early is our reader's slip (a balance printed nearer the next
row than its own), never a sign the statement was edited. One changed balance still is."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal as D

from analyser.engine import LoadedStatement, balances_out_of_step
from analyser.model import Statement, Transaction
from analyser.verify import verify


def statement(shift_from: int | None = None, shift_to: int | None = None, edited: int | None = None) -> LoadedStatement:
    st = Statement(bank="bob", opening_balance=D(10000))
    bal, rows = D(10000), []
    for i in range(40):
        bal += D(50 + i) if i % 3 else -D(20 + i)
        rows.append(bal)
    shown = list(rows)
    if shift_from is not None:  # each balance on the run read one entry early: entry i shows entry i+1's
        for i in range(shift_from, shift_to):
            shown[i] = rows[i + 1]
    if edited is not None:
        shown[edited] += D(500)
    prev = D(10000)
    for i, b in enumerate(rows):
        amount = b - prev
        prev = b
        st.transactions.append(Transaction(date=date(2026, 3, 1) + timedelta(days=i), description="x",
                                           debit=max(-amount, D(0)), credit=max(amount, D(0)), balance=shown[i],
                                           page_no=1 + i // 20))
    return LoadedStatement(statement=st, check=verify(st))


def test_balances_one_entry_out_of_step_are_our_gap_not_suspicious():
    ls = statement(shift_from=24, shift_to=29)
    assert not ls.check.ok and balances_out_of_step(ls.statement, ls.check) == {2}
    assert ls.reader_gap and not ls.suspicious


def test_one_changed_balance_is_still_suspicious():
    ls = statement(edited=25)
    assert not ls.check.ok and balances_out_of_step(ls.statement, ls.check) == set()
    assert ls.suspicious and not ls.reader_gap


def test_a_statement_that_adds_up_has_nothing_out_of_step():
    ls = statement()
    assert ls.check.ok and balances_out_of_step(ls.statement, ls.check) == set()


def test_page_one_says_check_page_not_verified_when_entries_could_not_be_matched():
    from analyser.analysis import analyse
    from analyser.report.render import render_html
    ls = statement(shift_from=24, shift_to=29)
    assert ls.reader_gap
    html = render_html(analyse([ls]))
    box = html.split('<div class="verdict warn">')[1].split("</div>\n</div>")[0]
    assert "Check page 2" in box and "entries are printed in an unusual way" in box
    assert "Verified" not in html.split('<div class="stats">')[0]
    assert "Suspicious" not in box and "SUSPICIOUS" not in html
