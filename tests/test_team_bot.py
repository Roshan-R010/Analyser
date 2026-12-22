"""Teams in the bot: /team, joining through the invite link, Remove, New link, Add a person, /leave."""
from __future__ import annotations

import pytest
from test_billing_bot import OWNER, T0, PayChat

from analyser.accounts import DAY
from analyser.frontends import tgbot

BUYER, MEMBER = 100, 201


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """The bot's time, fixed at T0; a test moves it with clock["now"] = ..."""
    t = {"now": T0}
    monkeypatch.setattr(tgbot, "now", lambda: t["now"])
    return t


def chats(tmp_path, *people):
    """The buyer (on Essential) and other people, sharing one database and one fake Razorpay."""
    buyer = PayChat(tmp_path, user_id=BUYER)
    buyer.user.first_name = "Ravi"
    buyer.accounts.extend(BUYER, 30, T0, plan="essential")
    out = [buyer]
    for i, uid in enumerate(people):
        c = PayChat(tmp_path, user_id=uid, accounts=buyer.accounts, rp=buyer.rp)
        c.user.first_name = f"Staff{i + 1}"
        c.pushed = buyer.pushed  # one list of pushed messages, whoever the bot pushes to
        out.append(c)
    return out


def invite_code(buyer):
    buyer.tap("team:link")
    text = buyer.said[-1]
    assert "?start=join_" in text, text
    return text.split("?start=join_")[1].split()[0]


def join(c, code):
    c.args = [f"join_{code}"]
    c.run(tgbot.start)
    c.args = []


def labels(c, i=-1):
    return [b.text for b in c.buttons(i)]


def test_the_team_button_offers_my_team_and_the_invite_link(tmp_path):
    buyer, = chats(tmp_path)
    assert tgbot.MENU_TEAM == "👥 Team" and any(tgbot.MENU_TEAM in row for row in tgbot.MENU.keyboard
                                                for row in [[b.text for b in row]])
    buyer.run(tgbot.on_menu, text=tgbot.MENU_TEAM)
    assert "1 of 4 people" in buyer.said[-1] and "?start=join_" not in buyer.said[-1]
    assert labels(buyer) == ["👥 My team", "🔗 Invite link"], "Add a person only once the team is full"
    buyer.tap("team:link")
    assert "t.me/" in buyer.said[-1] and "?start=join_" in buyer.said[-1]
    assert labels(buyer) == ["🔗 New link"]


def test_my_team_lists_who_is_in_with_remove_buttons(tmp_path):
    buyer, staff = chats(tmp_path, MEMBER)
    join(staff, invite_code(buyer))
    buyer.tap("team:list")
    assert "2 of 4 people" in buyer.said[-1] and "Staff1: 0 reports" in buyer.said[-1]
    assert labels(buyer) == ["Remove Staff1"]


def test_add_a_person_shows_once_the_team_is_full(tmp_path):
    buyer, *staff = chats(tmp_path, 201, 202, 203)
    code = invite_code(buyer)
    for c in staff:
        join(c, code)
    buyer.run(tgbot.team_cmd)
    assert "4 of 4 people" in buyer.said[-1]
    assert labels(buyer) == ["👥 My team", "🔗 Invite link", "➕ Add a person, ₹200"]


def test_the_buyer_gets_the_invite_link_with_the_payment(tmp_path):
    c = PayChat(tmp_path, user_id=BUYER)
    c.user.first_name = "Ravi"
    c.tap("pay:essential")
    link = c.accounts.links_of(BUYER)[-1]
    assert c.rp.links[link.id].amount == 1999_00 == link.amount
    c.rp.pay(link.id)
    c.tap("check")
    assert "Payment received" in c.said[-2] and "?start=join_" in c.said[-1] and "👥 Team" in c.said[-1]


def test_a_payment_found_in_the_background_also_carries_the_link(tmp_path):
    import asyncio
    c = PayChat(tmp_path, user_id=BUYER)
    c.tap("pay:starter")
    link = c.accounts.links_of(BUYER)[-1]
    c.rp.pay(link.id)
    asyncio.run(tgbot.check_payments(c.app))
    assert [p[0] for p in c.pushed[-2:]] == [BUYER, BUYER]
    assert "Payment received" in c.pushed[-2][1] and "?start=join_" in c.pushed[-1][1]


