"""The self-fix as the bot uses it: after our reader and Claude's small help, before the owner. Claude is faked."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from hard_statement import build, entries
from test_ai_bot import CountingReader
from test_billing_bot import ME, OWNER
from test_forward import customer
from test_privacy import doc_for
from test_selffix import JOIN, fixes_off  # noqa: F401 - a fixture

from analyser import selffix, selffix_run, service
from analyser.frontends import tgbot
from analyser.selffix_ask import BIGGER, HAIKU, Purse


class Api:
    """Answers with the given codes in turn, then with one that does nothing. An exception in the list is raised."""

    def __init__(self, *codes, stop="end_turn"):
        self.codes, self.asked, self.sent, self.stop = list(codes), [], [], stop
        self.messages = self

    def create(self, model, messages, **_):
        self.asked.append(model)
        self.sent.append(json.dumps(messages))
        code = self.codes.pop(0) if self.codes else "def fix(pages):\n    return []\n"
        if isinstance(code, Exception):
            raise code
        return SimpleNamespace(stop_reason=self.stop, usage=SimpleNamespace(input_tokens=7000, output_tokens=5000),
                               content=[SimpleNamespace(type="text", text=json.dumps({"problem": "cut entry", "code": code}))])


class Reader(CountingReader):
    """Claude's small help, which is no help here."""
    model = HAIKU

    def read(self, text):
        return None

    def repair(self, text):
        return None


@pytest.fixture(autouse=True)
def nothing_remembered(monkeypatch):
    monkeypatch.setattr(selffix_run, "_seen", {})
    monkeypatch.delenv("SELF_FIX", raising=False)


def purse(api, **kw):
    return Purse(api, sleep=lambda s: None, **kw)


def fixed(pdf, api, **kw):
    first = service.read_file(pdf, None, layout_reader=Reader())
    assert first.status in (service.REJECTED, service.CHECK) and service.wants_self_fix(pdf, first, Reader()), first
    return first, service.self_fix(pdf, None, first, Reader(), purse(api, **kw))


def figures(outcome):
    return [(t.date, t.credit - t.debit, t.balance) for t in outcome.loaded.statement.transactions]


REAL = [(d, a, b) for d, _, a, b, _ in entries()]


def test_what_our_reader_could_not_read_is_solved_and_every_figure_is_right(tmp_path, fixes_off):
    _, got = fixed(build(tmp_path / "s.pdf", cut=True), Api(JOIN))
    assert got.status == service.OK and got.self_fixed == "cut entry" and figures(got) == REAL
    assert "every balance adds up" in got.message
    service.make_report([got.loaded], tmp_path / "report.pdf")


def test_not_solved_it_is_as_before_with_what_was_tried_for_the_owner(tmp_path, fixes_off):
    api = Api()
    first, got = fixed(build(tmp_path / "s.pdf", cut=True), api)
    assert got.status == first.status and not got.self_fixed and "cut entry" in got.notes
    assert BIGGER in api.asked and api.asked[0] == HAIKU


def test_the_same_file_again_is_not_paid_for_twice(tmp_path, fixes_off):
    good, bad = build(tmp_path / "s.pdf", cut=True), Api()
    api = Api(JOIN)
    fixed(good, api)
    n = len(api.asked)
    _, again = fixed(good, api)
    assert again.status == service.OK and figures(again) == REAL and len(api.asked) == n
    other = build(tmp_path / "t.pdf", cut=True)
    selffix_run._seen.clear()
    fixed(other, bad)
    n = len(bad.asked)
    assert not fixed(other, bad)[1].ok or len(bad.asked) == n
    assert len(bad.asked) == n


def test_no_network_is_tried_again_and_not_remembered(tmp_path, fixes_off):
    pdf = build(tmp_path / "s.pdf", cut=True)
    assert fixed(pdf, Api(ConnectionError(), JOIN))[1].status == service.OK, "one bad moment does not matter"
    selffix_run._seen.clear()
    assert not fixed(pdf, Api(*[ConnectionError()] * 9))[1].self_fixed
    assert fixed(pdf, Api(JOIN))[1].status == service.OK


def test_an_answer_that_was_cut_off_still_goes_on_to_the_bigger_model(tmp_path, fixes_off):
    api = Api(stop="max_tokens")
    fixed(build(tmp_path / "s.pdf", cut=True), api)
    assert BIGGER in api.asked


