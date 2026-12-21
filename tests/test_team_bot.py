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
    buyer.run(tgbot.team_cmd)
    text = buyer.said[-1]
    assert "?start=join_" in text, text
    return text.split("?start=join_")[1].split()[0]


def join(c, code):
    c.args = [f"join_{code}"]
    c.run(tgbot.start)
    c.args = []


def labels(c, i=-1):
    return [b.text for b in c.buttons(i)]


def test_team_shows_the_link_and_who_is_in(tmp_path):
    buyer, = chats(tmp_path)
    buyer.run(tgbot.team_cmd)
    text = buyer.said[-1]
    assert "1 of 4 people" in text and "t.me/" in text and "?start=join_" in text
    assert "🔗 New link" in labels(buyer) and "➕ Add a person, ₹200" in labels(buyer)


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
    assert "old one no longer works" in buyer.said[-1]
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


def test_stats_and_plan_mention_teams(tmp_path):
    buyer, staff = chats(tmp_path, MEMBER)
    buyer.run(tgbot.plan_cmd)
    assert "/team: up to 4 people share this plan" in buyer.said[-1]
    join(staff, invite_code(buyer))
    buyer.run(tgbot.plan_cmd)
    assert "Team: 2 of 4 people" in buyer.said[-1]
    text = tgbot.stats_text(buyer.accounts.stats(T0, T0 - 3600), tgbot.PLANS)
    assert "Teams: 1 (1 members)" in text
