"""Amounts printed a little off their row (lower or higher) must still land on the right entry.

Only one real statement does this (BOB, amounts printed lower: see test_layout). These made-up cases
cover the same mistake in other directions, so a new layout that does it is read, not refused.
"""
from datetime import date
from decimal import Decimal

from analyser.model import Statement, Transaction
from analyser.readers.generic import (
    CellLine,
    Lost,
    RawRow,
    ReaderOptions,
    _add_row,
    _groups_by_rules,
    _place_lost_amounts,
)
from analyser.readers.layout import Line, Word
from analyser.verify import verify

D = Decimal


def _ln(top, bottom, text):
    return Line([Word(text, 0, 10, top, bottom)])


# ---------------------------------------------------------------- ruled rows: an amount printed higher

def test_an_amount_printed_higher_across_the_rule_below_it_joins_the_row_below():
    row1 = _ln(100, 110, "01/12/2025 A 5,000.00Cr")
    amount = _ln(118, 128, "1,000.00")  # middle in the dateless strip 115-125, bottom past the rule at 125
    row2 = _ln(126, 136, "02/12/2025 B 4,000.00Cr")
    groups = _groups_by_rules([row1, amount, row2], [row1, row2], [98.0, 115.0, 125.0, 140.0])
    assert [[l.text for l in g] for g in groups] == [[row1.text], [amount.text, row2.text]]


def test_words_that_are_not_amounts_are_not_moved_down():
    row1 = _ln(100, 110, "01/12/2025 A")
    note = _ln(118, 128, "Page 1 of 3")
    row2 = _ln(126, 136, "02/12/2025 B")
    groups = _groups_by_rules([row1, note, row2], [row1, row2], [98.0, 115.0, 125.0, 140.0])
    assert [[l.text for l in g] for g in groups] == [[row1.text], [row2.text]]


# ---------------------------------------------------------------- amounts placed by the balances

def _tx(day, debit="0", credit="0", balance=None, page=1):
    return Transaction(date=date(2026, 1, day), description=f"entry {day}", debit=D(debit), credit=D(credit),
                       balance=None if balance is None else D(balance), page_no=page)


def test_a_lost_amount_goes_to_the_entry_whose_balance_needs_exactly_it():
    st = Statement(bank="x", opening_balance=D("10000"), transactions=[
        _tx(1, debit="1000", balance="9000"),
        _tx(2, balance="6500"),  # its 2,500 withdrawal was printed off the row
        _tx(3, credit="500", balance="7000")])
    lost = [Lost(page_no=1, side="debit", value=D("2500"))]
    _place_lost_amounts(st, lost)
    assert st.transactions[1].debit == D("2500") and not lost
    assert verify(st).ok


def test_a_lost_deposit_is_placed_the_same_way():
    st = Statement(bank="x", opening_balance=D("10000"), transactions=[_tx(1, balance="12000")])
    lost = [Lost(page_no=1, side="credit", value=D("2000"))]
    _place_lost_amounts(st, lost)
    assert st.transactions[0].credit == D("2000") and verify(st).ok


def test_a_lost_amount_is_never_forced_where_it_does_not_fit():
    st = Statement(bank="x", opening_balance=D("10000"), transactions=[_tx(1, balance="7500")])
    wrong_value = [Lost(1, "debit", D("2000"))]
    wrong_side = [Lost(1, "credit", D("2500"))]
    other_page = [Lost(2, "debit", D("2500"))]
    for lost in (wrong_value, wrong_side, other_page):
        _place_lost_amounts(st, lost)
        assert st.transactions[0].debit == 0 and st.transactions[0].credit == 0 and len(lost) == 1


def test_a_lost_amount_two_entries_could_take_goes_to_neither():
    st = Statement(bank="x", opening_balance=D("10000"), transactions=[
        _tx(1, balance="9000"), _tx(2, balance="8000")])  # each needs a 1,000 withdrawal; only one is lost
    lost = [Lost(1, "debit", D("1000"))]
    _place_lost_amounts(st, lost)
    assert all(t.debit == 0 for t in st.transactions) and len(lost) == 1


