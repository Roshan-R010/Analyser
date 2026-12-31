"""The self-fix as the bot uses it: after our reader and Claude's small help, before the owner. Claude is faked."""
from __future__ import annotations

import json
import re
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
def nothing_remembered(monkeypatch, tmp_path_factory):
    monkeypatch.setattr(selffix_run, "SAVED", tmp_path_factory.mktemp("saved"))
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


REAL_SAVED = selffix_run.SAVED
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


def test_a_saved_fix_is_tried_first_and_claude_is_not_asked(tmp_path, fixes_off):
    (selffix_run.SAVED / "01_broken.txt").write_text("def fix(pages):\n    return pages[99]\n", "utf-8")
    (selffix_run.SAVED / "02_no_help.txt").write_text("def fix(pages):\n    return []\n", "utf-8")
    (selffix_run.SAVED / "03_cut.txt").write_text(JOIN, "utf-8")
    api = Api()
    _, got = fixed(build(tmp_path / "s.pdf", cut=True), api)
    assert got.status == service.OK and figures(got) == REAL and not api.asked and "03_cut" in got.self_fixed


def test_the_real_saved_fixes_solve_a_statement_nobody_wrote_them_for(tmp_path, fixes_off, monkeypatch):
    monkeypatch.setattr(selffix_run, "SAVED", REAL_SAVED)
    api = Api()
    _, got = fixed(build(tmp_path / "s.pdf", cut=False, shifts=(3, 8, 9, 14)), api)
    assert got.status == service.OK and figures(got) == REAL and not api.asked


def printed_oddly(path, monkeypatch, **moved):
    """The made-up statement with its dates, amounts and balances printed so many points lower (minus: higher)."""
    import hard_statement as made
    real = made.Page.text

    def text(self, x, y, s, *a, **k):
        what = ("dates" if re.fullmatch(r"\d\d-\d\d-\d{4}", s) else None if not re.search(r"\d\.\d\d", s) or y < 116
                else {440: "amounts", 552: "balances"}.get(x))
        return real(self, x, y + moved.get(what, 0), s, *a, **k)
    with monkeypatch.context() as m:
        m.setattr(made.Page, "text", text)
        return build(path, cut=False)


SLID = {  # each was taken once, on 25 Dec 2026: every balance follows, and the report would have been wrong
    "figures beside the next name": ("10_", dict(amounts=-16, balances=-16, dates=14)),
    "the first amount lost": ("24_", dict(amounts=-16, balances=2)),
    "names beside the next figures": ("10_", dict(amounts=16, balances=16, dates=14)),
}


@pytest.mark.parametrize("what", SLID)
def test_a_reading_that_slid_by_one_entry_is_refused_though_every_balance_follows(what, tmp_path, monkeypatch):
    number, moved = SLID[what]
    code = next(REAL_SAVED.glob(number + "*.txt")).read_text("utf-8")
    (selffix_run.SAVED / "01_saved.txt").write_text(code, "utf-8")
    pdf = printed_oddly(tmp_path / "s.pdf", monkeypatch, **moved)
    assert not fixed(pdf, Api())[1].self_fixed
    selffix_run._seen.clear()
    monkeypatch.setattr(selffix, "one_row_off", lambda *a: "")
    _, got = fixed(pdf, Api())
    texts = [t.description[:12] for t in got.loaded.statement.transactions]
    assert got.self_fixed, "without the check it is taken"
    assert (figures(got), texts) != (REAL, [w[:12] for _, w, *_ in entries()]), "and it is wrong"


def test_claude_is_told_when_its_code_is_refused_for_that(tmp_path, monkeypatch):
    number, moved = SLID["the first amount lost"]
    api = Api(next(REAL_SAVED.glob(number + "*.txt")).read_text("utf-8"))
    _, got = fixed(printed_oddly(tmp_path / "s.pdf", monkeypatch, **moved), api)
    assert not got.self_fixed and "every balance follows, but" in api.sent[1]


def test_saved_fixes_that_do_not_help_leave_it_to_claude(tmp_path, fixes_off):
    (selffix_run.SAVED / "01_no_help.txt").write_text("def fix(pages):\n    return []\n", "utf-8")
    api = Api(JOIN)
    assert fixed(build(tmp_path / "s.pdf", cut=True), api)[1].status == service.OK and api.asked


def test_the_saved_fixes_are_allowed_code_with_nothing_of_a_statement_in_them():
    files = sorted(REAL_SAVED.glob("*.txt"))
    assert len(files) >= 40
    for f in files:
        code = f.read_text("utf-8")
        for name in selffix._functions(code):
            selffix.check_code(code, name)
        assert not re.search(r"\d{5,}|\d,\d{3}|\.pdf|[A-Z]{4}0", code.replace("100000", "")), f.name


def test_no_network_is_tried_again_and_not_remembered(tmp_path, fixes_off, monkeypatch):
    pdf = build(tmp_path / "s.pdf", cut=True)
    assert fixed(pdf, Api(ConnectionError(), JOIN))[1].status == service.OK, "one bad moment does not matter"
    selffix_run._seen.clear()
    monkeypatch.setenv("AI_MEMORY", str(tmp_path / "empty"))  # the code that just worked is kept there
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
    fixed(build(tmp_path / "s.pdf", cut=True), api)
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


@pytest.mark.parametrize("review", ["", "off"])
def test_solved_the_customer_gets_it_and_the_owner_can_cross_check(tmp_path, monkeypatch, review):
    from test_ai_bot import D1
    from test_ai_bot import build as made

    def after(path, outcome):
        return service.FileOutcome(service.OK, path.name, "every balance adds up", made([(D1, "500", "CASH DEPOSIT")]),
                                   self_fixed="amounts a line lower")
    monkeypatch.setenv("SEND_FOR_REVIEW", review)
    c = in_chat(tmp_path, monkeypatch, after)
    assert c.said[-1].startswith("✓ odd.pdf") and any("New format" in s for s in c.said)
    assert len(c.user_data["session"].files) == 1
    if review == "off":  # later, when the owner no longer cross-checks: one line, no statement
        assert not c.sent_docs
        chat, text, _ = c.pushed[-1]
    else:
        (chat, _, _, text), = c.sent_docs
        assert "cross-check" in text and "/sendreport" not in text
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
