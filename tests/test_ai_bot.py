"""The bot and Claude: a few Claude readings a day per customer, statements read automatically still
go to the developer (with the suggested profile), and without a key nothing changes."""
from __future__ import annotations

from test_billing_bot import ME, OWNER, T0, PayChat
from test_forward import customer
from test_privacy import doc_for
from test_synthetic import D1, build

from analyser import service
from analyser.frontends import tgbot


class CountingReader:
    """Stands in for LayoutReader: service.read_file below 'asks Claude' by adding to calls."""

    def __init__(self):
        self.calls = 0


def rescued(monkeypatch, how="claude"):
    """A service that reads every file as a new layout: with Claude when it is handed a reader and the
    layout needs it, free from our banks' settings ("pool:...") otherwise."""
    seen = []

    def read_file(path, password=None, layout_reader=None):
        seen.append(layout_reader)
        if layout_reader is not None and how == "claude":
            layout_reader.calls += 1
        loaded = build([(D1, "500", "CASH DEPOSIT")])
        loaded.new_layout, loaded.suggested_profile = how, {"id": "odd_bank", "name": "Odd Bank"}
        return service.FileOutcome(service.OK, path.name, "ODD BANK · 1 entries, every balance adds up.\n"
                                   "New bank layout, set up automatically: check the name and a few entries.", loaded)
    monkeypatch.setattr(tgbot.service, "read_file", read_file)
    return seen


def test_a_statement_read_with_claude_is_kept_counted_and_sent_to_the_developer(tmp_path, monkeypatch):
    c, _ = customer(tmp_path, monkeypatch)
    seen = rescued(monkeypatch)
    c.app.bot_data["layout_reader"] = CountingReader()
    c.run(tgbot.on_document, document=doc_for(b"%PDF-1.4 NEW", "odd.pdf"))
    assert seen[0] is c.app.bot_data["layout_reader"]
    assert c.said[-1].startswith("✓ odd.pdf") and "set up automatically" in c.said[-1]
    assert len(c.user_data["session"].files) == 1, "it goes into the report"
    assert c.accounts.ai_reads(ME, tgbot.now()) == 1
    (chat, pdf, name, caption), (_, profile, profile_name, _) = c.sent_docs
    assert chat == OWNER and pdf == b"%PDF-1.4 NEW" and name == "odd.pdf"
    assert "automatically" in caption and str(ME) in caption
    assert profile_name.endswith(".yaml") and b"odd_bank" in profile


def test_a_free_reading_is_sent_to_the_developer_but_not_counted(tmp_path, monkeypatch):
    c, _ = customer(tmp_path, monkeypatch)
    rescued(monkeypatch, how="pool:hdfc")
    c.app.bot_data["layout_reader"] = CountingReader()
    c.run(tgbot.on_document, document=doc_for(b"%PDF-1.4 NEW", "odd.pdf"))
    assert c.accounts.ai_reads(ME, tgbot.now()) == 0 and len(c.sent_docs) == 2


def test_after_the_daily_claude_limit_files_are_read_without_claude(tmp_path, monkeypatch):
    c, _ = customer(tmp_path, monkeypatch)
    seen = rescued(monkeypatch)
    c.app.bot_data["layout_reader"] = CountingReader()
    for _ in range(tgbot.AI_DAILY_CAP):
        c.accounts.record_ai_read(ME, tgbot.now())
    c.run(tgbot.on_document, document=doc_for(b"%PDF-1.4 NEW", "odd.pdf"))
    assert seen == [None]


def test_the_owner_has_no_claude_limit(tmp_path, monkeypatch):
    c = PayChat(tmp_path, user_id=OWNER)
    seen = rescued(monkeypatch)
    c.app.bot_data["layout_reader"] = CountingReader()
    for _ in range(tgbot.AI_DAILY_CAP + 3):
        c.accounts.record_ai_read(OWNER, tgbot.now())
    c.run(tgbot.on_document, document=doc_for(b"%PDF-1.4 NEW", "odd.pdf"))
    assert seen[0] is not None


def test_without_a_claude_key_files_are_read_as_before(tmp_path, monkeypatch):
    c, _ = customer(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(tgbot.service, "read_file",
                        lambda path, password=None: calls.append(path) or service.FileOutcome(
                            service.REJECTED, path.name, service.UNKNOWN_FORMAT_MESSAGE))
    c.run(tgbot.on_document, document=doc_for(b"%PDF-1.4 NEW", "odd.pdf"))
    assert calls and "report soon" in c.said[-1]


def test_claude_readings_are_counted_per_day(tmp_path):
    c = PayChat(tmp_path)
    c.accounts.record_ai_read(ME, T0 - 2 * 86_400)
    c.accounts.record_ai_read(ME, T0 - 60)
    c.accounts.record_ai_read(99, T0 - 60)
    assert c.accounts.ai_reads(ME, T0) == 1


def test_the_layout_reader_starts_only_with_a_key(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert tgbot.layout_reader_from_env() is None
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.setenv("CLAUDE_MODEL", "claude-haiku-5-5")
    reader = tgbot.layout_reader_from_env()
    assert reader is not None and reader.model == "claude-haiku-5-5"


def test_policy_explains_ai():
    assert "Claude" in tgbot.PRIVACY


def test_the_person_is_told_once_when_claude_is_asked(tmp_path, monkeypatch):
    """25 Dec 2026: a new layout takes minutes, so it is said, with how long, and only once per statement."""
    from analyser.layout_ai import _count_call

    class Reader:
        calls, on_call = 0, None

    reader = Reader()

    def read_file(path, password=None, layout_reader=None):
        for _ in range(3):
            _count_call(layout_reader)
        return service.FileOutcome(service.REJECTED, path.name, service.UNKNOWN_FORMAT_MESSAGE)

    monkeypatch.setattr(tgbot.service, "read_file", read_file)
    c = PayChat(tmp_path, user_id=OWNER)
    c.app.bot_data["layout_reader"] = reader
    for name in ("a.pdf", "b.pdf"):
        f = tmp_path / name
        f.write_bytes(b"%PDF-1.4")
        c.send_pdf(f)
    assert c.said.count(tgbot.NEW_FORMAT) == 2 and reader.calls == 6 and reader.on_call is None
    assert "2 min" in tgbot.NEW_FORMAT and "Claude" not in tgbot.NEW_FORMAT
    tgbot.end_session(c.context)


def test_a_message_that_cannot_be_sent_never_stops_the_reading():
    from analyser.layout_ai import _count_call

    class Reader:
        calls = 0

        def on_call(self):
            raise RuntimeError("the chat is gone")

    reader = Reader()
    _count_call(reader)
    assert reader.calls == 1
