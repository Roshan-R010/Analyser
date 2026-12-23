"""The opening balance, wherever a bank prints it. The entries prove what the account started with; the
printed figure is checked against that, never the other way round."""
from __future__ import annotations

import re
from decimal import Decimal as D

import pytest
from opening_cases import CASES, HOLDER, KNOWN, NEW, TOWN, html, make_excel
from test_new_bank import FakeClaude
from test_new_bank_files import make_pdf

from analyser import service
from analyser.analysis import analyse
from analyser.layout_ai import LayoutReader
from analyser.opening import hide_opening, opening_text
from analyser.report.message import report_message

pytest.importorskip("playwright")


@pytest.fixture(scope="module")
def pdfs(tmp_path_factory):
    d = tmp_path_factory.mktemp("opening")
    return {(c.name, bank): make_pdf(d / f"{i}_{k}.pdf", html(c, bank))
            for i, c in enumerate(CASES) for k, bank in enumerate((KNOWN, NEW))}


def pointing_at(path, amount: str) -> FakeClaude:
    """Claude pointing at the last place on the pages where `amount` is printed ("" = nowhere)."""
    places = []
    for n, line in enumerate(opening_text(path).splitlines(), 1):
        for x, text in re.findall(r"\[x=(\d+)\] ([^\[]*)", line):
            if amount and amount in text:
                places = [{"line": n, "cell": int(x)}]
    return FakeClaude({"places": places})


STATUS = {"ok": service.OK, "claude": service.CHECK, "check": service.CHECK, "suspicious": service.SUSPICIOUS}


@pytest.mark.parametrize("bank", [KNOWN, NEW], ids=["known bank", "new bank"])
@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
def test_every_place_without_claude(pdfs, case, bank):
    out = service.read_file(pdfs[case.name, bank])
    if bank == NEW and case.want == "suspicious":  # a layout we don't know is never called suspicious
        assert out.status in (service.REJECTED, service.CHECK)
        return
    assert out.status == STATUS[case.want], out.message
    assert len(out.loaded.statement.transactions) == 8


@pytest.mark.parametrize("bank", [KNOWN, NEW], ids=["known bank", "new bank"])
@pytest.mark.parametrize("case", [c for c in CASES if c.want == "claude"], ids=lambda c: c.name)
def test_claude_points_and_our_reader_reads(pdfs, case, bank):
    path = pdfs[case.name, bank]
    claude = pointing_at(path, case.real)
    out = service.read_file(path, layout_reader=LayoutReader(claude))
    assert out.status == service.OK and out.loaded.statement.printed_opening == D(case.real.replace(",", ""))
    assert out.loaded.statement.opening_balance == D("40000")  # always the one the entries prove
    assert len(claude.requests) == 1


def test_the_place_already_tried_is_told_and_a_later_guess_counts(pdfs):
    path = pdfs["another figure above, real one on the last page", KNOWN]
    right = pointing_at(path, "40,000.00").reply["places"]
    wrong = pointing_at(path, "29,000.00").reply["places"]
    claude = FakeClaude({"places": wrong + right})
    assert service.read_file(path, layout_reader=LayoutReader(claude)).status == service.OK
    line = next(n for n, text in enumerate(opening_text(path).splitlines(), 1) if "Opening Balance" in text)
    assert claude.requests[0]["messages"][0]["content"].split("Already tried: ")[1].startswith(f"line {line} cell ")


def test_an_excel_file_too(tmp_path):
    path = make_excel(tmp_path / "s.xlsx")
    assert service.read_file(path).status == service.CHECK
    claude = pointing_at(path, "40,000.00")
    out = service.read_file(path, layout_reader=LayoutReader(claude))
    assert out.status == service.OK and out.loaded.statement.printed_opening == D("40000")
    sent = claude.requests[0]["messages"][0]["content"]
    assert "SIVAKUMAR" not in sent and "RAMESH" not in sent and "40,000" not in sent


