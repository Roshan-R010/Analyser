"""Statements sent at once make one report. One sent later, by itself, starts a new one: an older statement
that was never made into a report must not lend it its name or its money."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from test_billing_bot import OWNER, PayChat
from test_privacy import doc_for

from analyser import service
from analyser.frontends import tgbot

T0 = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def chat(tmp_path, monkeypatch):
    def read_file(path, password=None, layout_reader=None):
        name = path.read_bytes().decode()
        if name.startswith("locked") and not password:
            return service.FileOutcome(service.NEEDS_PASSWORD, path.name, "")
        return service.FileOutcome(service.OK, path.name, "balance ok", loaded=name)
    monkeypatch.setattr(tgbot.service, "read_file", read_file)
    c = PayChat(tmp_path, user_id=OWNER)
    yield c
    tgbot.end_session(c.context)


def send(c, name, after=0, group=None, file_name="a.pdf"):
    update = c._update(document=doc_for(name.encode(), file_name))
    update.message.date, update.message.media_group_id = T0 + timedelta(seconds=after), group
    import asyncio
    asyncio.run(tgbot.on_document(update, c.context))


def tap_add_another(c):
    import asyncio
    from unittest.mock import AsyncMock
    update = c._update()
    update.callback_query = SimpleNamespace(data="more", answer=AsyncMock())
    asyncio.run(tgbot.on_button(update, c.context))


def waiting(c):
    return [f.loaded for f in c.user_data["session"].files]


def started_new(c):
    return sum("Started a new report" in m for m in c.said)


def test_a_statement_sent_later_replaces_the_old_one(chat):
    send(chat, "THILAGAVATHY")
    old = chat.user_data["session"].folder
    send(chat, "BAKYA", after=600)
    assert waiting(chat) == ["BAKYA"] and started_new(chat) == 1
    assert not old.exists(), "the old statement is deleted, not only forgotten"


def test_the_report_is_made_from_the_new_statement_only(chat, monkeypatch, tmp_path):
    made = []

    def make_report(loaded, out):
        made.append(loaded)
        out.write_bytes(b"%PDF")
        return service.ReportResult(pdf=out, summary="ok", all_checks_ok=True)
    monkeypatch.setattr(tgbot.service, "make_report", make_report)
    send(chat, "THILAGAVATHY")
    send(chat, "BAKYA", after=600)
    chat.run(tgbot.report)
    assert made == [["BAKYA"]]


def test_statements_sent_at_once_make_one_report(chat):
    send(chat, "ONE")
    send(chat, "TWO", after=1)
    send(chat, "THREE", after=50)
    assert waiting(chat) == ["ONE", "TWO", "THREE"] and not started_new(chat)


def test_one_album_stays_together_however_long_it_uploads(chat):
    send(chat, "ONE", group="g")
    send(chat, "TWO", after=300, group="g")
    assert waiting(chat) == ["ONE", "TWO"] and not started_new(chat)


def test_add_another_joins_the_next_statement_only(chat):
    send(chat, "ONE")
    tap_add_another(chat)
    send(chat, "TWO", after=600)
    assert waiting(chat) == ["ONE", "TWO"] and not started_new(chat)
    send(chat, "THREE", after=1200)
    assert waiting(chat) == ["THREE"] and started_new(chat) == 1


def test_an_old_locked_file_is_dropped_with_its_password_question(chat):
    send(chat, "locked")
    send(chat, "BAKYA", after=600)
    s = chat.user_data["session"]
    assert waiting(chat) == ["BAKYA"] and s.waiting is None and not s.queue and started_new(chat) == 1


def test_locked_files_sent_at_once_wait_together(chat):
    send(chat, "locked 1")
    send(chat, "locked 2", after=1)
    chat.run(tgbot.on_text, text="pw")
    assert waiting(chat) == ["locked 1", "locked 2"]


def test_a_file_we_cannot_take_does_not_drop_the_old_one(chat):
    send(chat, "ONE")
    send(chat, "x", after=600, file_name="photo.csv")
    assert waiting(chat) == ["ONE"] and not started_new(chat)


def test_a_full_old_report_does_not_block_a_new_one(chat):
    for i in range(tgbot.MAX_FILES):
        send(chat, f"S{i}", after=i)
    send(chat, "BAKYA", after=600)
    assert waiting(chat) == ["BAKYA"]
