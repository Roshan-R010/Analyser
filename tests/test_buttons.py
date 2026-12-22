"""Buttons instead of typed commands: the menu under the chat, and tap buttons under messages."""
from __future__ import annotations

import asyncio
from datetime import datetime

from telegram import Chat as TgChat
from telegram import Message, ReplyKeyboardMarkup, Update, User
from test_billing_bot import OWNER, PayChat, fake_reading

from analyser import service
from analyser.frontends import tgbot


def menu_texts(markup) -> list[str]:
    return [b.text for row in markup.keyboard for b in row]


def inline_data(c, i=-1) -> list[str]:
    return [b.callback_data for b in c.buttons(i)]


def test_welcome_puts_the_menu_under_the_chat(tmp_path):
    c = PayChat(tmp_path, user_id=OWNER)
    c.run(tgbot.start)
    m = c.markups[-1]
    assert isinstance(m, ReplyKeyboardMarkup)
    assert menu_texts(m) == [tgbot.MENU_REPORT, tgbot.MENU_CLEAR, tgbot.MENU_PLAN, tgbot.MENU_TEAM,
                             tgbot.MENU_HELP, tgbot.MENU_TERMS, tgbot.MENU_PRIVACY]


def test_terms_are_optional_and_public_before_payment(tmp_path):
    c = PayChat(tmp_path)
    c.run(tgbot.start)
    assert all("Customer agreement" not in text for text in c.said)
    c.run(tgbot.on_menu, text=tgbot.MENU_TERMS)
    text = c.said[-1]
    assert len(text) < 4096
    for phrase in ("Customer agreement", "Cancellation and refunds", "Report accuracy", "/privacy",
                   "2 days (48 hours)", "zero or one report"):
        assert phrase in text
    c.run(tgbot.terms)
    assert c.said[-1] == text and not c.rp.links


def test_menu_make_report_works_like_the_command(tmp_path):
    c = PayChat(tmp_path, user_id=OWNER)
    c.run(tgbot.on_menu, text=tgbot.MENU_REPORT)
    assert "at least one statement" in c.said[-1].lower()


def test_menu_help_and_my_plan(tmp_path):
    c = PayChat(tmp_path, user_id=OWNER)
    c.run(tgbot.on_menu, text=tgbot.MENU_HELP)
    assert c.said[-1] == tgbot.HELP
    c.run(tgbot.on_menu, text=tgbot.MENU_PLAN)
    assert "owner" in c.said[-1].lower()


def test_start_over_while_a_password_is_awaited_is_not_taken_as_the_password(tmp_path, monkeypatch):
    seen = []

    def locked(path, password=None):
        seen.append(password)
        return service.FileOutcome(service.NEEDS_PASSWORD, path.name, "locked")
    monkeypatch.setattr(tgbot.service, "read_file", locked)
    f = tmp_path / "s.pdf"
    f.write_bytes(b"%PDF-1.4")
    c = PayChat(tmp_path, user_id=OWNER)
    c.send_pdf(f)
    assert c.user_data["session"].waiting
    c.run(tgbot.on_menu, text=tgbot.MENU_CLEAR)
    assert seen == [None] and "session" not in c.user_data and not c.deleted


def tg_update(text: str) -> Update:
    user = User(id=OWNER, first_name="a", is_bot=False)
    msg = Message(message_id=1, date=datetime.now(), chat=TgChat(id=OWNER, type="private"), text=text, from_user=user)
    return Update(update_id=1, message=msg)


def test_menu_taps_reach_the_menu_handler_before_the_password_handler():
    app = tgbot.build_app("123:abc", {OWNER})
    for text, expected in [(tgbot.MENU_CLEAR, tgbot.on_menu), (tgbot.MENU_PRIVACY, tgbot.on_menu),
                           (tgbot.MENU_TERMS, tgbot.on_menu), ("my-password", tgbot.on_text)]:
        first = next(h for h in app.handlers[0] if h.check_update(tg_update(text)))
        assert first.callback is expected, text


def test_a_read_statement_offers_make_report_and_add_another(tmp_path, monkeypatch):
    f = fake_reading(monkeypatch, tmp_path)
    c = PayChat(tmp_path, user_id=OWNER)
    c.send_pdf(f)
    assert "✓" in c.said[-1] and inline_data(c) == ["report", "more"]
    assert "/report" not in c.said[-1], "nobody should have to type commands"


def test_tapping_make_report_sends_the_report(tmp_path, monkeypatch):
    f = fake_reading(monkeypatch, tmp_path)
    c = PayChat(tmp_path, user_id=OWNER)
    c.send_pdf(f)
    c.tap("report")
    assert c.documents and c.documents[0][0] == b"%PDF" and "session" not in c.user_data


def test_tapping_make_report_still_needs_a_plan(tmp_path, monkeypatch):
    c = PayChat(tmp_path)  # not an owner, never paid
    c.tap("report")
    assert not c.documents and c.buttons()[0].callback_data.startswith("pay:")


def test_add_another_asks_for_the_next_pdf(tmp_path):
    c = PayChat(tmp_path, user_id=OWNER)
    c.tap("more")
    assert "next statement" in c.said[-1].lower()


def test_paying_hands_over_the_menu(tmp_path):
    c = PayChat(tmp_path)
    c.tap("pay:essential")
    c.rp.pay("plink_1")
    asyncio.run(tgbot.check_payments(c.app))
    assert isinstance(c.pushed[0][2], ReplyKeyboardMarkup)


def test_no_message_tells_people_to_type_a_command():
    import inspect
    src = inspect.getsource(tgbot)
    for typed in ('Send /report', 'or /clear)', 'Send /report.'):
        assert typed not in src, typed
