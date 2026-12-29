"""A statement that does not add up is read again with the other methods we have, before it is judged."""
from datetime import date
from decimal import Decimal as D

from analyser.engine import LoadedStatement, second_reading
from analyser.model import Statement, Transaction
from analyser.readers.generic import ReaderOptions
from analyser.verify import verify


def _st(*rows, warnings=(), closing=None):
    """A statement opening at 1000 from (credit, printed balance) rows."""
    st = Statement(bank="x", opening_balance=D("1000"), statement_no=1, warnings=list(warnings),
                   printed_closing=D(closing) if closing else None)
    st.transactions = [Transaction(date=date(2026, 1, 1), description="x", credit=D(c), balance=D(b))
                       for c, b in rows]
    return st


BROKEN = _st(("10", "1010"), ("10", "1500"))
GOOD = _st(("10", "1010"), ("490", "1500"))


def _reader(when, good=GOOD, tried=None):
    def read(options):
        if tried is not None:
            tried.append(options)
        return good if when(options) else BROKEN
    return read


def test_a_method_that_makes_it_add_up_is_used_and_named():
    st, check, how = second_reading(BROKEN, ReaderOptions(), _reader(lambda o: o.use_text_flow))
    assert st is GOOD and check.ok and how == "overlapping text kept apart"


def test_methods_are_also_tried_together():
    _, _, how = second_reading(BROKEN, ReaderOptions(), _reader(lambda o: o.use_text_flow and o.description_spills))
    assert how == "overlapping text kept apart, spilled text put back"


def test_a_changed_amount_stays_broken_whatever_is_tried():
    tried = []
    assert second_reading(BROKEN, ReaderOptions(), _reader(lambda o: False, tried=tried)) is None
    assert len(tried) == 16 and len({(o.use_text_flow, o.description_spills, o.y_tolerance, o.skip_marker_lines, o.date_once_a_day)
                                     for o in tried}) == 16  # 4 methods: each alone, then every mix; then the date carried down, alone


def test_methods_already_in_use_are_not_repeated():
    tried = []
    second_reading(BROKEN, ReaderOptions(use_text_flow=True), _reader(lambda o: False, tried=tried))
    assert len(tried) == 8 and all(o.use_text_flow for o in tried)


def test_it_cannot_pass_by_losing_entries():
    fewer = _st(("10", "1010"))
    assert verify(fewer).ok
    assert second_reading(BROKEN, ReaderOptions(), _reader(lambda o: True, good=fewer)) is None


def test_it_cannot_pass_with_a_row_skipped():
    skipped = _st(("10", "1010"), ("490", "1500"), warnings=["page 2: unreadable amount on 2026-01-01: debit 'IA'"])
    assert second_reading(BROKEN, ReaderOptions(), _reader(lambda o: True, good=skipped)) is None


def test_it_cannot_pass_by_no_longer_reading_the_printed_figures():
    first = _st(("10", "1010"), ("10", "1500"), closing="1500")
    assert second_reading(first, ReaderOptions(), _reader(lambda o: True)) is None


def test_a_method_that_crashes_is_passed_over():
    def read(options):
        if not options.description_spills:
            raise ValueError("cannot read it this way")
        return GOOD
    assert second_reading(BROKEN, ReaderOptions(), read)[2] == "spilled text put back"


def test_the_report_and_the_chat_say_a_second_method_was_used(monkeypatch, tmp_path):
    from analyser import service
    from analyser.analysis import analyse
    from analyser.report.render import render_html
    st = _st(("10", "1010"))
    st.account_holder, st.period_from, st.period_to = "T", date(2026, 1, 1), date(2026, 1, 1)
    ls = LoadedStatement(statement=st, check=verify(st), file_name="x.pdf", second_reading="spilled text put back")
    assert "second reading method (spilled text put back)" in render_html(analyse([ls]))
    monkeypatch.setattr(service, "load_statement", lambda *a, **k: ls)
    out = service.read_file(tmp_path / "x.pdf")
    assert out.status == service.OK and "second reading method" in out.message
