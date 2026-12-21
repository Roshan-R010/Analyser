"""Statements forwarded to the developer are deleted from the developer's chat after FORWARD_KEEP.
Telegram lets a bot delete a message only within 48 hours of sending it, so FORWARD_KEEP stays under that,
and the deletions are kept in the database so a restart does not lose them."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from telegram.error import BadRequest, NetworkError
from test_ai_bot import rescued
from test_billing_bot import OWNER
from test_forward import customer
from test_privacy import doc_for

from analyser.accounts import Accounts
from analyser.frontends import tgbot


def numbered_sends(c):
    """send_document that returns a message with an id, as Telegram does."""
    ids = iter(range(1001, 2000))

    async def send_document(chat_id, document, filename=None, caption=None, **k):
        c.sent_docs.append((chat_id, document.read(), filename, caption))
        return SimpleNamespace(message_id=next(ids), chat_id=chat_id)
    c.app.bot.send_document = AsyncMock(side_effect=send_document)


def test_forward_keep_is_under_telegrams_48_hours():
    assert 24 * 3600 < tgbot.FORWARD_KEEP < 48 * 3600


def test_an_unsupported_statement_is_marked_for_deletion(tmp_path, monkeypatch):
    c, _ = customer(tmp_path, monkeypatch)
    numbered_sends(c)
    t = tgbot.now()
    c.run(tgbot.on_document, document=doc_for(b"%PDF-1.4 X", "tmb.pdf"))
    due = c.accounts.due_forwards(t + tgbot.FORWARD_KEEP + 5)
    assert due == [(OWNER, 1001)]
    assert c.accounts.due_forwards(t + tgbot.FORWARD_KEEP - 60) == [], "not before its time"
    assert "deleted from this chat in 2 days" in c.sent_docs[0][3]


def test_a_new_layout_pdf_and_its_profile_are_both_marked(tmp_path, monkeypatch):
    c, _ = customer(tmp_path, monkeypatch)
    rescued(monkeypatch, how="pool:hdfc")
    numbered_sends(c)
    c.run(tgbot.on_document, document=doc_for(b"%PDF-1.4 NEW", "odd.pdf"))
    assert sorted(c.accounts.due_forwards(tgbot.now() + tgbot.FORWARD_KEEP + 5)) == [(OWNER, 1001), (OWNER, 1002)]
    assert "deleted from this chat in 2 days" in c.sent_docs[0][3]


def test_marks_survive_a_restart(tmp_path):
    db = tmp_path / "users.db"
    Accounts(db).add_forward(OWNER, 5, 100)
    assert Accounts(db).due_forwards(100) == [(OWNER, 5)]


def bot_app(accounts, delete_message):
    return SimpleNamespace(bot_data={"accounts": accounts}, bot=SimpleNamespace(delete_message=delete_message))


def test_due_forwards_are_deleted_and_forgotten(tmp_path):
    a = Accounts(tmp_path / "users.db")
    t = tgbot.now()
    a.add_forward(OWNER, 1, t - 10)
    a.add_forward(OWNER, 2, t + 3600)
    deleted = []
    app = bot_app(a, AsyncMock(side_effect=lambda chat_id, message_id: deleted.append((chat_id, message_id))))
    asyncio.run(tgbot.delete_forwards(app))
    assert deleted == [(OWNER, 1)]
    assert a.due_forwards(t + 7200) == [(OWNER, 2)], "the one not yet due stays"


def test_one_already_gone_is_forgotten(tmp_path):
    a = Accounts(tmp_path / "users.db")
    a.add_forward(OWNER, 1, tgbot.now() - 10)
    asyncio.run(tgbot.delete_forwards(bot_app(a, AsyncMock(side_effect=BadRequest("Message to delete not found")))))
    assert a.due_forwards(tgbot.now()) == []


def test_a_network_failure_is_tried_again_later(tmp_path):
    a = Accounts(tmp_path / "users.db")
    a.add_forward(OWNER, 1, tgbot.now() - 10)
    asyncio.run(tgbot.delete_forwards(bot_app(a, AsyncMock(side_effect=NetworkError("down")))))
    assert a.due_forwards(tgbot.now()) == [(OWNER, 1)]


def test_past_telegrams_limit_it_is_given_up_and_logged(tmp_path, caplog):
    a = Accounts(tmp_path / "users.db")
    a.add_forward(OWNER, 1, tgbot.now() - 2 * 3600)  # due 2 hours ago: Telegram's 48 hours have passed
    asyncio.run(tgbot.delete_forwards(bot_app(a, AsyncMock(side_effect=NetworkError("down")))))
    assert a.due_forwards(tgbot.now()) == []
    assert "delete it by hand" in caplog.text


def test_without_accounts_nothing_happens():
    asyncio.run(tgbot.delete_forwards(SimpleNamespace(bot_data={}, bot=None)))