def test_an_error_from_claude_is_not_counted_as_money_spent():
    busy = type("Busy", (Exception,), {"status_code": 529})
    p = purse(Api(busy(), busy()))
    assert p.ask("s", {}, [{"role": "user", "content": "x"}]) is None and p.inr == 0 and p.calls == 2


def test_the_statements_own_wrong_numbers_never_go_to_claude(tmp_path):
    own = SimpleNamespace(own_numbers=True, opening_unclear=False)
    for status in (service.SUSPICIOUS, service.CHECK, service.REJECTED):
        assert not service.wants_self_fix(tmp_path / "s.pdf", service.FileOutcome(status, "s", "", own), Reader())


def test_it_can_be_switched_off(tmp_path, monkeypatch):
    out = service.FileOutcome(service.REJECTED, "s", "")
    (tmp_path / "s.pdf").write_bytes(b"%PDF-1.4")
    assert service.wants_self_fix(tmp_path / "s.pdf", out, Reader())
    assert not service.wants_self_fix(tmp_path / "s.pdf", out, None)
    monkeypatch.setenv("SELF_FIX", "off")
    assert not service.wants_self_fix(tmp_path / "s.pdf", out, Reader())


def test_nothing_private_is_sent(tmp_path, fixes_off):
    api = Api()
    first, _ = fixed(build(tmp_path / "s.pdf", cut=True), api)
    sent = " ".join(api.sent)
    from analyser.fmt import inr
    for d, text, amount, balance, _ in entries():
        assert inr(balance) not in sent and f"{balance:,.2f}" not in sent and f"{abs(amount):,.2f}" not in sent
        assert text not in sent


# ---------------------------------------------------------------- in the chat

def in_chat(tmp_path, monkeypatch, after):
    c, _ = customer(tmp_path, monkeypatch)
    monkeypatch.setattr(tgbot.service, "read_file", lambda path, password=None, layout_reader=None:
                        service.FileOutcome(service.REJECTED, path.name, service.UNKNOWN_FORMAT_MESSAGE))

    def self_fix(path, password, outcome, reader, purse):
        assert not tgbot.BUSY.locked(), "other customers are not kept waiting"
        purse.by_model[HAIKU] = [1, 0.4]
        purse.on_call()
        return after(path, outcome)
    monkeypatch.setattr(tgbot.service, "self_fix", self_fix)
    c.app.bot_data["layout_reader"] = Reader()
    c.run(tgbot.on_document, document=doc_for(b"%PDF-1.4 NEW", "odd.pdf"))
    return c


def test_solved_the_customer_gets_it_and_the_owner_only_a_line(tmp_path, monkeypatch):
    from test_ai_bot import D1
    from test_ai_bot import build as made

    def after(path, outcome):
        return service.FileOutcome(service.OK, path.name, "every balance adds up", made([(D1, "500", "CASH DEPOSIT")]),
                                   self_fixed="amounts a line lower")
    c = in_chat(tmp_path, monkeypatch, after)
    assert c.said[-1].startswith("✓ odd.pdf") and any("New format" in s for s in c.said)
    assert len(c.user_data["session"].files) == 1 and not c.sent_docs
    chat, text, _ = c.pushed[-1]
    assert chat == OWNER and "amounts a line lower" in text and str(ME) in text
    assert c.accounts.ai_reads(ME, tgbot.now()) == 1


def test_not_solved_the_owner_gets_the_statement_and_what_claude_tried(tmp_path, monkeypatch):
    def after(path, outcome):
        outcome.notes = "amounts a line lower → 3 off"
        return outcome
    c = in_chat(tmp_path, monkeypatch, after)
    assert len(c.sent_docs) == 1 and "3 off" in c.sent_docs[0][3] and len(c.sent_docs[0][3]) <= 1024
    assert "report soon" in c.said[-1] and "3 off" not in c.said[-1]
    assert c.accounts.ai_reads(ME, tgbot.now()) == 1


def test_the_note_for_the_owner_always_fits_in_a_caption():
    tries = [{"problem": "p" * 900, "code": "", "outcome": "o" * 900}] * 9
    assert len(selffix_run._notes(tries)) <= selffix_run.NOTES_MAX
    assert selffix.LIMIT