def test_a_member_who_renews_gets_no_invite_link(tmp_path, clock):
    buyer, staff = chats(tmp_path, MEMBER)
    join(staff, invite_code(buyer))
    clock["now"] = T0 + 31 * DAY
    staff.tap("pay:starter")
    link = buyer.accounts.links_of(MEMBER)[-1]
    buyer.rp.pay(link.id)
    staff.tap("check")
    assert "Payment received" in staff.said[-1] and "?start=join_" not in staff.said[-1]


def test_joining_through_the_link(tmp_path):
    buyer, staff = chats(tmp_path, MEMBER)
    join(staff, invite_code(buyer))
    assert "You're in a team now (Ravi)" in staff.said[-1] and "60 reports left" in staff.said[-1]
    to_buyer = [p for p in buyer.pushed if p[0] == BUYER]
    assert to_buyer and "Staff1 joined your team." in to_buyer[-1][1]
    assert [b.text for row in to_buyer[-1][2].inline_keyboard for b in row] == ["Remove Staff1"]
    staff.run(tgbot.plan_cmd)
    assert "You're in a team (Ravi)" in staff.said[-1]


def test_a_full_team(tmp_path):
    buyer, *staff = chats(tmp_path, 201, 202, 203, 204)
    code = invite_code(buyer)
    for c in staff[:3]:
        join(c, code)
    join(staff[3], code)
    assert staff[3].said[-1] == "The team is full."
    note = buyer.pushed[-1]
    assert note[0] == BUYER and "Staff4 tried to join, but your team is full." in note[1]
    assert [b.text for row in note[2].inline_keyboard for b in row] == ["➕ Add a person, ₹200"]


def test_add_a_person_opens_a_200_rupee_payment(tmp_path):
    buyer, = chats(tmp_path)
    buyer.tap("team:person")
    assert [l.amount for l in buyer.rp.links.values()] == [200_00]
    link = buyer.accounts.links_of(BUYER)[-1]
    assert link.plan == "person" and link.tg_id == BUYER


def test_remove_tells_the_member_and_ends_their_access(tmp_path):
    buyer, staff = chats(tmp_path, MEMBER)
    join(staff, invite_code(buyer))
    buyer.tap(f"team:rm:{MEMBER}")
    assert "Removed Staff1" in buyer.said[-1]
    assert any(p[0] == MEMBER and "removed from Ravi's team" in p[1] for p in buyer.pushed)
    assert buyer.accounts.holder_of(MEMBER) == MEMBER
    staff.run(tgbot.report)
    assert "Pick a plan" in staff.said[-1]


def test_only_the_buyer_can_remove(tmp_path):
    buyer, staff, other = chats(tmp_path, MEMBER, 202)
    join(staff, invite_code(buyer))
    other.tap(f"team:rm:{MEMBER}")
    assert buyer.accounts.holder_of(MEMBER) == BUYER


def test_a_new_link_stops_the_old_one(tmp_path):
    buyer, staff = chats(tmp_path, MEMBER)
    old = invite_code(buyer)
    buyer.tap("team:new")
    assert "old one no longer works" in buyer.said[-1] and old not in buyer.said[-1]
    join(staff, old)
    assert "doesn't work any more" in staff.said[-1]


def test_team_for_a_member_and_for_someone_without_a_plan(tmp_path):
    buyer, staff, stranger = chats(tmp_path, MEMBER, 202)
    join(staff, invite_code(buyer))
    staff.run(tgbot.team_cmd)
    assert "You're in a team (Ravi)" in staff.said[-1] and "/leave" in staff.said[-1]
    stranger.run(tgbot.team_cmd)
    assert "Buy a plan first" in stranger.said[-1] and "?start=join_" not in stranger.said[-1]


def test_leave(tmp_path):
    buyer, staff = chats(tmp_path, MEMBER)
    join(staff, invite_code(buyer))
    staff.run(tgbot.leave_cmd)
    assert "You left the team." in staff.said[-1]
    assert any(p[0] == BUYER and "Staff1 left your team." in p[1] for p in buyer.pushed)
    staff.run(tgbot.leave_cmd)
    assert "You're not in a team." in staff.said[-1]


def test_owners_need_no_team(tmp_path):
    buyer, = chats(tmp_path)
    owner = PayChat(tmp_path, user_id=OWNER, accounts=buyer.accounts, rp=buyer.rp)
    owner.user.first_name = "Boss"
    join(owner, invite_code(buyer))
    assert "owner" in owner.said[-1] and buyer.accounts.holder_of(OWNER) == OWNER


