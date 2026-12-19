"""Paying for the bot: paywall, Pay and I've-paid buttons, the background check, expiry, cap, /grant."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from test_tgbot import Chat

from analyser import service
from analyser.accounts import DAY, Accounts, Plan
from analyser.frontends import tgbot
from analyser.frontends.razorpay import PaymentLink, RazorpayError

T0 = 1_800_000_000
OWNER, ME = 7, 50


class FakeRazorpay:
    test_mode = True

    def __init__(self):
        self.links: dict[str, PaymentLink] = {}
        self.notes: dict[str, dict] = {}
        self.down = False

    async def create_link(self, *, amount_paise, description, reference_id, expire_by, notes):
        if self.down:
            raise RazorpayError("Razorpay unreachable")
        lid = f"plink_{len(self.links) + 1}"
        self.links[lid] = PaymentLink(lid, f"https://rzp.io/{lid}", "created", amount_paise, 0)
        self.notes[lid] = notes
        return self.links[lid]

    async def fetch_link(self, link_id):
        if self.down:
            raise RazorpayError("Razorpay unreachable")
        return self.links[link_id]

    def pay(self, link_id, amount=None):
        l = self.links[link_id]
        self.links[link_id] = replace(l, status="paid", amount_paid=l.amount if amount is None else amount)

    def expire(self, link_id):
        self.links[link_id] = replace(self.links[link_id], status="expired")


class PayChat(Chat):
    """A chat with billing switched on; records buttons, pushed messages and the clock."""

    def __init__(self, tmp_path, user_id=ME, plan=None, razorpay="fake", accounts=None, rp=None):
        super().__init__(user_id=user_id, allowed=(OWNER,))
        self.rp = FakeRazorpay() if razorpay == "fake" and rp is None else rp
        self.accounts = accounts or Accounts(tmp_path / "users.db")
        self.app.bot_data.update(accounts=self.accounts, razorpay=self.rp, plan=plan or Plan())
        self.markups, self.pushed = [], []
        self.app.bot = SimpleNamespace(send_message=AsyncMock(
            side_effect=lambda chat_id, text, **k: self.pushed.append((chat_id, text, k.get("reply_markup")))))
        self.args = []

    @property
    def context(self):
        return SimpleNamespace(user_data=self.user_data, application=self.app, bot=self.app.bot, args=self.args)

    def _update(self, text=None, document=None):
        u = super()._update(text=text, document=document)
        u.message.reply_text = AsyncMock(side_effect=self._reply)
        return u

    def _reply(self, text, **k):
        self.said.append(text)
        self.markups.append(k.get("reply_markup"))

    def tap(self, data):
        msg = MagicMock()
        msg.reply_text = AsyncMock(side_effect=self._reply)
        msg.reply_document = AsyncMock(side_effect=self._document)
        q = SimpleNamespace(data=data, answer=AsyncMock(), from_user=self.user, message=msg)
        update = SimpleNamespace(callback_query=q, message=None, effective_message=msg,
                                 effective_user=self.user, effective_chat=SimpleNamespace(send_action=AsyncMock()))
        asyncio.run(tgbot.on_button(update, self.context))

    def buttons(self, i=-1):
        m = self.markups[i]
        return [b for row in m.inline_keyboard for b in row] if m else []


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    t = {"now": T0}
    monkeypatch.setattr(tgbot, "now", lambda: t["now"])
    return t


def test_a_stranger_sees_the_price_and_a_pay_button(tmp_path):
    c = PayChat(tmp_path)
    c.run(tgbot.start)
    assert "₹2,000" in c.said[-1] and "30 days" in c.said[-1] and "100 reports" in c.said[-1]
    assert [b.callback_data for b in c.buttons()] == ["pay"]


def test_pay_makes_one_link_for_this_person_and_reuses_it(tmp_path):
    c = PayChat(tmp_path)
    c.tap("pay")
    urls = [b.url for b in c.buttons() if b.url]
    assert urls == ["https://rzp.io/plink_1"] and "check" in [b.callback_data for b in c.buttons()]
    assert c.rp.links["plink_1"].amount == 200000 and c.rp.notes["plink_1"] == {"tg_id": str(ME)}
    c.tap("pay")
    assert len(c.rp.links) == 1, "test mode allows only 30 links: an open one must be reused"


def test_ive_paid_before_paying_says_not_yet(tmp_path):
    c = PayChat(tmp_path)
    c.tap("pay")
    c.tap("check")
    assert "not received yet" in c.said[-1].lower()
    assert not c.accounts.access(ME, T0).active


def test_ive_paid_after_paying_unlocks_for_thirty_days(tmp_path):
    c = PayChat(tmp_path)
    c.tap("pay")
    c.rp.pay("plink_1")
    c.tap("check")
    assert "✓" in c.said[-1] and "Payment received" in c.said[-1]
    assert c.accounts.access(ME, T0).paid_until == T0 + 30 * DAY
    c.run(tgbot.on_text, text="hi")
    assert c.said[-1] == tgbot.HELP, "a paid person can use the bot"


def test_partial_payment_does_not_unlock(tmp_path):
    c = PayChat(tmp_path)
    c.tap("pay")
    c.rp.pay("plink_1", amount=100)
    c.tap("check")
    assert not c.accounts.access(ME, T0).active


def test_background_check_unlocks_and_tells_the_person_once(tmp_path):
    c = PayChat(tmp_path)
    c.tap("pay")
    c.rp.pay("plink_1")
    asyncio.run(tgbot.check_payments(c.app))
    asyncio.run(tgbot.check_payments(c.app))
    assert c.accounts.access(ME, T0).paid_until == T0 + 30 * DAY
    assert len(c.pushed) == 1 and c.pushed[0][0] == ME and "Payment received" in c.pushed[0][1]
    c.tap("check")
    assert "active until" in c.said[-1], "tapping after the background check just shows the plan"


def test_someone_elses_payment_never_unlocks_me(tmp_path):
    payer = PayChat(tmp_path, user_id=ME)
    other = PayChat(tmp_path, user_id=99, accounts=payer.accounts, rp=payer.rp)
    payer.tap("pay")
    payer.rp.pay("plink_1")
    other.tap("check")
    assert not payer.accounts.access(99, T0).active and "not received yet" in other.said[-1].lower()
    asyncio.run(tgbot.check_payments(payer.app))
    assert payer.accounts.access(ME, T0).active and not payer.accounts.access(99, T0).active
    assert [p[0] for p in payer.pushed] == [ME], "only the payer is told"


def test_expired_links_are_closed_by_the_background_check(tmp_path):
    c = PayChat(tmp_path)
    c.tap("pay")
    c.rp.expire("plink_1")
    asyncio.run(tgbot.check_payments(c.app))
    assert c.accounts.pending_links() == [] and not c.pushed


def test_when_the_plan_ends_the_bot_asks_to_renew(tmp_path, clock):
    c = PayChat(tmp_path)
    c.accounts.extend(ME, 30, T0)
    clock["now"] = T0 + 31 * DAY
    c.run(tgbot.on_text, text="hi")
    assert "ended on" in c.said[-1] and [b.callback_data for b in c.buttons()] == ["pay"]


def test_renewing_early_adds_to_the_end_date(tmp_path, clock):
    c = PayChat(tmp_path)
    c.accounts.extend(ME, 30, T0)
    clock["now"] = T0 + 25 * DAY
    c.tap("pay")
    c.rp.pay("plink_1")
    c.tap("check")
    assert c.accounts.access(ME, clock["now"]).paid_until == T0 + 60 * DAY


def test_razorpay_down_gives_a_plain_message(tmp_path):
    c = PayChat(tmp_path)
    c.rp.down = True
    c.tap("pay")
    assert "try again" in c.said[-1].lower() and not c.accounts.pending_links()


def test_without_razorpay_keys_the_bot_stays_private(tmp_path):
    c = PayChat(tmp_path, razorpay=None)
    c.run(tgbot.start)
    assert "private" in c.said[-1] and str(ME) in c.said[-1]
    c.tap("pay")
    assert "not open" in c.said[-1].lower()


def test_owner_is_free_and_my_plan_says_so(tmp_path):
    c = PayChat(tmp_path, user_id=OWNER)
    c.run(tgbot.on_text, text="hi")
    assert c.said[-1] == tgbot.HELP
    c.run(tgbot.plan_cmd)
    assert "owner" in c.said[-1].lower()


def test_my_plan_shows_days_and_reports_left(tmp_path):
    c = PayChat(tmp_path)
    c.accounts.extend(ME, 30, T0)
    c.accounts.record_report(ME, T0)
    c.run(tgbot.plan_cmd)
    assert "1 of 100" in c.said[-1] and "active until" in c.said[-1]


def fake_reading(monkeypatch, tmp_path):
    monkeypatch.setattr(tgbot.service, "read_file",
                        lambda path, password=None: service.FileOutcome(service.OK, path.name, "balance ok"))

    def make_report(loaded, out):
        out.write_bytes(b"%PDF-1.4 report")
        return service.ReportResult(out, "Checks: ok", True)
    monkeypatch.setattr(tgbot.service, "make_report", make_report)
    f = tmp_path / "s.pdf"
    f.write_bytes(b"%PDF-1.4")
    return f


def test_a_sent_report_is_counted(tmp_path, monkeypatch):
    f = fake_reading(monkeypatch, tmp_path)
    c = PayChat(tmp_path)
    c.accounts.extend(ME, 30, T0)
    c.send_pdf(f)
    c.run(tgbot.report)
    assert c.documents and c.accounts.reports_used(ME, T0) == 1


def test_the_report_cap_stops_the_next_report(tmp_path, monkeypatch):
    f = fake_reading(monkeypatch, tmp_path)
    c = PayChat(tmp_path, plan=Plan(report_cap=1))
    c.accounts.extend(ME, 30, T0)
    c.accounts.record_report(ME, T0)
    c.send_pdf(f)
    c.run(tgbot.report)
    assert not c.documents and "1 reports" in c.said[-1]


def test_owner_has_no_cap(tmp_path, monkeypatch):
    f = fake_reading(monkeypatch, tmp_path)
    c = PayChat(tmp_path, user_id=OWNER, plan=Plan(report_cap=0))
    c.send_pdf(f)
    c.run(tgbot.report)
    assert c.documents


def test_owner_can_grant_free_days(tmp_path):
    c = PayChat(tmp_path, user_id=OWNER)
    c.args = ["55", "7"]
    c.run(tgbot.grant)
    assert c.accounts.access(55, T0).paid_until == T0 + 7 * DAY
    assert c.pushed and c.pushed[0][0] == 55 and "7 days" in c.pushed[0][1]
    assert "55" in c.said[-1]


def test_grant_is_owner_only_and_checks_its_input(tmp_path):
    c = PayChat(tmp_path, user_id=ME)
    c.args = [str(ME), "365"]
    c.run(tgbot.grant)
    assert not c.accounts.access(ME, T0).active
    o = PayChat(tmp_path, user_id=OWNER, accounts=c.accounts)
    o.args = ["abc"]
    o.run(tgbot.grant)
    assert "/grant" in o.said[-1]


def test_a_reminder_goes_out_three_days_before_the_end_once(tmp_path, clock):
    c = PayChat(tmp_path)
    until = c.accounts.extend(ME, 30, T0)
    clock["now"] = until - 2 * DAY
    asyncio.run(tgbot.send_reminders(c.app))
    asyncio.run(tgbot.send_reminders(c.app))
    assert len(c.pushed) == 1 and c.pushed[0][0] == ME and "ends on" in c.pushed[0][1]


def test_settings_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("PLAN_PRICE_INR", "2500")
    monkeypatch.setenv("PLAN_REPORT_CAP", "100")
    monkeypatch.delenv("PLAN_DAYS", raising=False)
    assert tgbot.plan_from_env() == Plan(price_inr=2500, days=30, report_cap=100)


def test_the_payment_check_runs_in_the_background_and_stops_with_the_bot(tmp_path, monkeypatch):
    monkeypatch.setattr(tgbot, "PAYMENT_CHECK_EVERY", 0.01)
    c = PayChat(tmp_path)
    c.tap("pay")
    c.rp.pay("plink_1")

    async def run():
        await tgbot._start_billing(c.app)
        for _ in range(100):
            if c.pushed:
                break
            await asyncio.sleep(0.01)
        task = c.app.bot_data["billing_task"]
        await tgbot._stop_billing(c.app)
        await asyncio.sleep(0)
        return task
    task = asyncio.run(run())
    assert c.pushed and "Payment received" in c.pushed[0][1]
    assert task.cancelled() or task.done()


def test_startup_with_payments_on_survives_a_console_without_the_rupee_sign(monkeypatch):
    """Windows consoles (cp1252) cannot print ₹: the start-up lines once crashed the bot there."""
    import io
    import sys
    console = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", console)
    monkeypatch.setattr(tgbot, "load_env_file", lambda path: None)
    monkeypatch.setattr(tgbot, "Accounts", lambda path: None)
    for k, v in {"TELEGRAM_BOT_TOKEN": "123:abc", "ALLOWED_USERS": "", "ADMIN_ID": "",
                 "RAZORPAY_KEY_ID": "rzp_test_x", "RAZORPAY_KEY_SECRET": "s"}.items():
        monkeypatch.setenv(k, v)
    started = []
    monkeypatch.setattr(tgbot, "build_app", lambda *a, **k: SimpleNamespace(run_polling=lambda **kw: started.append(a)))
    assert tgbot.main() == 0 and started
    console.flush()
    out = console.buffer.getvalue().decode("cp1252")
    assert "Payments on (TEST mode)" in out and "2,000" in out
