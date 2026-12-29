"""Whole files from banks we have no profile for, through service.read_file: the free pool first,
Claude (faked) only when that fails, and today's refusal when both fail."""
from __future__ import annotations

from pathlib import Path

import pytest
from test_new_bank import FakeClaude, answer

from analyser import service
from analyser.layout_ai import LayoutReader
from analyser.new_layout import CLAUDE_NOTE, POOL_NOTE

ROWS = [("01/02/2026", "OPENING BALANCE", "", "", "10,000.00"),
        ("03/02/2026", "UPI/CR/1111/RAMESH", "", "2,500.00", "12,500.00"),
        ("05/02/2026", "NEFT-SUPPLIER ONE", "4,000.00", "", "8,500.00"),
        ("09/02/2026", "CASH DEPOSIT", "", "1,500.00", "10,000.00"),
        ("14/02/2026", "ATM WDL 22", "1,000.00", "", "9,000.00"),
        ("20/02/2026", "IMPS/P2A/3333/KUMAR", "", "750.00", "9,750.00")]


def statement_html(headings: list[str], bank_line: str, holder_line: str) -> str:
    head = "".join(f"<th>{h}</th>" for h in headings)
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>" for row in ROWS)
    return f"""<html><body style="font: 10px Arial">
<p>{bank_line}</p><p>{holder_line}</p><p>A/c No: 123456789012</p>
<p>Statement period: 01/02/2026 to 28/02/2026</p>
<table style="border-collapse: collapse; width: 100%"><tr>{head}</tr>{body}</table>
<p>End of statement</p></body></html>"""


def make_pdf(path: Path, html: str) -> Path:
    from analyser.report.render import print_pdf
    print_pdf(html, path)
    return path


@pytest.fixture(scope="module")
def files(tmp_path_factory) -> dict[str, Path]:
    pytest.importorskip("playwright")
    d = tmp_path_factory.mktemp("newbank")
    usual = ["Date", "Particulars", "Withdrawals", "Deposits", "Balance"]
    odd = ["Tran Dt", "Narrative", "Paid Out", "Paid In", "Running Total"]
    karnataka = "Karnataka Bank Ltd, IFSC KARB0000123"
    return {
        "usual": make_pdf(d / "usual.pdf", statement_html(usual, karnataka, "Customer Name: RAMESH TRADERS")),
        "no_name_label": make_pdf(d / "nolabel.pdf", statement_html(usual, karnataka, "RAMESH TRADERS")),
        "odd": make_pdf(d / "odd.pdf", statement_html(odd, "Odd Co-op Bank, IFSC ODDB0000123",
                                                      "Customer Name: RAMESH TRADERS")),
        "odd_known_ifsc": make_pdf(d / "odd_karb.pdf", statement_html(odd, karnataka, "Customer Name: RAMESH TRADERS")),
    }


def test_a_pdf_with_columns_of_any_name_reaches_claude(tmp_path):
    pytest.importorskip("playwright")
    head = ["Day", "Story", "Taken", "Given", "Left"]
    pdf = make_pdf(tmp_path / "any.pdf", statement_html(head, "Odd Bank", "SIVAKUMAR ARUMUGAM"))
    fields = ("date", "description", "debit", "credit", "balance")
    claude = FakeClaude(answer(columns=[{"heading": h, "field": f} for h, f in zip(head, fields)]))
    out = service.read_file(pdf, layout_reader=LayoutReader(claude))
    sent = claude.requests[0]["messages"][0]["content"]
    assert all(h in sent for h in head) and "SIVAKUMAR" not in sent and "RAMESH" not in sent
    assert out.status == service.OK and len(out.loaded.statement.transactions) == 5


ODD_ANSWER = answer(bank_name="Odd Co-op Bank", period_from="01/02/2026", period_to="28/02/2026")


def pointer_to(path: Path, name: str) -> dict:
    """Where the name is on page 1, as Claude would point at it: its line and cell."""
    import re

    from analyser.new_layout import first_page_text
    for n, line in enumerate(first_page_text(path).splitlines(), 1):
        for x, text in re.findall(r"\[x=(\d+)\] ([^\[]*)", line):
            if name in text:
                return {"holder_line": n, "holder_cells": [int(x)]}
    raise AssertionError(f"{name} not on page 1")


