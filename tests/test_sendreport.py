"""/sendreport: once a statement the bot could not read works, the owner replies /sendreport to the copy
the bot forwarded, and the customer gets the report. Free: it does not use one of their reports."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from test_billing_bot import ME, OWNER, PayChat

from analyser import service
from analyser.frontends import tgbot

CAPTION = f"Unsupported statement from {ME}\nrejected: ...\nWhen it works, reply /sendreport to this message"


def owner(tmp_path, monkeypatch, status=service.OK):
    c = PayChat(tmp_path, user_id=OWNER)
    c.app.bot_data["admin"] = OWNER
    c.accounts.extend(ME, 30, tgbot.now(), plan="starter")
    c.accounts.add_forward(OWNER, FORWARDED, tgbot.now() + tgbot.FORWARD_KEEP, customer_id=ME)
    c.read_paths, c.to_customer = [], []

    def read_file(path, password=None, **k):
        c.read_paths.append(Path(path))
        assert Path(path).read_bytes() == b"%PDF-1.4 FORWARDED"
        return service.FileOutcome(status, "statement.pdf", "FEDERAL · 846 entries", loaded=object())

    def make_report(loaded, out):
        Path(out).write_bytes(b"%PDF-1.4 REPORT")
        return service.ReportResult(pdf=Path(out), summary="VISTA · money in 1,000", all_checks_ok=True)

    monkeypatch.setattr(tgbot.service, "read_file", read_file)
    monkeypatch.setattr(tgbot.service, "make_report", make_report)

    async def send_document(chat_id, document, filename=None, caption=None, **k):
        c.to_customer.append((chat_id, document.read(), filename, caption))
    c.app.bot.send_document = AsyncMock(side_effect=send_document)
    return c


FORWARDED = 4242  # message id of the statement the bot forwarded to the owner


def reply_sendreport(c, caption=CAPTION, args=(), document=True, message_id=FORWARDED):
    async def download(dest):
        Path(dest).write_bytes(b"%PDF-1.4 FORWARDED")
    doc = SimpleNamespace(file_name="statement.pdf", get_file=AsyncMock(
        return_value=SimpleNamespace(download_to_drive=download))) if document else None
    update = c._update(text="/sendreport")
    update.message.reply_to_message = (SimpleNamespace(document=doc, caption=caption, message_id=message_id)
                                       if caption is not None else None)
    c.args = list(args)
    asyncio.run(tgbot.sendreport(update, c.context))


def test_the_customer_gets_the_report_and_it_uses_none_of_their_reports(tmp_path, monkeypatch):
    c = owner(tmp_path, monkeypatch)
    before = c.accounts.access(ME, tgbot.now()).reports_used
    reply_sendreport(c)
    assert len(c.to_customer) == 1
    chat, content, filename, caption = c.to_customer[0]
    assert chat == ME and content == b"%PDF-1.4 REPORT" and filename.endswith(".pdf")
    assert "report" in caption.lower()
    assert c.accounts.access(ME, tgbot.now()).reports_used == before, "free"
    assert str(ME) in c.said[-1] and "sent" in c.said[-1].lower()
    assert not any(p.exists() for p in c.read_paths), "the statement and the report are deleted"


def test_a_statement_that_still_does_not_read_sends_nothing(tmp_path, monkeypatch):
    c = owner(tmp_path, monkeypatch, status=service.REJECTED)
    reply_sendreport(c)
    assert not c.to_customer
    assert "nothing was sent" in c.said[-1].lower()


def test_it_must_be_a_reply_to_the_forwarded_pdf(tmp_path, monkeypatch):
    c = owner(tmp_path, monkeypatch)
    reply_sendreport(c, caption=None)
    assert not c.to_customer and "reply" in c.said[-1].lower()


def test_it_goes_to_whoever_sent_that_pdf_not_to_the_caption(tmp_path, monkeypatch):
    c = owner(tmp_path, monkeypatch)
    reply_sendreport(c, caption="Unsupported statement from 999999")  # the stored sender wins
    assert [who for who, *_ in c.to_customer] == [ME]


def test_a_typed_id_that_is_not_the_sender_is_refused(tmp_path, monkeypatch):
    c = owner(tmp_path, monkeypatch)
    reply_sendreport(c, args=["999999"])
    assert not c.to_customer
    assert str(ME) in c.said[-1] and "nothing was sent" in c.said[-1].lower()


def test_a_pdf_forwarded_before_senders_were_kept_needs_the_id_typed(tmp_path, monkeypatch):
    c = owner(tmp_path, monkeypatch)
    reply_sendreport(c, message_id=1)  # no record of this one
    assert not c.to_customer and f"/sendreport {ME}" in c.said[-1], "it says which id the caption names"
    reply_sendreport(c, message_id=1, args=[str(ME)])
    assert [who for who, *_ in c.to_customer] == [ME]


def test_end_to_end_the_forwarded_pdf_remembers_its_sender(tmp_path, monkeypatch):
    from test_forward import customer
    from test_privacy import doc_for
    c, _ = customer(tmp_path, monkeypatch)

    async def send_document(chat_id, document, filename=None, caption=None, **k):
        c.sent_docs.append((chat_id, document.read(), filename, caption))
        return SimpleNamespace(message_id=777)
    c.app.bot.send_document = AsyncMock(side_effect=send_document)
    c.run(tgbot.on_document, document=doc_for(b"%PDF-1.4 ORIGINAL", "tmb.pdf"))
    assert c.accounts.forward_customer(OWNER, 777) == ME


def test_only_the_owner_can_use_it(tmp_path, monkeypatch):
    c = owner(tmp_path, monkeypatch)
    c.user.id = 12345
    reply_sendreport(c)
    assert not c.to_customer and not c.said


def test_the_forwarded_caption_says_how_to_send_the_report(tmp_path, monkeypatch):
    from test_forward import customer
    from test_privacy import doc_for
    c, _ = customer(tmp_path, monkeypatch)
    c.run(tgbot.on_document, document=doc_for(b"%PDF-1.4 ORIGINAL", "tmb.pdf"))
    assert "/sendreport" in c.sent_docs[0][3]


def test_the_customer_is_told_the_report_comes_within_an_hour_or_two(tmp_path, monkeypatch):
    from test_forward import customer
    from test_privacy import doc_for
    c, _ = customer(tmp_path, monkeypatch)
    c.run(tgbot.on_document, document=doc_for(b"%PDF-1.4 ORIGINAL", "tmb.pdf"))
    assert "This format isn't supported. You'll get the report within an hour or two." in c.said[-1]
    assert "developer" not in c.said[-1] and "fixed" not in c.said[-1]
