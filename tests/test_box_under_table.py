"""A summary box printed right under the table is not part of the last entry; and when an entry at either end of
the statement could not be read, the statement is never said to add up."""
from __future__ import annotations

from datetime import date
from decimal import Decimal as D

import pytest
from opening_cases import ENTRIES, KNOWN, NEW, Case, _box, html
from test_new_bank_files import make_pdf

from analyser import service
from analyser.analysis import analyse
from analyser.engine import LoadedStatement
from analyser.model import Statement, Transaction
from analyser.report.message import report_message
from analyser.verify import verify

BOXES = {
    "four figures": _box(("Previous Balance", "40,000.00"), ("Deposits", "5,000.00"), ("Withdrawals", "16,000.00"),
                         ("Current Balance", "29,000.00")),
    "two figures": _box(("Amount in", "5,000.00"), ("Amount out", "16,000.00")),
    "figure under the balance": "<table style='width:100%'><tr><td>Available</td>"
                                "<td style='text-align:right'>29,000.00</td></tr></table>",
    "limit line": "<p>Sanctioned limit 1,00,000.00 Drawing power 80,000.00 Available 1,09,000.00</p>",
}


@pytest.fixture(scope="module")
def pdfs(tmp_path_factory):
    pytest.importorskip("playwright")
    d = tmp_path_factory.mktemp("box")
    out = {(name, bank): make_pdf(d / f"{i}{k}.pdf", html(Case(name, "ok", foot=box), bank))
           for i, (name, box) in enumerate(BOXES.items()) for k, bank in enumerate((KNOWN, NEW))}
    # The last entry's own amount cannot be read: "2 50.OO"
    spoilt = [*ENTRIES[:-1], ("26/02/2026", "UPI/4444/MEENA", "", "2S0.0O", "29,000.00")]
    out["spoilt"] = make_pdf(d / "spoilt.pdf", html(Case("spoilt", "check", entries=spoilt)))
    return out


@pytest.mark.parametrize("bank", [KNOWN, NEW], ids=["known bank", "new bank"])
@pytest.mark.parametrize("name", BOXES)
def test_the_last_entry_is_read_whole(pdfs, name, bank):
    out = service.read_file(pdfs[name, bank])
    tx = out.loaded.statement.transactions
    assert out.status == service.OK and len(tx) == 8
    assert (tx[-1].credit, tx[-1].balance) == (D("250"), D("29000")) and "MEENA" in tx[-1].description


def test_a_last_entry_we_cannot_read_is_told_never_called_adding_up(pdfs):
    out = service.read_file(pdfs["spoilt"])
    assert out.status == service.CHECK and "every balance adds up" not in out.message
    assert "Check page 1 by hand" in out.message
    text = report_message(analyse([out.loaded]))
    assert "Please check page 1" in text and "adds up" not in text and "SUSPICIOUS" not in text


def _loaded(position: int) -> LoadedStatement:
    tx = [Transaction(date(2026, 1, d), "x", debit=D("100"), balance=D(b), page_no=1)
          for d, b in ((1, "900"), (2, "800"), (3, "700"))]
    st = Statement(bank="bob", opening_balance=D("1000"), transactions=tx, skipped=[(position, 1, "2026-01-01")],
                   warnings=["page 1: unreadable amount on 2026-01-01: debit 'x' credit ''"])
    return LoadedStatement(statement=st, check=verify(st))


@pytest.mark.parametrize("position", [0, 3])
def test_a_skipped_row_at_either_end_is_our_gap(position):
    ls = _loaded(position)
    assert not ls.check.ok and ls.reader_gap and not ls.suspicious


def test_a_skipped_row_the_balances_run_past_was_no_entry():
    assert _loaded(1).check.ok
