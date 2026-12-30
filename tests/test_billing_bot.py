"""Paying for the bot: paywall, Pay and I've-paid buttons, the background check, expiry, cap, /grant."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from test_tgbot import Chat

from analyser import service
from analyser.accounts import DAY, PLANS, Accounts, Plan, plan_of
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
        self.cancel_fails = False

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

    async def cancel_link(self, link_id):
        if self.cancel_fails:
            raise RazorpayError("Razorpay said 400: cannot cancel a paid link")
        self.links[link_id] = replace(self.links[link_id], status="cancelled")
        return self.links[link_id]

    def expire(self, link_id):
        self.links[link_id] = replace(self.links[link_id], status="expired")


class PayChat(Chat):
    """A chat with billing switched on; records buttons, pushed messages and the clock."""

    def __init__(self, tmp_path, user_id=ME, plans=None, razorpay="fake", accounts=None, rp=None):
        super().__init__(user_id=user_id, allowed=(OWNER,))
        self.rp = FakeRazorpay() if razorpay == "fake" and rp is None else rp
        self.accounts = accounts or Accounts(tmp_path / "users.db", plans=plans or PLANS)
        self.app.bot_data.update(accounts=self.accounts, razorpay=self.rp, plans=plans or PLANS)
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

    def tap(self, data, answer=None):
        msg = MagicMock()
        msg.reply_text = AsyncMock(side_effect=self._reply)
        msg.reply_document = AsyncMock(side_effect=self._document)
        q = SimpleNamespace(data=data, answer=answer or AsyncMock(), from_user=self.user, message=msg)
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


def test_a_stranger_sees_the_three_plans_as_buttons(tmp_path):
    c = PayChat(tmp_path)
    c.run(tgbot.start)
    assert "30 days" in c.said[-1]
    assert [b.callback_data for b in c.buttons()] == ["pay:starter", "pay:essential", "pay:volume"]
    labels = " ".join(b.text for b in c.buttons())
    for price, reports in [("₹699", "20 reports"), ("₹1,499", "50 reports"), ("₹2,499", "100 reports")]:
        assert price in labels and reports in labels


def test_pay_makes_one_link_for_this_person_and_reuses_it(tmp_path):
    c = PayChat(tmp_path)
    c.tap("pay:essential")
    urls = [b.url for b in c.buttons() if b.url]
    assert urls == ["https://rzp.io/plink_1"] and "check" in [b.callback_data for b in c.buttons()]
    assert c.rp.links["plink_1"].amount == 149900 and c.rp.notes["plink_1"] == {"tg_id": str(ME)}
    c.tap("pay:essential")
    assert len(c.rp.links) == 1, "test mode allows only 30 links: an open one must be reused"


def test_ive_paid_before_paying_says_not_yet(tmp_path):
    c = PayChat(tmp_path)
    c.tap("pay:essential")
    c.tap("check")
    assert "not received yet" in c.said[-1].lower()
    assert not c.accounts.access(ME, T0).active


def test_ive_paid_after_paying_unlocks_for_thirty_days(tmp_path):
    c = PayChat(tmp_path)
    c.tap("pay:essential")
    c.rp.pay("plink_1")
    c.tap("check")
    assert "✓" in c.said[-2] and "Payment received" in c.said[-2]
    assert "?start=join_" in c.said[-1], "then the team invite link"
    assert c.accounts.access(ME, T0).paid_until == T0 + 30 * DAY
    c.run(tgbot.on_text, text="hi")
    assert c.said[-1] == tgbot.HELP, "a paid person can use the bot"


def test_partial_payment_does_not_unlock(tmp_path):
    c = PayChat(tmp_path)
    c.tap("pay:essential")
    c.rp.pay("plink_1", amount=100)
    c.tap("check")
    assert not c.accounts.access(ME, T0).active


def test_background_check_unlocks_and_tells_the_person_once(tmp_path):
    c = PayChat(tmp_path)
    c.tap("pay:essential")
    c.rp.pay("plink_1")
    asyncio.run(tgbot.check_payments(c.app))
    asyncio.run(tgbot.check_payments(c.app))
    assert c.accounts.access(ME, T0).paid_until == T0 + 30 * DAY
    assert len(c.pushed) == 2 and c.pushed[0][0] == ME and "Payment received" in c.pushed[0][1]
    assert c.pushed[1][0] == ME and "?start=join_" in c.pushed[1][1], "then the team invite link"
    c.tap("check")
    assert "active until" in c.said[-1], "tapping after the background check just shows the plan"


def test_someone_elses_payment_never_unlocks_me(tmp_path):
    payer = PayChat(tmp_path, user_id=ME)
    other = PayChat(tmp_path, user_id=99, accounts=payer.accounts, rp=payer.rp)
    payer.tap("pay:essential")
    payer.rp.pay("plink_1")
    other.tap("check")
    assert not payer.accounts.access(99, T0).active and "not received yet" in other.said[-1].lower()
    asyncio.run(tgbot.check_payments(payer.app))
    assert payer.accounts.access(ME, T0).active and not payer.accounts.access(99, T0).active
    assert {p[0] for p in payer.pushed} == {ME}, "only the payer is told"


def test_expired_links_are_closed_by_the_background_check(tmp_path):
    c = PayChat(tmp_path)
    c.tap("pay:essential")
    c.rp.expire("plink_1")
    asyncio.run(tgbot.check_payments(c.app))
    assert c.accounts.pending_links() == [] and not c.pushed


def test_when_the_plan_ends_the_bot_asks_to_renew(tmp_path, clock):
    c = PayChat(tmp_path)
    c.accounts.extend(ME, 30, T0)
    clock["now"] = T0 + 31 * DAY
    c.run(tgbot.on_text, text="hi")
    assert "ended on" in c.said[-1] and [b.callback_data for b in c.buttons()] == ["pay:starter", "pay:essential", "pay:volume"]


def test_renewing_in_the_last_three_days_adds_to_the_end_date(tmp_path, clock):
    c = PayChat(tmp_path)
    c.accounts.extend(ME, 30, T0)
    clock["now"] = T0 + 28 * DAY
    c.tap("pay:essential")
    c.rp.pay("plink_1")
    c.tap("check")
    assert c.accounts.access(ME, clock["now"]).paid_until == T0 + 60 * DAY


def test_razorpay_down_gives_a_plain_message(tmp_path):
    c = PayChat(tmp_path)
    c.rp.down = True
    c.tap("pay:essential")
    assert "try again" in c.said[-1].lower() and not c.accounts.pending_links()


def test_without_razorpay_keys_the_bot_stays_private(tmp_path):
    c = PayChat(tmp_path, razorpay=None)
    c.run(tgbot.start)
    assert "private" in c.said[-1] and str(ME) in c.said[-1]
    c.tap("pay:essential")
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
    assert "1 of 50" in c.said[-1] and "active until" in c.said[-1]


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
    c = PayChat(tmp_path, plans=(Plan(report_cap=1),))
    c.accounts.extend(ME, 30, T0)
    c.accounts.record_report(ME, T0)
    c.send_pdf(f)
    c.run(tgbot.report)
    assert not c.documents and "1 reports" in c.said[-1]


def test_owner_has_no_cap(tmp_path, monkeypatch):
    f = fake_reading(monkeypatch, tmp_path)
    c = PayChat(tmp_path, user_id=OWNER, plans=(Plan(report_cap=0),))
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


def test_the_three_plans():
    assert [(p.id, p.name, p.price_inr, p.days, p.report_cap) for p in PLANS] == [
        ("starter", "Starter", 699, 30, 20), ("essential", "Pro", 1499, 30, 50),
        ("volume", "Business", 2499, 30, 100)]


def test_the_payment_check_runs_in_the_background_and_stops_with_the_bot(tmp_path, monkeypatch):
    monkeypatch.setattr(tgbot, "PAYMENT_CHECK_EVERY", 0.01)
    c = PayChat(tmp_path)
    c.tap("pay:essential")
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
    assert "Payments on (TEST mode)" in out and "1,499" in out


# ---------------------------------------------------------------- three plans

def test_pay_shows_the_plans_to_pick_from(tmp_path):
    c = PayChat(tmp_path)
    c.tap("pay")
    assert [b.callback_data for b in c.buttons()] == ["pay:starter", "pay:essential", "pay:volume"]
    assert not c.rp.links, "no link until a plan is picked"


def test_paying_for_starter_gives_starter_and_its_cap(tmp_path):
    c = PayChat(tmp_path)
    c.tap("pay:starter")
    assert c.rp.links["plink_1"].amount == 69900 and "₹699" in c.said[-1] and "Starter" in c.said[-1]
    c.rp.pay("plink_1")
    c.tap("check")
    assert "Starter" in c.said[-2]
    c.run(tgbot.plan_cmd)
    assert "Starter" in c.said[-1] and "0 of 20" in c.said[-1]


def test_each_plans_report_cap_applies(tmp_path, monkeypatch):
    f = fake_reading(monkeypatch, tmp_path)
    c = PayChat(tmp_path)
    c.accounts.extend(ME, 30, T0, plan="starter")
    for _ in range(20):
        c.accounts.record_report(ME, T0)
    c.send_pdf(f)
    c.run(tgbot.report)
    assert not c.documents and "20 reports" in c.said[-1]
    c.accounts.extend(ME, 30, T0, plan="volume")
    c.run(tgbot.report)
    assert c.documents, "on Business the cap is 100"


def test_an_open_link_is_reused_only_for_the_same_plan(tmp_path):
    c = PayChat(tmp_path)
    c.tap("pay:starter")
    c.tap("pay:starter")
    c.tap("pay:volume")
    assert [l.amount for l in c.rp.links.values()] == [69900, 249900]


def test_an_upgrade_starts_now_for_30_days_and_keeps_unused_reports(tmp_path, clock):
    c = PayChat(tmp_path)
    c.accounts.extend(ME, 30, T0, plan="starter")
    for _ in range(15):
        c.accounts.record_report(ME, T0 + DAY)
    clock["now"] = T0 + 10 * DAY
    c.tap("pay:volume")
    c.rp.pay("plink_1")
    c.tap("check")
    acc = c.accounts.access(ME, clock["now"])
    assert acc.plan == "volume" and acc.paid_until == T0 + 40 * DAY
    assert acc.reports_left == 105, "100 new + 5 unused from Starter"


def test_the_paid_amount_must_be_the_plans_price(tmp_path):
    c = PayChat(tmp_path)
    c.tap("pay:volume")
    c.rp.pay("plink_1", amount=69900)  # the Starter price paid on a Business link
    c.tap("check")
    assert not c.accounts.access(ME, T0).active


def test_a_reminder_offers_the_same_plan(tmp_path, clock):
    c = PayChat(tmp_path)
    until = c.accounts.extend(ME, 30, T0, plan="volume")
    clock["now"] = until - 2 * DAY
    asyncio.run(tgbot.send_reminders(c.app))
    _, text, buttons = c.pushed[0]
    assert "Business" in text and [b.callback_data for row in buttons.inline_keyboard for b in row] == ["pay:volume"]


def test_grant_takes_the_names_customers_see(tmp_path):
    c = PayChat(tmp_path, user_id=OWNER)
    for name, plan, reports in (("pro", "essential", 50), ("Business", "volume", 100), ("volume", "volume", 100)):
        c.accounts = c.app.bot_data["accounts"] = Accounts(tmp_path / f"{name}.db", plans=PLANS)
        c.args = ["55", "30", name]
        c.run(tgbot.grant)
        acc = c.accounts.access(55, tgbot.now())
        assert (acc.plan, acc.reports_left) == (plan, reports), name


def test_grant_can_name_a_plan_and_defaults_to_essential(tmp_path):
    c = PayChat(tmp_path, user_id=OWNER)
    c.args = ["55", "7", "volume"]
    c.run(tgbot.grant)
    c.args = ["56", "7"]
    c.run(tgbot.grant)
    assert c.accounts.access(55, T0).plan == "volume" and c.accounts.access(56, T0).plan == "essential"


def test_someone_who_paid_before_plans_existed_counts_as_essential(tmp_path):
    import sqlite3
    db = tmp_path / "old.db"
    with sqlite3.connect(db) as old:  # the database as it was before plans
        old.executescript("create table users (tg_id integer primary key, paid_until integer, reminded_until integer);"
                          f"insert into users values ({ME}, {T0 + 10 * DAY}, null);")
    c = PayChat(tmp_path, accounts=Accounts(db))
    c.run(tgbot.plan_cmd)
    assert "Pro" in c.said[-1] and "of 60" in c.said[-1]


# ---------------------------------------------------------------- one plan at a time

def test_out_of_reports_the_bot_offers_every_plan(tmp_path, monkeypatch):
    f = fake_reading(monkeypatch, tmp_path)
    c = PayChat(tmp_path)
    c.accounts.extend(ME, 30, T0, plan="starter")
    for _ in range(20):
        c.accounts.record_report(ME, T0)
    c.send_pdf(f)
    c.run(tgbot.report)
    assert "all 20 reports" in c.said[-1] and "Starter" in c.said[-1]
    assert [b.callback_data for b in c.buttons()] == ["pay:starter", "pay:essential", "pay:volume"]


def test_buying_starter_again_after_using_it_up_gives_reports_at_once(tmp_path, monkeypatch, clock):
    f = fake_reading(monkeypatch, tmp_path)
    c = PayChat(tmp_path)
    c.accounts.extend(ME, 30, T0, plan="starter")
    for _ in range(20):
        c.accounts.record_report(ME, T0)
    clock["now"] = T0 + 10 * DAY
    c.tap("pay:starter")
    c.rp.pay("plink_1")
    c.tap("check")
    c.send_pdf(f)
    c.run(tgbot.report)
    assert c.documents


def test_with_reports_left_my_plan_offers_only_upgrades(tmp_path):
    c = PayChat(tmp_path)
    c.accounts.extend(ME, 30, T0, plan="starter")
    c.run(tgbot.plan_cmd)
    assert [b.callback_data for b in c.buttons()] == ["pay:essential", "pay:volume"]


def test_on_the_biggest_plan_with_reports_left_nothing_is_offered_yet(tmp_path):
    c = PayChat(tmp_path)
    c.accounts.extend(ME, 30, T0, plan="volume")
    c.run(tgbot.plan_cmd)
    assert c.buttons() == [] and "3 days" in c.said[-1]


def test_a_second_plan_cannot_be_bought_while_one_has_reports_left(tmp_path):
    c = PayChat(tmp_path)
    c.accounts.extend(ME, 30, T0, plan="essential")
    c.tap("pay:starter")
    assert not c.rp.links and "Pro" in c.said[-1]
    assert [b.callback_data for b in c.buttons()] == ["pay:volume"]


def test_once_one_payment_is_in_the_other_open_links_are_cancelled(tmp_path):
    c = PayChat(tmp_path)
    c.tap("pay:starter")
    c.tap("pay:essential")
    c.rp.pay("plink_2")
    c.tap("check")
    assert c.rp.links["plink_1"].status == "cancelled" and c.accounts.pending_links() == []


def test_a_payment_that_would_be_a_second_plan_is_not_added_and_the_owner_is_told(tmp_path):
    c = PayChat(tmp_path)
    c.app.bot_data["admin"] = OWNER
    c.tap("pay:essential")
    c.tap("pay:starter")
    c.rp.pay("plink_1")
    c.rp.pay("plink_2")
    c.rp.cancel_fails = True  # paid before the bot could cancel it
    c.tap("check")
    acc = c.accounts.access(ME, T0)
    assert acc.plan == "essential" and acc.reports_left == 50
    to_owner = [t for who, t, _ in c.pushed if who == OWNER]
    to_me = " ".join(c.said[-2:] + [t for who, t, _ in c.pushed if who == ME])
    refund = [t for t in to_owner if "refund" in t.lower()]
    assert refund and str(ME) in refund[0]
    assert "refund" in to_me.lower()


def test_grant_paid_sends_the_same_message_as_a_payment(tmp_path):
    c = PayChat(tmp_path, user_id=OWNER)
    c.args = ["55", "10", "volume", "paid"]
    c.run(tgbot.grant)
    assert c.accounts.access(55, T0).plan == "volume" and c.accounts.access(55, T0).paid_until == T0 + 10 * DAY
    who, text, _ = c.pushed[0]
    assert who == 55 and text == tgbot.paid_text(T0 + 10 * DAY, plan_of("volume"))
    assert c.pushed[1][0] == 55 and "?start=join_" in c.pushed[1][1], "like a payment, the invite link follows"
    assert "given" not in text


def test_grant_paid_works_without_naming_a_plan(tmp_path):
    c = PayChat(tmp_path, user_id=OWNER)
    c.args = ["55", "7", "PAID"]
    c.run(tgbot.grant)
    assert c.accounts.access(55, T0).plan == "essential" and "Payment received" in c.pushed[0][1]


def test_owner_can_revoke_a_plan_and_the_person_is_not_messaged(tmp_path):
    c = PayChat(tmp_path, user_id=OWNER)
    c.accounts.extend(55, 30, T0, plan="starter")
    c.args = ["55"]
    c.run(tgbot.revoke)
    assert not c.accounts.access(55, T0).active
    assert not c.pushed
    assert "55" in c.said[-1] and "ended" in c.said[-1]


def test_revoke_is_owner_only_and_checks_its_input(tmp_path):
    c = PayChat(tmp_path, user_id=ME)
    c.accounts.extend(55, 30, T0)
    c.args = ["55"]
    c.run(tgbot.revoke)
    assert c.accounts.access(55, T0).active
    o = PayChat(tmp_path, user_id=OWNER, accounts=c.accounts)
    o.args = ["abc"]
    o.run(tgbot.revoke)
    assert "/revoke" in o.said[-1]
    o.args = ["77"]
    o.run(tgbot.revoke)
    assert "no active plan" in o.said[-1]


def test_stats_are_for_the_admin_only(tmp_path):
    c = PayChat(tmp_path, user_id=OWNER)
    c.app.bot_data["admin"] = OWNER
    c.accounts.record_report(55, T0 - 60)
    c.run(tgbot.stats)
    assert "Reports" in c.said[-1] and "Today" in c.said[-1]
    other_owner = PayChat(tmp_path, user_id=ME, accounts=c.accounts)
    other_owner.app.bot_data["allowed"] = {ME, OWNER}
    other_owner.app.bot_data["admin"] = OWNER
    other_owner.run(tgbot.stats)
    assert not other_owner.said, "another owner is not the admin: no answer"


# ---------------------------------------------------------------- a report that never arrives is not counted

def test_an_unreadable_statement_uses_no_report(tmp_path, monkeypatch):
    monkeypatch.setattr(tgbot.service, "read_file",
                        lambda path, password=None: service.FileOutcome(service.REJECTED, path.name, "not supported"))
    c = PayChat(tmp_path)
    c.accounts.extend(ME, 30, T0)
    f = tmp_path / "s.pdf"
    f.write_bytes(b"%PDF-1.4")
    c.send_pdf(f)
    c.run(tgbot.report)
    assert not c.documents and c.accounts.reports_used(ME, T0) == 0


def test_a_report_that_breaks_while_being_made_uses_no_report(tmp_path, monkeypatch):
    fake_reading(monkeypatch, tmp_path)

    def broken(loaded, out):
        raise RuntimeError("boom")
    monkeypatch.setattr(tgbot.service, "make_report", broken)
    c = PayChat(tmp_path)
    c.accounts.extend(ME, 30, T0)
    c.send_pdf(tmp_path / "s.pdf")
    c.run(tgbot.report)
    assert not c.documents and c.accounts.reports_used(ME, T0) == 0


def test_a_report_whose_upload_fails_uses_no_report(tmp_path, monkeypatch):
    f = fake_reading(monkeypatch, tmp_path)
    c = PayChat(tmp_path)
    c.accounts.extend(ME, 30, T0)
    c.send_pdf(f)
    c.send_failures = 99
    c.run(tgbot.report)
    assert not c.documents and c.accounts.reports_used(ME, T0) == 0


def test_a_tap_answered_too_late_is_still_handled(tmp_path):
    # The tap waited behind this person's long report; Telegram then refuses the late "got it"
    from telegram.error import BadRequest
    c = PayChat(tmp_path)
    c.tap("pay", answer=AsyncMock(side_effect=BadRequest("Query is too old and response timeout expired")))
    assert c.said and "Pick a plan" in c.said[-1]


# ---------------------------------------------------------------- taps and messages while a report is being made

def _making_report(c):
    async def held():
        lock = asyncio.Lock()
        await lock.acquire()
        return lock
    c.context.application.bot_data.setdefault("turns", {})[ME] = asyncio.run(held())
    c.context.user_data["making_report"] = True


def test_a_tap_while_the_report_is_being_made_says_wait_and_does_nothing(tmp_path):
    c = PayChat(tmp_path)
    _making_report(c)
    c.tap("pay")
    assert len(c.said) == 1 and c.said[0] == tgbot.REPORT_BUSY
    assert "Pick a plan" not in c.said[0]


def test_a_message_while_the_report_is_being_made_says_wait(tmp_path):
    c = PayChat(tmp_path)
    _making_report(c)
    c.run(tgbot.on_text, text="hi")
    assert c.said == [tgbot.REPORT_BUSY]


# ---------------------------------------------------------------- the owner hears about new people and payments

def _to_owner(c):
    return [t for who, t, _ in c.pushed if who == OWNER]


def test_the_owner_is_told_once_when_someone_new_starts_the_bot(tmp_path):
    c = PayChat(tmp_path)
    c.app.bot_data["admin"] = OWNER
    c.user.full_name, c.user.username = "Asha Rao", "asha"
    c.run(tgbot.start)
    c.run(tgbot.start)
    told = _to_owner(c)
    assert len(told) == 1, "only the first /start"
    assert "new" in told[0].lower() and str(ME) in told[0] and "Asha Rao" in told[0] and "@asha" in told[0]


def test_the_owner_starting_the_bot_is_not_news(tmp_path):
    c = PayChat(tmp_path, user_id=OWNER)
    c.app.bot_data["admin"] = OWNER
    c.run(tgbot.start)
    assert not _to_owner(c)


def test_people_who_already_paid_are_not_new_after_an_update(tmp_path):
    accounts = Accounts(tmp_path / "users.db")
    accounts.extend(ME, 30, T0, plan="essential")
    c = PayChat(tmp_path, accounts=Accounts(tmp_path / "users.db"))
    c.app.bot_data["admin"] = OWNER
    c.run(tgbot.start)
    assert not _to_owner(c)


def test_the_owner_is_told_about_each_payment_once(tmp_path):
    c = PayChat(tmp_path)
    c.app.bot_data["admin"] = OWNER
    c.tap("pay:essential")
    c.rp.pay("plink_1")
    asyncio.run(tgbot.check_payments(c.app))
    asyncio.run(tgbot.check_payments(c.app))
    c.tap("check")
    told = [t for t in _to_owner(c) if "₹" in t]
    assert len(told) == 1
    assert "₹1,499" in told[0] and "Pro" in told[0] and str(ME) in told[0]


def test_a_payment_the_owner_is_told_about_from_i_ve_paid_too(tmp_path):
    c = PayChat(tmp_path)
    c.app.bot_data["admin"] = OWNER
    c.tap("pay:starter")
    c.rp.pay("plink_1")
    c.tap("check")
    told = [t for t in _to_owner(c) if "₹" in t]
    assert len(told) == 1 and "₹699" in told[0] and "Starter" in told[0]


def test_ive_paid_without_paying_during_a_running_plan_says_not_received(tmp_path):
    """A 1-day grant is in the renew window, so a plan can be bought. Tapping I've paid before paying
    must not answer "Plan active", which reads as if the payment went through."""
    c = PayChat(tmp_path)
    c.accounts.extend(ME, 1, T0, plan="starter")
    c.tap("pay:starter")
    c.tap("check")
    assert "not received yet" in c.said[-1].lower()
    assert tgbot.date_text(T0 + DAY) in c.said[-1], "and when the current plan ends"
    assert "✓" not in c.said[-1]