def test_a_new_bank_with_usual_headings_reads_free(files):
    claude = FakeClaude(ODD_ANSWER)
    out = service.read_file(files["usual"], layout_reader=LayoutReader(claude))
    assert out.status == service.OK and out.loaded.new_layout.startswith("pool:")
    assert POOL_NOTE in out.message and "KARNATAKA BANK" in out.message
    assert out.loaded.statement.account_holder == "RAMESH TRADERS"
    assert claude.requests == []  # free: Claude was not asked


def test_a_free_reading_without_a_name_asks_claude_for_the_name_only(files):
    claude = FakeClaude(answer(bank_name="Karnataka Bank", **pointer_to(files["no_name_label"], "RAMESH TRADERS"),
                               columns=[{"heading": h, "field": f} for h, f in
                                        [("Date", "date"), ("Particulars", "description"), ("Withdrawals", "debit"),
                                         ("Deposits", "credit"), ("Balance", "balance")]]))
    out = service.read_file(files["no_name_label"], layout_reader=LayoutReader(claude))
    assert out.status == service.OK and out.loaded.new_layout.startswith("pool:")
    assert out.loaded.statement.account_holder == "RAMESH TRADERS" and len(claude.requests) == 1
    assert "RAMESH" not in claude.requests[0]["messages"][0]["content"]  # Claude pointed; it never saw the name


def test_new_headings_are_named_by_claude_and_read_by_us(files):
    claude = FakeClaude(ODD_ANSWER)
    out = service.read_file(files["odd"], layout_reader=LayoutReader(claude))
    assert out.status == service.OK and out.loaded.new_layout == "claude" and CLAUDE_NOTE in out.message
    st = out.loaded.statement
    assert (st.account_holder, st.account_no, st.bank) == ("RAMESH TRADERS", "123456789012", "Odd Co-op Bank")
    assert len(st.transactions) == 5 and out.loaded.check.ok
    assert "[x=" in claude.requests[0]["messages"][0]["content"]  # page 1 as text, never the PDF


def test_the_ifsc_code_names_the_bank_when_claude_names_another(files):
    # seen live: Claude called a Kotak statement (IFSC KKBK...) "Karnataka Bank"
    wrong = answer(bank_name="Kotak Mahindra Bank", columns=ODD_ANSWER["columns"])
    out = service.read_file(files["odd_known_ifsc"], layout_reader=LayoutReader(FakeClaude(wrong)))
    assert out.status == service.OK and out.loaded.new_layout == "claude"
    assert out.loaded.statement.bank == "Karnataka Bank"


def test_without_claude_new_headings_are_refused_as_today(files):
    out = service.read_file(files["odd"])
    assert out.status == service.REJECTED and out.message == service.UNKNOWN_FORMAT_MESSAGE


def test_when_claude_fails_the_file_is_refused_as_today(files):
    out = service.read_file(files["odd"], layout_reader=LayoutReader(FakeClaude(error=RuntimeError("no credit"))))
    assert out.status == service.REJECTED and out.message == service.UNKNOWN_FORMAT_MESSAGE


def test_claude_naming_the_columns_wrongly_cannot_get_a_statement_in(files):
    swapped = answer(columns=[{"heading": h, "field": f} for h, f in
                              [("Tran Dt", "date"), ("Narrative", "description"), ("Paid Out", "credit"),
                               ("Paid In", "debit"), ("Running Total", "balance")]])
    out = service.read_file(files["odd"], layout_reader=LayoutReader(FakeClaude(swapped)))
    assert out.status == service.REJECTED  # money in and out swapped: the balances say no


# ---------------------------------------------------------------- the profile the developer gets

def test_the_settings_file_recognises_the_bank_and_finds_the_name(files):
    import re

    from analyser.details import read_details
    out = service.read_file(files["odd"], layout_reader=LayoutReader(FakeClaude(ODD_ANSWER)))
    profile = out.loaded.suggested_profile
    assert profile["name"] == "Odd Co-op Bank"
    assert any(re.search(p, "IFSC ODDB0000123") for p in profile["detect"]["header"])
    assert read_details("Customer Name: SURESH KUMAR\n", profile).holder == "SURESH KUMAR"


def test_nothing_is_saved_on_the_server(files, tmp_path):
    # the developer adds the profile by hand: reading a new bank writes no file anywhere
    import analyser
    before = sorted(Path(analyser.__file__).parent.rglob("*.yaml"))
    service.read_file(files["odd"], layout_reader=LayoutReader(FakeClaude(ODD_ANSWER)))
    assert sorted(Path(analyser.__file__).parent.rglob("*.yaml")) == before
    assert not (Path(analyser.__file__).parents[1] / "data" / "learned_profiles").exists()