def test_someone_with_their_own_plan_is_told_when_they_can_join(tmp_path):
    buyer, staff = chats(tmp_path, MEMBER)
    buyer.accounts.extend(MEMBER, 30, T0)
    join(staff, invite_code(buyer))
    assert "your own plan until" in staff.said[-1]


def test_a_plain_start_still_says_hello(tmp_path):
    buyer, = chats(tmp_path)
    buyer.run(tgbot.start)
    assert "StatementSense" in buyer.said[-1]


def test_names_never_reach_the_log(tmp_path, caplog):
    import logging
    caplog.set_level(logging.INFO)
    buyer, staff = chats(tmp_path, MEMBER)
    join(staff, invite_code(buyer))
    buyer.tap(f"team:rm:{MEMBER}")
    assert "Staff1" not in caplog.text and "Ravi" not in caplog.text


def test_an_ended_team_can_still_be_joined_and_then_shows_the_plans(tmp_path, clock):
    buyer, staff = chats(tmp_path, MEMBER)
    code = invite_code(buyer)
    clock["now"] = T0 + 31 * DAY
    join(staff, code)
    assert "ended" in staff.said[-1] and labels(staff), "members may renew an ended team"


# ---------------------------------------------------------------- plans, payments and limits for members

def test_a_member_sees_no_pay_buttons_while_the_plan_runs(tmp_path):
    buyer, staff = chats(tmp_path, MEMBER)
    join(staff, invite_code(buyer))
    staff.run(tgbot.plan_cmd)
    assert "0 of 60 used by the team" in staff.said[-1] and staff.buttons() == []
    staff.tap("pay:volume")
    assert "Only Ravi can change the team's plan" in staff.said[-1]


def test_the_buyer_can_still_upgrade(tmp_path):
    buyer, = chats(tmp_path)
    buyer.run(tgbot.plan_cmd)
    assert any("More volume" in b for b in labels(buyer))


def test_when_the_team_plan_ends_a_member_renews_it_with_extra_people(tmp_path, clock):
    buyer, *staff = chats(tmp_path, 201, 202, 203, 204, 205)
    code = invite_code(buyer)
    buyer.accounts.set_extra_people(BUYER, 2, T0 + 30 * DAY)
    for c in staff:
        join(c, code)
    clock["now"] = T0 + 31 * DAY
    member = staff[0]
    member.run(tgbot.report)
    assert "Your team's plan (Ravi) ended" in member.said[-1]
    assert "Essential · ₹2,399 · 60 reports" in labels(member)  # 6 people: 2 extra
    member.tap("pay:essential")
    link = buyer.accounts.links_of(201)[-1]
    assert link.tg_id == BUYER and link.amount == 2399_00 and link.extra == 2
    buyer.rp.pay(link.id)
    member.tap("check")
    assert "Payment received" in member.said[-1]
    assert any(p[0] == BUYER and "A team member renewed your team's plan" in p[1] for p in buyer.pushed)
    assert buyer.accounts.access(BUYER, clock["now"]).active
    assert buyer.accounts.team_of(BUYER, clock["now"]).capacity == 6


def test_a_paid_extra_person_is_announced(tmp_path):
    buyer, = chats(tmp_path)
    buyer.tap("team:person")
    link = buyer.accounts.links_of(BUYER)[-1]
    buyer.rp.pay(link.id)
    buyer.tap("check")
    assert "One more person can join your team" in buyer.said[-1]
    assert buyer.accounts.team_of(BUYER, T0).capacity == 5


def test_grant_and_revoke_with_a_members_id_act_on_the_buyer(tmp_path):
    buyer, staff = chats(tmp_path, MEMBER)
    join(staff, invite_code(buyer))
    owner = PayChat(tmp_path, user_id=OWNER, accounts=buyer.accounts, rp=buyer.rp)
    owner.args = [str(MEMBER), "10"]
    owner.run(tgbot.grant)
    assert buyer.accounts.access(BUYER, T0).paid_until == T0 + 40 * DAY
    owner.args = [str(MEMBER)]
    owner.run(tgbot.revoke)
    assert not buyer.accounts.access(BUYER, T0).active and not buyer.accounts.access(MEMBER, T0).active


