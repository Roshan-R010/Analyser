"""What a customer is told about a file that is no statement, the pause after three of them, and what Claude may cost a day."""
from __future__ import annotations

from datetime import UTC, datetime

import pytest
from made_pdf import bill_rows, pdf, table
from test_ai_bot import CountingReader
from test_billing_bot import ME, OWNER, PayChat
from test_forward import ADMIN, customer
from test_privacy import doc_for
from test_synthetic import D1, build

from analyser import safety, service
from analyser.frontends import tgbot

HOUR, DAY = 3600, 86400


class Customer(PayChat):
    """Sends files at `self.at`; each is read as the next of `self.kinds`."""

    def __init__(self, tmp_path, monkeypatch, *kinds, user_id=ME, accounts=None):
        super().__init__(tmp_path, user_id=user_id, accounts=accounts)
        self.at, self.kinds, self.read = 1_800_000_000, list(kinds), 0
        self.accounts.extend(user_id, 30, self.at)
        self.app.bot_data["admin"] = ADMIN
        monkeypatch.setattr(tgbot, "now", lambda: self.at)

        def read_file(path, password=None, layout_reader=None):
            self.read += 1
            kind = self.kinds.pop(0)
            if kind == service.OK:
                return service.FileOutcome(kind, path.name, "fine", build([(D1, "500", "CASH DEPOSIT")]))
            return service.refused(path.name, kind)
        monkeypatch.setattr(tgbot.service, "read_file", read_file)

    def _update(self, text=None, document=None):
        u = super()._update(text=text, document=document)
        u.message.date = datetime.fromtimestamp(self.sent_at or self.at, UTC)
        return u

    sent_at = 0

    def send(self, n=1, every=60):
        for _ in range(n):
            self.at += every
            self.run(tgbot.on_document, document=doc_for(b"%PDF-1.4 X", "file.pdf"))
        return self.said[-1]


WRONG = service.NOT_STATEMENT


def test_a_scan_is_refused_in_plain_words_and_never_goes_to_the_owner(tmp_path, monkeypatch):
    c = Customer(tmp_path, monkeypatch, service.SCAN)
    said = c.send()
    assert "NO SCANS" in said and "soon" not in said
    assert not c.pushed and not list(c.user_data["session"].folder.iterdir())


def test_the_third_wrong_file_stops_uploads_for_an_hour(tmp_path, monkeypatch):
    c = Customer(tmp_path, monkeypatch, WRONG, service.SCAN, service.UNSAFE, WRONG)
    assert "1 hour" not in c.send()
    assert "One more" in c.send()
    assert "1 hour" in c.send()
    c.send()
    assert c.read == 3 and "paused" in c.said[-1].lower()
    c.at += HOUR
    c.send()
    assert c.read == 4


def test_the_sixth_in_a_day_stops_them_for_a_day(tmp_path, monkeypatch):
    c = Customer(tmp_path, monkeypatch, *[WRONG] * 7)
    c.send(3)
    c.at += HOUR
    assert "24 hours" in c.send(3)
    c.at += DAY - 120
    c.send()
    assert c.read == 6
    c.at += 120
    c.send()
    assert c.read == 7 and "24 hours" not in c.said[-1]


def test_a_right_statement_starts_the_count_again(tmp_path, monkeypatch):
    c = Customer(tmp_path, monkeypatch, WRONG, WRONG, service.OK, WRONG, WRONG, service.OK)
    c.send(6)
    assert c.read == 6 and "paused" not in " ".join(c.said).lower()


def test_wrong_files_of_other_days_are_forgotten(tmp_path, monkeypatch):
    c = Customer(tmp_path, monkeypatch, *[WRONG] * 4)
    c.send(4, every=DAY + 1)
    assert c.read == 4


def test_files_sent_together_count_once(tmp_path, monkeypatch):
    """Nobody can have read our answer to the first one yet."""
    c = Customer(tmp_path, monkeypatch, *[service.SCAN] * 4)
    c.sent_at = c.at
    c.send(4, every=5)
    assert c.read == 4 and "paused" not in " ".join(c.said).lower()


