"""Step 2c (repair.py): Claude points at the few words our reader put in the wrong place, we move them and
read again. It never changes a number, and a statement whose own numbers don't add up stays as it is."""
from __future__ import annotations

import re
from decimal import Decimal as D

import pytest

from analyser.engine import LoadedStatement
from analyser.layout_ai import LayoutReader
from analyser.readers import generic
from analyser.readers.generic import ReaderOptions, read_statement
from analyser.repair import repair, repairable
from analyser.verify import verify
from tests.test_new_bank import FakeClaude, fake_pdf, page

HEAD = [(40, "Date"), (120, "Narration"), (300, "Withdrawal"), (380, "Deposit"), (460, "Balance")]
N = 40


@pytest.fixture(autouse=True)
def without_placing_lost_amounts(monkeypatch):
    """Our reader already places an amount no entry took by the balances; with that off, the off-column
    amount is the kind of slip 2c is for."""
    monkeypatch.setitem(generic.FIXES, "lost_amounts", False)


def amount(x: D) -> str:
    return f"{x:,.2f}"


def statement(off_column: int | None = None, edited: int | None = None):
    """40 entries; entry `off_column`'s withdrawal printed far left, in the narration; entry `edited`'s
    balance printed 1 rupee off (the bank's own numbers don't add up there)."""
    lines, bal = [HEAD, [(40, "01-11-2026"), (120, "OPENING"), (170, "BALANCE"), (460, amount(D(100000)))]], D(100000)
    for i in range(N):
        out = D(100 + i)
        bal -= out
        shown = bal + (1 if i == edited else 0)
        x = 215 if i == off_column else 300
        lines.append([(40, f"{2 + i % 27:02d}-11-2026"), (120, f"UPI/RAVIKUMAR{i}"), (x, amount(out)), (460, amount(shown))])
    return [page(lines)]


def loaded(geos):
    opt = ReaderOptions()
    st = read_statement(fake_pdf(geos), "x", opt, geometries=geos)
    return LoadedStatement(statement=st, check=verify(st), reader_options=opt)


def words_of(text: str, shape: str) -> list[int]:
    return [int(n) for n, w in re.findall(r"\[w(\d+) \w+\] (\S+)", text) if w == shape]


def run(geos, reply):
    claude = FakeClaude(reply)
    result = repair(None, None, loaded(geos), LayoutReader(claude), geometries=geos, pdf=fake_pdf(geos))
    return result, claude


def test_a_statement_that_mostly_adds_up_is_repairable_one_that_mostly_does_not_is_not():
    one = loaded(statement(off_column=10))
    assert not one.check.ok and repairable(one.statement, one.check)
    assert not repairable(loaded(statement()).statement, loaded(statement()).check)  # adds up already


def test_claudes_move_puts_the_amount_back_and_it_adds_up():
    geos = statement(off_column=10)
    first = FakeClaude({"spots": []})
    repair(None, None, loaded(geos), LayoutReader(first), geometries=geos, pdf=fake_pdf(geos))
    sent = first.requests[0]["messages"][0]["content"]
    # Entry 10's withdrawal 110.00, shown as 999.99 in the narration column
    word = next(int(n) for n, w in re.findall(r"\[w(\d+) description\] (\S+)", sent) if w == "999.99")
    result, _ = run(geos, {"spots": [{"spot": 1, "verdict": "moves", "why": "amount outside its column",
                                      "moves": [{"words": [word], "entry": "E3", "column": "debit"}]}]})
    assert result.loaded.check.ok and len(result.fixed) == 1 and not result.left
    t = result.loaded.statement.transactions[10]
    assert t.debit == D("110.00") and result.loaded.statement.repaired_pages == [1]


def test_nothing_private_reaches_claude():
    geos = statement(off_column=10)
    claude = FakeClaude({"spots": []})
    repair(None, None, loaded(geos), LayoutReader(claude), geometries=geos, pdf=fake_pdf(geos))
    sent = claude.requests[0]["messages"][0]["content"]
    assert "RAVIKUMAR" not in sent and "110.00" not in sent and "99,890.00" not in sent
    assert not re.search(r"[0-8]", re.sub(r"\d\d-11-2026|\bw\d+\b|E\d|Spot \d|page \d", "", sent))
    assert sent.count("E") >= 5  # only the spot: 2 entries either side, not the whole statement
    assert "UPI/RAVIKUMAR0" not in sent and sent.count("-11-2026") < 12


def test_a_move_that_does_not_make_it_add_up_is_not_kept():
    geos = statement(off_column=10)
    before = loaded(geos)
    probe = FakeClaude({"spots": []})
    repair(None, None, before, LayoutReader(probe), geometries=geos, pdf=fake_pdf(geos))
    sent = probe.requests[0]["messages"][0]["content"]
    balance = int(re.findall(r"\[w(\d+) balance\]", sent)[0])
    result, _ = run(geos, {"spots": [{"spot": 1, "verdict": "moves", "why": "guess",
                                      "moves": [{"words": [balance], "entry": "E3", "column": "credit"}]}]})
    assert not result.loaded.check.ok and not result.fixed and result.loaded.check.breaks == before.check.breaks


def test_made_up_words_entries_or_columns_are_refused():
    geos = statement(off_column=10)
    for bad in ({"words": [9999], "entry": "E3", "column": "debit"},
                {"words": [1], "entry": "E99", "column": "debit"},
                {"words": [1], "entry": "E3", "column": "salary"}):
        result, _ = run(geos, {"spots": [{"spot": 1, "verdict": "moves", "why": "", "moves": [bad]}]})
        assert not result.loaded.check.ok and not result.fixed


