"""Statements the reader cannot handle go to the developer (unlocked, never with the password)."""
from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from conftest import find_statement, load_passwords
from telegram.error import NetworkError
from test_billing_bot import ME, OWNER, PayChat
from test_privacy import doc_for

from analyser import service
from analyser.frontends import tgbot
from analyser.unlock import save_unlocked

ADMIN = OWNER


def customer(tmp_path, monkeypatch, outcome_status=service.REJECTED, needs="-"):
    """A paying customer whose fake PDF is unsupported. Its bytes say which password opens it."""
    def read_file(path, password=None):
        if needs != "-" and password != needs:
            return service.FileOutcome(service.WRONG_PASSWORD if password else service.NEEDS_PASSWORD, path.name, "")
        return service.FileOutcome(outcome_status, path.name, service.UNKNOWN_FORMAT_MESSAGE)
    monkeypatch.setattr(tgbot.service, "read_file", read_file)
    unlocked = []

    def fake_unlock(src, password, dest):
        unlocked.append(password)
        Path(dest).write_bytes(b"%PDF-1.4 UNLOCKED")
    monkeypatch.setattr(tgbot, "save_unlocked", fake_unlock)
    c = PayChat(tmp_path)
    c.accounts.extend(ME, 30, tgbot.now())
    c.app.bot_data["admin"] = ADMIN
    c.sent_docs = []

    async def send_document(chat_id, document, filename=None, caption=None, **k):
        c.sent_docs.append((chat_id, document.read(), filename, caption))
    c.app.bot.send_document = AsyncMock(side_effect=send_document)
    return c, unlocked


def test_an_unsupported_statement_goes_to_the_developer(tmp_path, monkeypatch):
    c, _ = customer(tmp_path, monkeypatch)
    c.run(tgbot.on_document, document=doc_for(b"%PDF-1.4 ORIGINAL", "tmb.pdf"))
    assert len(c.sent_docs) == 1
    chat, content, filename, caption = c.sent_docs[0]
    assert chat == ADMIN and content == b"%PDF-1.4 ORIGINAL" and filename == "tmb.pdf"
    assert str(ME) in caption and f"/notify {ME}" in caption
    assert "report soon" in c.said[-1] and "tmb.pdf" in c.said[-1]
    assert not any(c.user_data["session"].folder.iterdir()), "nothing is kept on the server"


def test_a_locked_one_goes_unlocked_and_the_password_never_travels(tmp_path, monkeypatch):
    c, unlocked = customer(tmp_path, monkeypatch, needs="Pw#123")
    c.run(tgbot.on_document, document=doc_for(b"%PDF-1.4 LOCKED", "kvb.pdf"))
    c.run(tgbot.on_text, text="Pw#123")
    assert unlocked == ["Pw#123"]
    _, content, _, caption = c.sent_docs[0]
    assert content == b"%PDF-1.4 UNLOCKED" and "Pw#123" not in caption
    assert [p.name for p in c.user_data["session"].folder.iterdir()] == [], "the unlocked copy is deleted too"


def test_unreadable_layouts_are_sent_too(tmp_path, monkeypatch):
    c, _ = customer(tmp_path, monkeypatch, outcome_status=service.UNREADABLE)
    c.run(tgbot.on_document, document=doc_for(b"%PDF-1.4 X", "odd.pdf"))
    assert len(c.sent_docs) == 1


def test_a_file_that_is_not_a_pdf_is_not_sent(tmp_path, monkeypatch):
    c, _ = customer(tmp_path, monkeypatch, outcome_status=service.UNREADABLE)
    c.run(tgbot.on_document, document=doc_for(b"hello, not a pdf", "fake.pdf"))
    assert not c.sent_docs and "developer" not in c.said[-1]


def test_the_developers_own_failed_files_are_not_sent_to_himself(tmp_path, monkeypatch):
    c, _ = customer(tmp_path, monkeypatch)
    c.app.bot_data["admin"] = ME
    c.run(tgbot.on_document, document=doc_for(b"%PDF-1.4 X", "tmb.pdf"))
    assert not c.sent_docs


def test_without_a_developer_set_the_customer_gets_the_plain_message(tmp_path, monkeypatch):
    c, _ = customer(tmp_path, monkeypatch)
    c.app.bot_data["admin"] = None
    c.run(tgbot.on_document, document=doc_for(b"%PDF-1.4 X", "tmb.pdf"))
    assert not c.sent_docs and "developer" not in c.said[-1] and "format does not exist" in c.said[-1]


def test_if_sending_fails_the_customer_is_not_told_it_was_sent(tmp_path, monkeypatch, caplog):
    c, _ = customer(tmp_path, monkeypatch)
    c.app.bot.send_document = AsyncMock(side_effect=NetworkError("down"))
    caplog.set_level(logging.INFO)
    c.run(tgbot.on_document, document=doc_for(b"%PDF-1.4 X", "SIRAJ MILK.pdf"))
    assert "developer" not in c.said[-1] and "SIRAJ" not in caplog.text


def test_notify_tells_the_customer_their_format_now_works(tmp_path, monkeypatch):
    c, _ = customer(tmp_path, monkeypatch)
    o = PayChat(tmp_path, user_id=OWNER, accounts=c.accounts)
    o.args = [str(ME)]
    o.run(tgbot.notify)
    assert o.pushed and o.pushed[0][0] == ME and "works" in o.pushed[0][1] and str(ME) in o.said[-1]


def test_notify_is_owner_only(tmp_path, monkeypatch):
    c, _ = customer(tmp_path, monkeypatch)
    c.args = ["123"]
    c.run(tgbot.notify)
    assert not c.pushed


def test_policy_explains_manual_review():
    assert "full unlocked PDF" in tgbot.PRIVACY
    assert "StatementSense operator" in tgbot.PRIVACY
    assert "developer" not in tgbot.PRIVACY.lower()


def test_save_unlocked_makes_a_copy_that_opens_without_a_password(tmp_path):
    import pdfplumber
    for name, password in load_passwords().items():
        path = find_statement(name)
        if path is None or not password:
            continue
        try:
            with pdfplumber.open(path, password="") as pdf:
                len(pdf.pages)
            continue  # not locked
        except Exception:
            pass
        out = tmp_path / "open.pdf"
        save_unlocked(path, password, out)
        with pdfplumber.open(out, password="") as pdf:
            assert len(pdf.pages) > 0
        return
    pytest.skip("no private locked statement with a known password")
