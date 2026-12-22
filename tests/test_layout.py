"""Reader building blocks, tested without any real statement."""
import pytest

from analyser.readers.generic import CellLine, RawRow, _cell, _groups_by_anchor, _groups_by_rules
from analyser.readers.layout import Line, Word, field_for, is_heading_line


@pytest.mark.parametrize("heading,field", [
    ("Txn Date", "date"), ("Transaction date", "date"), ("DATE", "date"), ("Tran Dt", "date"),
    ("Value Date", "value_date"), ("Value Dt", "value_date"),
    ("Particulars", "description"), ("NARRATION", "description"), ("Description", "description"),
    ("Transaction Details", "description"), ("Remarks", "description"),
    ("Withdrawal (Dr)", "debit"), ("DEBIT", "debit"), ("Withdrawal Amt.", "debit"), ("Withdrawals", "debit"),
    ("Deposit (Cr)", "credit"), ("CREDIT", "credit"), ("Deposit Amt.", "credit"), ("Deposits", "credit"),
    ("Available Balance", "balance"), ("Closing Balance", "balance"), ("BALANCE", "balance"),
    ("Ref. No.", "ref_no"), ("Chq./Ref.No.", "ref_no"), ("Transaction ID", "ref_no"),
    ("CHQ NO", "cheque_no"), ("Cheque No", "cheque_no"), ("Instrument No", "cheque_no"),
    ("Amount", "amount"), ("Dr/Cr", "drcr"), ("Type", "drcr"),
    ("S.no", "other"), ("COD", "code"), ("Init. Br", "other"),
])
def test_heading_names(heading, field):
    assert field_for(heading) == field


def test_profile_can_add_heading_names():
    assert field_for("Txn Particulars Info", [("txn particulars info", "description")]) == "description"
    assert field_for("Mode") == "other"
    assert field_for("Mode", [("^mode$", "ref_no")]) == "ref_no"


def test_heading_line():
    assert is_heading_line("Txn Date Value Date Particulars Ref. No. Debit Credit Balance")
    assert is_heading_line("DATE CHQ NO NARRATION COD DEBIT CREDIT BALANCE")
    assert not is_heading_line("Statement for the period from 01/07/2026 to 11/11/2026")


def _line(top, text):
    return Line([Word(text, 0, 10, top, top + 8)])


def test_rows_by_anchor_stop_at_footer():
    lines = [_line(10, "01-JUL-2026 A"), _line(20, "wrapped"), _line(30, "02-JUL-2026 B"),
             _line(40, "Generated on : 21 Nov"), _line(50, "junk")]
    groups = _groups_by_anchor(lines, [lines[0], lines[2]])
    assert [[l.text for l in g] for g in groups] == [["01-JUL-2026 A", "wrapped"], ["02-JUL-2026 B"]]


def test_rows_by_rules_ref_above_date():
    # KVB style: reference number above the date, time below, all inside one ruled band
    lines = [_line(128, "ref1"), _line(133, "02-OCT-2026"), _line(142, "03:58"),
             _line(158, "ref2"), _line(163, "02-OCT-2026"), _line(172, "07:29")]
    groups = _groups_by_rules(lines, [lines[1], lines[4]], [126.0, 156.0, 186.0])
    assert [[l.text for l in g] for g in groups] == [["ref1", "02-OCT-2026", "03:58"], ["ref2", "02-OCT-2026", "07:29"]]


def test_rules_rejected_when_two_transactions_share_a_band():
    lines = [_line(10, "01-JUL-2026"), _line(20, "02-JUL-2026")]
    assert _groups_by_rules(lines, lines, [0.0, 100.0]) is None


def test_auto_join_cut_words():
    row = RawRow(cells={"description": [
        # Real lines from an ICICI statement
        CellLine("MMT/IMPS/6", 296.3, 343.4),  # reaches the edge: word was cut
        CellLine("001122334", 296.3, 339.5),  # also cut
        CellLine("45/Raghave", 296.3, 344.2),  # cut
        CellLine("ndra", 296.3, 312.0),  # short line: ended at a real space
        CellLine("TRADERS", 296.3, 330.0),
    ]}, bounds={"description": (286.3, 353.5)}, page_no=1, top=0)
    assert _cell(row, "description", "auto") == "MMT/IMPS/600112233445/Raghavendra TRADERS"
    assert _cell(row, "description", " ") == "MMT/IMPS/6 001122334 45/Raghave ndra TRADERS"


def test_profile_printed_totals_and_balances():
    import re as _re
    from analyser.readers.generic import CLOSING_PRINTED, OPENING_PRINTED, ReaderOptions
    opts = ReaderOptions.from_profile({"totals": {"pattern": r"TRANSACTION\s+TOTAL\s+(?P<debit>[\d,]+\.\d{2})\s+(?P<credit>[\d,]+\.\d{2})"}})
    m = _re.search(opts.totals_pattern, "TRANSACTION TOTAL 1279.42 1216.00", _re.I)
    assert (m.group("debit"), m.group("credit")) == ("1279.42", "1216.00")
    assert OPENING_PRINTED.search("OPENING BALANCE 128541.23").group(1) == "128541.23"
    assert CLOSING_PRINTED.search("Closing Balance : 65,191.81 Dr").groups() == ("65,191.81", "Dr")
    assert CLOSING_PRINTED.search("The closing balance as shown includes funds under clearing") is None