def test_a_row_the_reader_skipped_is_never_called_adding_up(pdfs):
    out = service.read_file(pdfs["matches nothing, above the table", KNOWN])
    assert "all of them add up" in out.message
    out.loaded.statement.warnings.append("page 1: unreadable amount on 2026-02-26: debit 'x' credit ''")
    again = service._opening_to_check(pdfs["matches nothing, above the table", KNOWN], out.loaded)
    assert "add up" not in again.message and "Check page 1 by hand" in again.message
    assert "Every other balance" not in analyse([out.loaded]).to_check[0]["rest"]


def test_claude_is_not_asked_when_the_opening_is_fine(pdfs):
    for case in CASES:
        if case.want in ("ok",):
            claude = pointing_at(pdfs[case.name, KNOWN], "40,000.00")
            assert service.read_file(pdfs[case.name, KNOWN], layout_reader=LayoutReader(claude)).status == service.OK
            assert claude.requests == []


@pytest.mark.parametrize("amount", ["41,234.00", "29,000.00", ""])
def test_a_place_that_does_not_match_the_entries_changes_nothing(pdfs, amount):
    path = pdfs["matches nothing, above the table", KNOWN]
    out = service.read_file(path, layout_reader=LayoutReader(pointing_at(path, amount)))
    assert out.status == service.CHECK and out.loaded.statement.printed_opening == D("41234")


def test_claude_cannot_clear_a_suspicious_statement(pdfs):
    for name in ("matches nothing and an entry is off", "matches nothing and a total is off"):
        path = pdfs[name, KNOWN]
        out = service.read_file(path, layout_reader=LayoutReader(pointing_at(path, "40,000.00")))
        assert out.status == service.SUSPICIOUS


def test_the_closing_balance_is_never_taken_for_a_first_day_opening(tmp_path):
    """All entries on one day: the closing balance is a first-day balance too, and proves nothing."""
    from opening_cases import ENTRIES, Case
    case = Case("one day", "check", head="<p>Opening Balance: 41,234.00</p>", entries=ENTRIES[:3],
                foot="<p>Balance now: 33,500.00</p>")
    path = make_pdf(tmp_path / "day.pdf", html(case, KNOWN))
    out = service.read_file(path, layout_reader=LayoutReader(pointing_at(path, "33,500.00")))
    assert out.status == service.CHECK and out.loaded.statement.printed_opening == D("41234")


def test_a_failing_claude_leaves_the_check(pdfs):
    path = pdfs["summary box, closing figure first", KNOWN]
    for claude in (FakeClaude(error=RuntimeError("no credit")), FakeClaude("not json"), FakeClaude({"places": [{"line": 999, "cell": 1}]}),
                   FakeClaude({"places": "none"})):
        assert service.read_file(path, layout_reader=LayoutReader(claude)).status == service.CHECK


def test_nothing_private_is_sent(pdfs):
    for (name, _), path in pdfs.items():
        hidden = hide_opening(opening_text(path))
        assert not re.search(r"[0-8]", re.sub(r"\[x=\d+\]|\d\d/\d\d/\d{4}", "", hidden)), name
        for word in [*HOLDER.split(), *TOWN.split()[:1], "Katpadi", "RAMESH", "KUMAR", "MEENA", "VELAN", "SUPPLIER"]:
            assert word.lower() not in hidden.lower(), (name, word)
    # what Claude does need is still there
    shown = hide_opening(opening_text(pdfs["another figure above, real one on the last page", KNOWN]))
    assert "Balance brought forward" in shown and "99,999.99" in shown


def test_the_report_and_message_say_check_and_never_suspicious(pdfs):
    out = service.read_file(pdfs["matches nothing, above the table", KNOWN])
    assert "opening balance" in out.message and "suspicious" not in out.message.lower()
    r = analyse([out.loaded])
    text = report_message(r)
    assert ("The entries start from ₹40,000, but the opening balance says ₹41,234.\n"
            "Please check the opening balance with the original statement.") in text
    assert r.suspicious == [] and "SUSPICIOUS" not in text
    from analyser.report.render import render_html
    page = render_html(r)
    assert "Check the opening balance" in page and "₹41,234" in page and "Suspicious" not in page
    assert ">Verified<" not in page and ">To check<" in page  # the Statements table agrees with the box
