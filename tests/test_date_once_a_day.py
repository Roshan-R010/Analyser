"""A date printed only on the first entry of each day: the entries under it have that date, until a new one is printed.
And amounts printed without paise where a charge of a few paise shows as "0"."""
from __future__ import annotations

from datetime import date
from decimal import Decimal as D

import pytest
from hard_statement import build
from test_hard_statement import read, right

from analyser import service
from analyser.engine import second_options
from analyser.model import Statement, Transaction
from analyser.readers.generic import ReaderOptions, fill_rounded
from analyser.verify import verify


@pytest.mark.parametrize("ditto", ["", '"', "-", "-do-"])
@pytest.mark.parametrize("cut", [True, False])
def test_entries_without_a_date_take_the_last_one(tmp_path, cut, ditto):
    out, tx = read(tmp_path, cut=cut, date_once=True, ditto=ditto)
    assert out.status == service.OK and right(tx), out.message


@pytest.mark.parametrize("how", [{"decimals": 1}, {"decimals": 0}, {"sign": "-"}, {"carried": True},
                                 {"cut": False, "carried": True}, {"decimals": 1, "carried": True, "sign": "-"}])
def test_together_with_other_problems(tmp_path, how):
    out, tx = read(tmp_path, date_once=True, **how)
    assert out.status == service.OK and right(tx, how.get("decimals", 2)), out.message
    assert not any("forward" in t.description.lower() for t in tx)


def test_a_statement_with_every_date_is_not_read_this_way(tmp_path):
    out, _ = read(tmp_path)
    assert not out.loaded.reader_options.date_once_a_day


def test_it_is_tried_alone_so_a_suspicious_statement_does_not_take_twice_as_long():
    tried = [opt for _, opt in second_options(ReaderOptions())]
    assert sum(o.date_once_a_day for o in tried) == 1 and len(tried) == 16


def test_an_entry_before_any_date_is_reported_not_dropped():
    from analyser.readers.generic import _dates_carried_down
    from analyser.readers.layout import PageGeometry, Word, find_table, group_lines
    words = [Word(t, x, x + 40, 10, 18) for t, x in (("Date", 10), ("Narration", 100), ("Debit", 200), ("Credit", 300), ("Balance", 400))]
    words += [Word(t, x, x + 40, 30, 38) for t, x in (("UPI", 100), ("10.00", 200), ("90.00", 400))]
    geo = PageGeometry(words, group_lines(words), [], [], 500, 800, {})
    table, warnings = find_table(geo, [], ()), []
    geo, last = _dates_carried_down(geo, table, table.header_bottom, None, 1, warnings)
    assert last is None and len(geo.words) == len(words) and "without a readable date skipped" in warnings[0]


def _page(*lines):
    """(top, [(x, word), ...]) lines under a Date / Narration / Debit / Credit / Balance heading."""
    from analyser.readers.layout import PageGeometry, Word, find_table, group_lines
    head = (10, [(10, "Date"), (100, "Narration"), (300, "Debit"), (400, "Credit"), (500, "Balance")])
    words = [Word(t, x, x + 40, y, y + 8) for y, ws in (head, *lines) for x, t in ws]
    geo = PageGeometry(words, group_lines(words), [], [], 600, 800, {})
    return geo, find_table(geo, [], ())


def _dated(*lines) -> int:
    """How many lines have a date once the dates are carried down."""
    from analyser.readers.generic import _dates_carried_down, _is_anchor
    geo, table = _page(*lines)
    geo, _ = _dates_carried_down(geo, table, table.header_bottom, None, 1, [])
    return sum(_is_anchor(ln.words, table) for ln in geo.lines if ln.top > table.header_bottom)


def test_figures_printed_a_little_under_their_date_are_not_an_entry_of_their_own():
    figures = [(300, "10.00"), (500, "90.00")]
    assert _dated((30, [(10, "01/02/2026"), (100, "UPI")]), (36, figures)) == 1
    assert _dated((30, [(10, "01/02/2026"), (100, "UPI")]), (36, figures), (56, [(100, "NEFT")]), (62, figures)) == 2


def test_an_opening_line_with_only_a_balance_does_not_take_the_next_entrys_figures():
    opening = (30, [(10, "01/02/2026"), (100, "Opening"), (500, "100.00")])
    assert _dated(opening, (50, [(100, "UPI"), (300, "10.00"), (500, "90.00")])) == 2


def test_a_word_like_total_in_a_description_does_not_hide_an_entry():
    first = (30, [(10, "01/02/2026"), (100, "UPI"), (300, "10.00"), (500, "90.00")])
    assert _dated(first, (50, [(100, "UPI"), (150, "TOTAL"), (195, "GAS"), (300, "10.00"), (500, "80.00")])) == 2
    assert _dated(first, (50, [(100, "HDFC"), (145, "BANK"), (190, "LIMITED"), (300, "10.00"), (500, "80.00")])) == 2
    assert _dated(first, (50, [(100, "Total"), (300, "10.00"), (400, "0.00"), (500, "90.00")])) == 1


def test_a_very_long_number_is_no_amount():
    from analyser.readers.parse import parse_amount
    assert parse_amount("1" * 40 + ".00") is None and parse_amount("12,34,567.00") == D("1234567.00")


def _whole_rupees(*real: str) -> Statement:
    balance, tx = D("1000.00"), []
    for i, amount in enumerate(real):
        balance += D(amount)
        shown = abs(D(amount)).quantize(D(1))
        tx.append(Transaction(date(2026, 1, i + 1), "x", credit=shown if D(amount) > 0 else D(0),
                              debit=shown if D(amount) < 0 else D(0), balance=balance))
    return Statement(bank="x", opening_balance=D("1000.00"), transactions=tx)


def test_a_charge_of_a_few_paise_printed_as_nothing():
    real = ("10.24", "-20.48", "30.33", "-0.45", "50.07", "0.32", "-70.18", "80.96")
    st = _whole_rupees(*real)
    fill_rounded(st, ReaderOptions())
    assert verify(st).ok and [t.credit - t.debit for t in st.transactions] == [D(a) for a in real]


def test_a_missing_amount_bigger_than_rounding_still_shows():
    st = _whole_rupees("10.24", "-20.48", "30.33", "40.45", "50.07", "60.32", "-70.18", "80.96")
    st.transactions[3].credit = D(0)
    fill_rounded(st, ReaderOptions())
    assert [b.index for b in verify(st).breaks] == [3]


def test_paise_missing_in_a_statement_that_prints_paise_still_show():
    st = _whole_rupees("10.00", "-20.00", "30.00", "40.00", "50.00", "60.00", "-70.00", "80.00")
    for t in st.transactions[3:]:
        t.balance -= D("0.45")
    st.transactions[3].credit = D(0)
    for t in st.transactions[3:]:
        t.balance -= D("40.00")
    fill_rounded(st, ReaderOptions())
    assert [b.index for b in verify(st).breaks] == [3]


def test_built_statement_leaves_the_dates_out(tmp_path):
    import pdfplumber
    with pdfplumber.open(build(tmp_path / "s.pdf", date_once=True)) as pdf:
        assert pdf.pages[0].extract_text().count("01-02-2026") == 2  # the period, and one entry of four