def test_the_claude_ceiling_is_30_a_day_per_team(tmp_path):
    buyer, staff = chats(tmp_path, MEMBER)
    join(staff, invite_code(buyer))
    buyer.app.bot_data["layout_reader"] = object()
    staff.app.bot_data["layout_reader"] = object()
    assert tgbot.AI_DAILY_CAP == 30
    for _ in range(29):
        buyer.accounts.record_ai_read(BUYER, T0)
    assert tgbot._layout_reader_for(MEMBER, staff.context) is not None
    buyer.accounts.record_ai_read(MEMBER, T0)
    assert tgbot._layout_reader_for(MEMBER, staff.context) is None
    assert tgbot._layout_reader_for(BUYER, buyer.context) is None


def test_stats_are_grouped_and_detailed(tmp_path):
    buyer, staff = chats(tmp_path, MEMBER)
    join(staff, invite_code(buyer))
    buyer.tap("team:person")
    buyer.rp.pay(buyer.accounts.links_of(BUYER)[-1].id)
    buyer.tap("check")
    buyer.accounts.record_ai_read(MEMBER, T0)
    text = tgbot.stats_text(buyer.accounts.stats(T0 + 60, T0 - 3600), tgbot.PLANS, T0 + 60)
    for part in ("💰 Money", "📄 Reports", "🤖 Claude", "Extra people: 1 (₹200)",
                 "Total: 1 payment (₹200)", "Today: 0", "7 days: 0", "All time: 0", "Times: 1",
                 "Cost: about ₹0.10"):
        assert part in text, part
    for gone in ("👤 Customers", "👥 Teams"):
        assert gone not in text


def test_stats_and_plan_mention_teams(tmp_path):
    buyer, staff = chats(tmp_path, MEMBER)
    buyer.run(tgbot.plan_cmd)
    assert "/team: up to 4 people share this plan" in buyer.said[-1]
    join(staff, invite_code(buyer))
    buyer.run(tgbot.plan_cmd)
    assert "Team: 2 of 4 people" in buyer.said[-1]


def test_paying_for_a_person_leaves_an_open_plan_link_alone(tmp_path, clock):
    buyer, = chats(tmp_path)
    clock["now"] = T0 + 28 * DAY  # renew window: plan links may be opened
    buyer.tap("pay:essential")
    buyer.tap("team:person")
    plan_link, person_link = buyer.accounts.links_of(BUYER)
    assert (plan_link.plan, person_link.plan) == ("essential", "person")
    buyer.rp.pay(person_link.id)
    buyer.tap("check")
    assert buyer.rp.links[plan_link.id].status == "created", "the renewal can still be paid"
    assert [l.id for l in buyer.accounts.links_of(BUYER)] == [plan_link.id]


def test_two_links_in_the_same_second_get_different_references(tmp_path, clock):
    buyer, = chats(tmp_path)
    clock["now"] = T0 + 28 * DAY
    refs = []
    create = buyer.rp.create_link

    async def spy(**k):
        refs.append(k["reference_id"])
        return await create(**k)
    buyer.rp.create_link = spy
    buyer.tap("pay:essential")
    buyer.tap("team:person")
    assert len(refs) == 2 and len(set(refs)) == 2 and all(len(r) <= 40 for r in refs)


def test_stats_list_each_customer_and_team_with_their_reports(tmp_path):
    buyer, staff = chats(tmp_path, MEMBER)
    join(staff, invite_code(buyer))
    day = 24 * 3600
    for who, at in ((BUYER, T0), (BUYER, T0 - 3 * day), (MEMBER, T0), (MEMBER, T0), (MEMBER, T0 - 20 * day),
                    (99, T0 - 3 * day)):
        buyer.accounts.record_report(who, at)
    text = tgbot.stats_text(buyer.accounts.stats(T0 + 60, T0 - 60), tgbot.PLANS, T0 + 60)
    lines = text.split("👥 Reports by customer (today · 7 days · all time)")[1].strip().splitlines()
    assert lines[0].strip() == f"{BUYER} (team of 2): 3 · 4 · 5"
    assert lines[1].strip() == f"{BUYER}: 1 · 2 · 2"
    assert lines[2].strip() == f"{MEMBER}: 2 · 2 · 3"
    assert lines[3].strip() == "99: 0 · 1 · 1"