def test_an_entry_that_already_has_an_amount_is_left_alone():
    st = Statement(bank="x", opening_balance=D("10000"), transactions=[_tx(1, debit="100", balance="7500")])
    lost = [Lost(1, "debit", D("2400"))]
    _place_lost_amounts(st, lost)
    assert st.transactions[0].debit == D("100") and len(lost) == 1


def test_the_no_amount_warning_goes_once_the_amount_is_found():
    st = Statement(bank="x", opening_balance=D("10000"), transactions=[_tx(1, balance="7500")])
    st.warnings.append("page 1: row with no amount on 2026-01-01: 'entry 1'")
    _place_lost_amounts(st, [Lost(1, "debit", D("2500"))])
    assert not st.warnings


# ---------------------------------------------------------------- unruled rows: an amount printed higher

def _row(cells, top=100.0):
    bounds = {f: (0.0, 100.0) for f in cells}
    return RawRow(cells=cells, bounds=bounds, page_no=1, top=top)


def test_two_amounts_stacked_in_one_cell_keep_the_one_on_the_date_line():
    # Without ruled lines, the next entry's amount printed higher lands in this entry's cell
    st, lost = Statement(bank="x"), []
    row = _row({"date": [CellLine("01/01/2026", 0, 10, top=100)],
                "description": [CellLine("entry", 0, 10, top=100)],
                "debit": [CellLine("1,000.00", 0, 10, top=101), CellLine("2,500.00", 0, 10, top=109)],
                "credit": [],
                "balance": [CellLine("9,000.00", 0, 10, top=100)]})
    _add_row(st, row, ReaderOptions(), lost)
    assert st.transactions[0].debit == D("1000")
    assert lost == [Lost(1, "debit", D("2500"))]


def test_a_cell_that_is_one_amount_over_two_lines_is_not_split():
    st, lost = Statement(bank="x"), []
    row = _row({"date": [CellLine("01/01/2026", 0, 10, top=100)],
                "debit": [CellLine("1,000", 0, 10, top=100), CellLine(".00", 0, 10, top=108)],
                "credit": [], "balance": [CellLine("9,000.00", 0, 10, top=100)]})
    _add_row(st, row, ReaderOptions(), lost)
    assert not lost


# ---------------------------------------------------------------- a date cut by a page break

def test_a_date_cut_by_a_page_break_takes_its_year_from_the_value_date():
    # Federal: "01-NOV-" / "2026" over two lines; the page ended between them
    st = Statement(bank="x")
    row = _row({"date": [CellLine("01-NOV-", 0, 10, top=790)],
                "value_date": [CellLine("01-NOV-26", 0, 10, top=790)],
                "description": [CellLine("UPIOUT/1/x/", 0, 10, top=790)],
                "debit": [CellLine("500", 0, 10, top=790)], "credit": [],
                "balance": [CellLine("3089.83", 0, 10, top=790)]})
    _add_row(st, row, ReaderOptions())
    assert [t.date for t in st.transactions] == [date(2026, 11, 1)] and st.transactions[0].debit == D("500")
    assert not st.warnings


def test_a_cut_date_at_the_turn_of_the_year_gets_the_right_year():
    st = Statement(bank="x")
    row = _row({"date": [CellLine("31-DEC-", 0, 10)], "value_date": [CellLine("01-JAN-27", 0, 10)],
                "debit": [CellLine("1.00", 0, 10)], "credit": [], "balance": [CellLine("9.00", 0, 10)]})
    _add_row(st, row, ReaderOptions())
    assert st.transactions[0].date == date(2026, 12, 31)


def test_a_cut_date_without_a_value_date_is_still_skipped():
    st = Statement(bank="x")
    row = _row({"date": [CellLine("01-NOV-", 0, 10)], "debit": [CellLine("1.00", 0, 10)], "credit": [],
                "balance": [CellLine("9.00", 0, 10)]})
    _add_row(st, row, ReaderOptions())
    assert not st.transactions and "skipped" in st.warnings[0]