def test_a_format_we_do_not_know_is_no_wrong_file(tmp_path, monkeypatch):
    c = Customer(tmp_path, monkeypatch, *[WRONG] * 4)
    monkeypatch.setattr(tgbot.service, "read_file", lambda path, password=None: service.FileOutcome(
        service.REJECTED, path.name, service.UNKNOWN_FORMAT_MESSAGE))
    c.send(5)
    assert not c.accounts.uploads_paused_until(ME, c.at)


def test_the_owner_is_never_stopped(tmp_path, monkeypatch):
    c = Customer(tmp_path, monkeypatch, *[WRONG] * 5, user_id=OWNER)
    c.send(5)
    assert c.read == 5


def test_only_the_person_is_stopped_not_the_rest_of_the_team(tmp_path, monkeypatch):
    c = Customer(tmp_path, monkeypatch, *[WRONG] * 3)
    c.send(3)
    assert c.accounts.uploads_paused_until(ME, c.at) == c.at + HOUR
    assert not c.accounts.uploads_paused_until(ME + 1, c.at)


def test_the_file_is_looked_at_apart_before_it_is_read(tmp_path, monkeypatch):
    c = Customer(tmp_path, monkeypatch, service.OK)
    monkeypatch.setattr(tgbot.safety, "look_apart", lambda path, password=None: service.UNSAFE)
    assert "safe" in c.send()
    assert c.read == 0


# ---------------------------------------------------------------- what Claude may cost a day

@pytest.mark.parametrize(("person", "all_together", "asked"), [(99, 299, True), (100, 100, False), (0, 300, False)])
def test_claude_is_not_asked_once_the_days_rupees_are_used(tmp_path, monkeypatch, person, all_together, asked):
    monkeypatch.delenv("AI_RUPEES_A_DAY", raising=False)
    monkeypatch.delenv("AI_RUPEES_A_PERSON", raising=False)
    c = Customer(tmp_path, monkeypatch)
    c.app.bot_data["layout_reader"] = CountingReader()
    c.accounts.record_ai_cost(ME, person, c.at - HOUR)
    c.accounts.record_ai_cost(12345, all_together - person, c.at - HOUR)
    c.accounts.record_ai_cost(ME, 5000, c.at - DAY - 1)  # yesterday's
    assert (tgbot._layout_reader_for(ME, c.context) is not None) is asked


def test_what_a_statement_cost_is_written_down(tmp_path, monkeypatch):
    c = Customer(tmp_path, monkeypatch, service.OK)
    reader = c.app.bot_data["layout_reader"] = CountingReader()
    reader.model, reader.tokens_in, reader.tokens_out = tgbot.HAIKU, 0, 0

    def read_file(path, password=None, layout_reader=None):
        layout_reader.calls += 1
        layout_reader.tokens_in += 100_000
        return service.FileOutcome(service.OK, path.name, "fine", build([(D1, "500", "CASH DEPOSIT")]))
    monkeypatch.setattr(tgbot.service, "read_file", read_file)
    c.send()
    cost = tgbot.price(tgbot.HAIKU, 100_000, 0)
    assert cost > 0 and c.accounts.ai_cost(c.at, ME) == pytest.approx(cost)


def test_a_file_with_a_script_reaches_the_owner_without_it(tmp_path, monkeypatch):
    made = pdf(tmp_path / "a.pdf", [table("Some Bank", bill_rows(True))], catalog=b"/OpenAction<</S/JavaScript/JS(1)>>")
    c, _ = customer(tmp_path, monkeypatch)
    c.run(tgbot.on_document, document=doc_for(made.read_bytes(), "odd.pdf"))
    (_, sent, _, _), = c.sent_docs
    (tmp_path / "sent.pdf").write_bytes(sent)
    assert safety.extras(made) and not safety.extras(tmp_path / "sent.pdf")