def test_printed_cheque_return_table():
    from analyser.readers.generic import read_returns_table
    text = ("CLOSING BALANCE 1000.00\nCheque Return Details\n"
            "Transactin Type Chq No Chq Amount Return Date Reason for Return\n"
            "INWARD CLG 100001 62500 12-08-2026 Funds insufficient\n"
            "OUTWARD CLG 200002 1500.50 14-08-2026 Signature differs\n"
            "Legends :\nsome notice text")
    rows = read_returns_table(text)
    assert [(r.cheque_no, str(r.amount), r.date.day, r.inward) for r in rows] == [
        ("100001", "62500.00", 12, True), ("200002", "1500.50", 14, False)]
    assert rows[0].reason == "Funds insufficient"
    assert read_returns_table("no such table here") == []


def _w(text, x0, x1, top):
    return Word(text, x0, x1, top, top + 8)


def _geometry(v_rules=()):
    from analyser.readers.layout import PageGeometry, group_lines
    main = [_w("Sr", 14, 26, 100), _w("Date", 62, 77, 100), _w("Particulars", 163, 199, 100), _w("Debit", 340, 357, 100),
            _w("Credit", 394, 415, 100), _w("Balance", 462, 487, 100)]
    above = [_w("Cheque", 280, 305, 95)]  # the heading of the blank-looking column, split over the lines around it
    below = [_w("/Reference", 270, 304, 106), _w("No", 306, 315, 106)]
    words = main + above + below
    return PageGeometry(words=words, lines=group_lines(words), h_rules=[], v_rules=list(v_rules), width=600)


def test_a_column_headed_on_the_lines_around_the_main_heading_is_found():
    """BOM: "Cheque" sits above and "/Reference No" below the heading row, nothing on the row itself."""
    from analyser.readers.layout import find_table
    for rules in ((), [(x, 90, 120) for x in (12, 60, 160, 265, 322, 378, 434, 517)]):  # with and without ruled columns
        table = find_table(_geometry(rules))
        assert table is not None
        fields = [c.field for c in table.columns]
        assert "ref_no" in fields and fields.index("ref_no") == fields.index("debit") - 1, (rules, fields)


def test_page_workers_start_fresh_not_forked(monkeypatch):
    """A forked copy of the multi-threaded bot can freeze on a lock held by another thread (seen on the
    Linux server with a 200-page Kotak statement): the workers must start as new processes."""
    from analyser.readers import parallel
    seen = {}

    class Pool:
        def __init__(self, max_workers=None, mp_context=None):
            seen["method"] = mp_context.get_start_method() if mp_context else "platform default"
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def map(self, fn, jobs):
            return [[] for _ in jobs]

    monkeypatch.setattr(parallel, "ProcessPoolExecutor", Pool)
    monkeypatch.setattr(parallel.os, "cpu_count", lambda: 2)
    parallel.page_geometries("x.pdf", None, 200)
    assert seen["method"] == "spawn"


def test_a_page_lets_go_of_its_letters_once_read():
    """pdfplumber keeps every letter of every page it has read until the file is closed: a 200-page Kotak
    statement took 1.9 GB and the 2 GB server killed the bot. A page is closed as soon as it is read."""
    from analyser.readers.layout import page_geometry
    closed = []

    class Page:
        width, height, edges = 600, 800, []
        def extract_words(self, **k):
            return [{"text": "Balance", "x0": 1, "x1": 2, "top": 3, "bottom": 4}]
        def close(self):
            closed.append(True)

    geo = page_geometry(Page())
    assert closed and geo.words[0].text == "Balance"


def _line_h(top, bottom, text):
    return Line([Word(text, 0, 10, top, bottom)])


def test_an_amount_straddling_a_rule_inside_its_row_stays_with_the_row():
    # BOB (TRAN DATE / NARRATION layout): withdrawals print ~6 points below their row's date and balance,
    # and some rows have an extra rule part-way down. The amount starts above that rule; its middle is
    # below it, in a strip that has no date of its own. It belongs to the row above, not nowhere.
    date1 = _line_h(526.7, 537.1, "01/12/2025 RTGS 45,48,652.65Cr")
    amount = _line_h(532.3, 542.3, "10,00,000.00")
    date2 = _line_h(555.7, 566.1, "01/12/2025 RTGS 55,48,652.65Cr")
    groups = _groups_by_rules([date1, amount, date2], [date1, date2], [526.0, 536.7, 542.5, 555.0, 581.9])
    assert [[l.text for l in g] for g in groups] == [[date1.text, amount.text], [date2.text]]


def test_a_line_wholly_inside_a_dateless_band_is_still_left_out():
    date1 = _line_h(100, 110, "01/12/2025 A")
    footer = _line_h(125, 133, "Page 1 of 24")  # starts below the rule: not part of the row above
    date2 = _line_h(150, 160, "02/12/2025 B")
    groups = _groups_by_rules([date1, footer, date2], [date1, date2], [98.0, 120.0, 140.0, 148.0, 170.0])
    assert [[l.text for l in g] for g in groups] == [[date1.text], [date2.text]]
