"""The name on a report is the one its statements print: every holder's, and none made up."""
import pdfplumber
import pytest

from analyser import service
from analyser.analysis import analyse
from analyser.report.render import render_html
from test_report import _statement


def named(*holders):
    loaded = []
    for no, holder in enumerate(holders, 1):
        ls = _statement()
        ls.statement.account_holder, ls.statement.statement_no = holder, no
        ls.statement.account_no = f"00011122233{no}"
        loaded.append(ls)
    return loaded


@pytest.mark.parametrize("holders, name", [
    (["RAMESH TRADERS"], "RAMESH TRADERS"),
    (["KAVITHA R", "RAMESH TRADERS"], "KAVITHA R, RAMESH TRADERS"),  # never only the first one's
    (["", "RAMESH TRADERS"], "RAMESH TRADERS"),
    (["KAVITHA R", "R KAVITHA"], "KAVITHA R"),  # one name, printed two ways
    (["RAMESH TRADERS", "M/S. RAMESH TRADERS"], "RAMESH TRADERS"),
    (["MURUGAN A TRADERS", "MURUGAN B TRADERS"], "MURUGAN A TRADERS, MURUGAN B TRADERS"),
    ([""], ""),
])
def test_the_report_is_named_after_its_statements(holders, name):
    assert analyse(named(*holders)).borrower == name


def test_no_name_says_statement_report():
    html = render_html(analyse(named("")))
    assert "<title>Statement Analysis</title>" in html
    assert "<h1>Statement report</h1>" in html


def test_no_name_in_the_printed_report_or_its_caption(tmp_path):
    result = service.make_report(named(""), tmp_path / "r.pdf")
    assert result.summary.startswith("<b>Statement report</b>\nICICI Bank · 01 Jan 2026 to 31 Mar 2026")
    with pdfplumber.open(result.pdf) as pdf:
        text = pdf.pages[0].extract_text()
    assert "· Statement analysis" not in text and "Statement analysis · computer-generated" in text
