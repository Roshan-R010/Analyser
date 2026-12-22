"""When our reader leaves a gap (an amount it saw but could not place, a row it could not read), the
customer still gets the report, never marked SUSPICIOUS and never told it was our mistake; the PDF goes
to the developer. SUSPICIOUS stays for a gap in the bank's own numbers."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from test_forward import ADMIN, customer
from test_privacy import doc_for

from analyser import service
from analyser.analysis import analyse
from analyser.engine import LoadedStatement
from analyser.frontends import tgbot
from analyser.model import Statement, Transaction
from analyser.sections.suspicion import build_suspicion
from analyser.verify import verify

D = Decimal
WORDS_NEVER_SAID = ("suspicious", "mistake", "our fault", "edited", "tamper")


def _loaded(unplaced=(), warnings=()) -> LoadedStatement:
    """A known bank's statement with one entry whose balance does not follow."""
    tx = [Transaction(date=date(2026, 1, d), description=f"NEFT entry {d}", debit=D(debit), balance=D(bal), page_no=1)
          for d, debit, bal in ((1, "1000", "9000"), (2, "0", "6500"), (3, "500", "6000"), (4, "100", "5900"),
                                (5, "100", "5800"), (6, "100", "5700"))]
    st = Statement(bank="bob", opening_balance=D("10000"), transactions=tx, unplaced=list(unplaced),
                   warnings=list(warnings), period_from=date(2026, 1, 1), period_to=date(2026, 1, 6))
    return LoadedStatement(statement=st, check=verify(st), file_name="s.pdf")


def test_a_gap_with_an_amount_we_could_not_place_is_ours_not_the_banks():
    ls = _loaded(unplaced=[1])
    assert ls.reader_gap and ls.reportable and not ls.suspicious


def test_a_gap_after_a_row_we_could_not_read_is_ours_too():
    ls = _loaded(warnings=["page 1: unreadable amount on 2026-01-02: debit '1,0 00' credit ''"])
    assert ls.reader_gap and not ls.suspicious


def test_a_gap_with_nothing_missed_by_the_reader_is_still_suspicious():
    ls = _loaded()
    assert ls.suspicious and not ls.reader_gap


def test_the_report_says_check_by_hand_and_never_suspicious():
    ls = _loaded(unplaced=[1])
    assert build_suspicion([ls]) == []
    report = analyse([ls])
    flags = " ".join(f.text for f in report.flags).lower()
    assert "page 1" in flags and "check" in flags and "₹2,500" in flags
    assert not any(w in flags for w in WORDS_NEVER_SAID)


def test_the_customer_message_never_says_suspicious_or_mistake(monkeypatch, tmp_path):
    ls = _loaded(unplaced=[1])
    monkeypatch.setattr(service, "load_statement", lambda *a, **k: ls)
    out = service._read_known(tmp_path / "s.pdf", None)
    assert out.status == service.CHECK and out.ok
    assert "page 1" in out.message and "₹2,500" in out.message
    assert not any(w in out.message.lower() for w in WORDS_NEVER_SAID)


def test_the_bot_keeps_it_for_the_report_and_sends_the_pdf_to_the_developer(tmp_path, monkeypatch):
    c, _ = customer(tmp_path, monkeypatch, outcome_status=service.CHECK)
    c.run(tgbot.on_document, document=doc_for(b"%PDF-1.4 ORIGINAL", "bob.pdf"))
    assert len(c.user_data["session"].files) == 1, "it goes into the report"
    assert len(c.sent_docs) == 1 and c.sent_docs[0][0] == ADMIN
    assert not any(w in c.said[-1].lower() for w in WORDS_NEVER_SAID)
    assert "developer" not in c.said[-1], "the customer is not told it was passed on"


def test_a_miss_on_another_page_does_not_excuse_a_gap():
    ls = _loaded(unplaced=[5])
    assert ls.suspicious and not ls.reader_gap