def test_a_statement_whose_own_numbers_do_not_add_up_is_never_fixed():
    geos = statement(edited=20)
    before = loaded(geos)
    assert repairable(before.statement, before.check)
    probe = FakeClaude({"spots": []})
    repair(None, None, before, LayoutReader(probe), geometries=geos, pdf=fake_pdf(geos))
    sent = probe.requests[0]["messages"][0]["content"]
    # Whatever Claude says to move, no move of printed words makes a wrong balance right
    for column in ("debit", "credit", "balance"):
        for w in [int(n) for n in re.findall(r"\[w(\d+) (?:debit|balance)\]", sent)]:
            result, _ = run(geos, {"spots": [{"spot": 1, "verdict": "moves", "why": "",
                                              "moves": [{"words": [w], "entry": "E3", "column": column}]}]})
            assert not result.loaded.check.ok, (w, column)
    normal, _ = run(geos, {"spots": [{"spot": 1, "verdict": "normal", "why": "looks as printed", "moves": []}]})
    assert not normal.loaded.check.ok and not normal.fixed and len(normal.left) == 1


def test_no_claude_or_a_failed_call_leaves_the_statement_as_read():
    geos = statement(off_column=10)
    before = loaded(geos)
    assert repair(None, None, before, None, geometries=geos, pdf=fake_pdf(geos)).loaded is before
    result = repair(None, None, before, LayoutReader(FakeClaude(error=RuntimeError("no credit"))),
                    geometries=geos, pdf=fake_pdf(geos))
    assert result.loaded is before and result.asked


VD_HEAD = [(40, "Date"), (110, "Value"), (140, "Date"), (190, "Narration"), (300, "Withdrawal"), (380, "Deposit"),
           (460, "Balance")]


def cut_date_statement():
    """Federal, 22 Dec: the last entry of page 1 has its date cut ("01-12-" / "2026" on page 2), so the
    reader drops it and the next entry does not add up."""
    def entry(d, vd, what, out, bal):
        return [(40, d), (110, vd), (190, what), (300, amount(out)), (460, amount(bal))]
    bal = D(100000)
    lines = [VD_HEAD, [(40, "01-11-2026"), (110, "01-11-26"), (190, "OPENING"), (240, "BALANCE"), (460, amount(bal))]]
    for i in range(30):
        bal -= D(100 + i)
        lines.append(entry(f"{2 + i % 27:02d}-11-2026", f"{2 + i % 27:02d}-11-26", f"UPI/RAVI{i}", D(100 + i), bal))
    bal -= D(500)
    lines.append(entry("01-DEC-", "01-12-26", "UPIOUT/SHOP", D(500), bal))  # "01-DEC-" starts an entry
    rest = [VD_HEAD, [(40, "2026")]]
    for i in range(10):
        bal -= D(10 + i)
        rest.append(entry(f"{2 + i:02d}-12-2026", f"{2 + i:02d}-12-26", f"IMPS/KUMAR{i}", D(10 + i), bal))
    return [page(lines), page(rest, top=40)]


def test_an_entry_dropped_at_a_page_break_is_shown_and_put_back(monkeypatch):
    monkeypatch.setitem(generic.FIXES, "page_break_join", False)
    monkeypatch.setitem(generic.FIXES, "date_from_value_date", False)
    geos = cut_date_statement()
    before = loaded(geos)
    assert len(before.statement.transactions) == 40 and not before.check.ok  # the 500 entry dropped
    probe = FakeClaude({"spots": []})
    repair(None, None, before, LayoutReader(probe), geometries=geos, pdf=fake_pdf(geos))
    sent = probe.requests[0]["messages"][0]["content"]
    assert "D1" in sent and "UPIOUT" not in sent and "RAVI" not in sent
    cut = int(re.search(r"\[w(\d+) date\] 99-xxx-", sent).group(1))  # a cut date is hidden like any number
    year = int(re.search(r"\[w(\d+) date\] 9999\b", sent).group(1))
    result, _ = run(geos, {"spots": [{"spot": 1, "verdict": "moves", "why": "date cut by the page break",
                                      "moves": [{"words": [cut, year], "entry": "D1", "column": "date"}]}]})
    assert result.loaded.check.ok and len(result.loaded.statement.transactions) == 41
    assert result.loaded.statement.transactions[30].debit == D("500.00")


def test_a_wrong_first_answer_is_dropped_and_a_right_alternative_kept():
    geos = statement(off_column=10)
    probe = FakeClaude({"spots": []})
    repair(None, None, loaded(geos), LayoutReader(probe), geometries=geos, pdf=fake_pdf(geos))
    sent = probe.requests[0]["messages"][0]["content"]
    word = next(int(n) for n, w in re.findall(r"\[w(\d+) description\] (\S+)", sent) if w == "999.99")
    wrong = [{"words": [word], "entry": "E2", "column": "credit"}]
    right = [{"words": [word], "entry": "E3", "column": "debit"}]
    result, _ = run(geos, {"spots": [{"spot": 1, "verdict": "moves", "why": "", "moves": wrong,
                                      "alternatives": [right]}]})
    assert result.loaded.check.ok and result.loaded.statement.transactions[10].debit == D("110.00")


def test_loose_words_can_make_a_new_entry_only_with_a_date():
    geos = statement(off_column=10)
    bad = {"spots": [{"spot": 1, "verdict": "moves", "why": "", "alternatives": [],
                      "moves": [{"words": [1], "entry": "NEW", "column": "debit"}]}]}  # a new entry needs its date
    result, _ = run(geos, bad)
    assert not result.loaded.check.ok and not result.fixed
