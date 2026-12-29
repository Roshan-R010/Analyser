"""Teams: one plan shared by up to TEAM_INCLUDED people through an invite link, more for PERSON_PRICE_INR each."""
from __future__ import annotations

import sqlite3

from analyser.accounts import DAY, PERSON_PRICE_INR, TEAM_INCLUDED, Accounts

T0 = 1_800_000_000
BUYER, A, B, C, D = 100, 201, 202, 203, 204


def team(tmp_path):
    """A buyer on Essential (60 reports) with a fresh invite code."""
    a = Accounts(tmp_path / "users.db")
    a.extend(BUYER, 30, T0, plan="essential")
    return a, a.team_code(BUYER, "Ravi")


def test_the_numbers_from_the_design():
    assert TEAM_INCLUDED == 4 and PERSON_PRICE_INR == 200


def test_joining_shares_the_buyers_plan(tmp_path):
    a, code = team(tmp_path)
    j = a.join(code, A, "Asha", T0)
    assert j.status == "joined" and j.buyer_id == BUYER and j.buyer_name == "Ravi"
    assert a.holder_of(A) == BUYER and a.holder_of(BUYER) == BUYER and a.holder_of(999) == 999
    acc = a.access(A, T0)
    assert acc.active and acc.allowance == 60 and acc.paid_until == T0 + 30 * DAY


def test_every_report_comes_out_of_the_one_allowance(tmp_path):
    a, code = team(tmp_path)
    a.join(code, A, "Asha", T0)
    a.record_report(A, T0 + 10)
    a.record_report(A, T0 + 20)
    a.record_report(BUYER, T0 + 30)
    assert a.access(BUYER, T0 + 40).reports_used == 3
    assert a.access(A, T0 + 40).reports_left == 57
    t = a.team_of(BUYER, T0 + 40)
    assert t.buyer_name == "Ravi" and [(m.id, m.name, m.reports) for m in t.members] == [(A, "Asha", 2)]
    assert t.buyer_reports == 1


def test_a_leavers_reports_still_count(tmp_path):
    a, code = team(tmp_path)
    a.join(code, A, "Asha", T0)
    a.record_report(A, T0 + 10)
    assert a.leave(A) == BUYER
    assert a.access(BUYER, T0 + 20).reports_used == 1
    assert not a.access(A, T0 + 20).active, "back to no plan of their own"


def test_claude_readings_count_per_team(tmp_path):
    a, code = team(tmp_path)
    a.join(code, A, "Asha", T0)
    a.record_ai_read(A, T0)
    a.record_ai_read(BUYER, T0)
    assert a.ai_reads(BUYER, T0 + 1) == 2 and a.ai_reads(A, T0 + 1) == 2


def test_four_people_including_the_buyer(tmp_path):
    a, code = team(tmp_path)
    assert [a.join(code, p, "x", T0).status for p in (A, B, C)] == ["joined"] * 3
    assert a.team_of(BUYER, T0).capacity == 4
    j = a.join(code, D, "Dev", T0)
    assert j.status == "full" and j.buyer_id == BUYER
    assert a.holder_of(D) == D


def test_a_bought_extra_person_makes_room_until_the_end_date(tmp_path):
    a, code = team(tmp_path)
    for p in (A, B, C):
        a.join(code, p, "x", T0)
    a.set_extra_people(BUYER, 1, T0 + 30 * DAY)
    assert a.team_of(BUYER, T0).capacity == 5
    assert a.join(code, D, "Dev", T0).status == "joined"
    assert a.team_of(BUYER, T0 + 31 * DAY).capacity == 4, "extra places end with the plan"


def test_extra_needed_counts_people_beyond_four(tmp_path):
    a, code = team(tmp_path)
    assert a.extra_needed(BUYER) == 0
    a.set_extra_people(BUYER, 2, T0 + 30 * DAY)
    for p in (A, B, C, D, 205):
        a.join(code, p, "x", T0)
    assert a.extra_needed(BUYER) == 2  # 6 people
    a.remove(BUYER, 205)
    assert a.extra_needed(BUYER) == 1


def test_a_paid_place_stays_when_its_person_leaves(tmp_path):
    a, code = team(tmp_path)
    a.set_extra_people(BUYER, 1, T0 + 30 * DAY)
    for p in (A, B, C, D):
        a.join(code, p, "x", T0)
    a.leave(D)
    assert a.join(code, 205, "New", T0).status == "joined"


def test_a_new_link_stops_the_old_one(tmp_path):
    a, code = team(tmp_path)
    assert a.team_code(BUYER, "Ravi") == code, "the same link until a new one is asked for"
    new = a.team_code(BUYER, "Ravi", new=True)
    assert new != code
    assert a.join(code, A, "Asha", T0).status == "bad_code"
    assert a.join(new, A, "Asha", T0).status == "joined"


def test_codes_are_random_and_fit_a_telegram_start_link(tmp_path):
    _, code = team(tmp_path)
    assert 8 <= len(code) <= 40 and all(ch.isalnum() or ch in "_-" for ch in code)
    assert str(BUYER) not in code


def test_who_cannot_join(tmp_path):
    a, code = team(tmp_path)
    assert a.join("nope", A, "x", T0).status == "bad_code"
    assert a.join(code, BUYER, "Ravi", T0).status == "own_team_link"
    a.join(code, A, "Asha", T0)
    assert a.join(code, A, "Asha", T0).status == "already_in"
    a.extend(B, 30, T0)
    j = a.join(code, B, "Bala", T0)
    assert j.status == "own_plan" and j.until == T0 + 30 * DAY
    other = a.team_code(B, "Bala")
    assert a.join(other, A, "Asha", T0).status == "other_team"
    a.join(other, C, "Chitra", T0)  # B now has a team
    a.end(B, T0 + 1)
    assert a.join(code, B, "Bala", T0 + 2).status == "has_team", "a buyer with members can't join another team"


def test_someone_whose_own_plan_ended_can_join(tmp_path):
    a, code = team(tmp_path)
    a.extend(A, 30, T0 - 40 * DAY)
    assert a.join(code, A, "Asha", T0).status == "joined"


def test_remove_only_works_on_the_buyers_own_members(tmp_path):
    a, code = team(tmp_path)
    a.join(code, A, "Asha", T0)
    assert not a.remove(999, A)
    assert a.remove(BUYER, A) and a.holder_of(A) == A
    assert not a.remove(BUYER, A)


def test_a_team_with_no_plan_record_has_no_link(tmp_path):
    a = Accounts(tmp_path / "users.db")
    assert a.team_code(BUYER, "Ravi") is None


def test_stats_count_teams_and_members(tmp_path):
    a, code = team(tmp_path)
    a.join(code, A, "Asha", T0)
    a.join(code, B, "Bala", T0)
    s = a.stats(T0, T0 - 3600)
    assert s.teams == 1 and s.team_members == 2


def test_an_old_database_gains_the_team_columns(tmp_path):
    db = tmp_path / "users.db"
    with sqlite3.connect(db) as c:
        c.executescript("create table reports (tg_id integer not null, at integer not null);"
                        "create table ai_reads (tg_id integer not null, at integer not null);"
                        "insert into reports values (5, 1);")
    a = Accounts(db)
    a.extend(5, 30, 0)
    assert a.access(5, 2).reports_used == 1, "old rows count for the person who made them"


# ---------------------------------------------------------------- paying for a team

def paid(a, link_id, tg_id, plan, now, extra=0, requested_by=None, days=30):
    from analyser.accounts import plan_of, price_paise
    amount = price_paise(plan_of(plan) if plan != "person" else None, extra)
    a.add_link(link_id, tg_id, "https://rzp.io/x", amount, days, now + DAY, now, plan, extra=extra,
               requested_by=requested_by)
    return a.settle_link(link_id, now)


def test_prices():
    from analyser.accounts import plan_of, price_paise
    assert price_paise(plan_of("essential"), 0) == 1999_00
    assert price_paise(plan_of("essential"), 2) == (1999 + 400) * 100
    assert price_paise(None, 1) == 200_00, "one extra person on its own"


def test_renewing_with_extra_people_keeps_their_places_until_the_new_end(tmp_path):
    a, code = team(tmp_path)
    a.set_extra_people(BUYER, 2, T0 + 30 * DAY)
    for p in (A, B, C, D, 205):
        a.join(code, p, "x", T0)
    t = T0 + 28 * DAY  # in the renew window
    credit = paid(a, "l1", BUYER, "essential", t, extra=2)
    assert credit.until == T0 + 60 * DAY
    assert a.team_of(BUYER, T0 + 59 * DAY).capacity == 6


def test_renewing_without_paying_for_extras_ends_them(tmp_path):
    a, _ = team(tmp_path)
    a.set_extra_people(BUYER, 1, T0 + 30 * DAY)
    paid(a, "l1", BUYER, "essential", T0 + 28 * DAY, extra=0)
    assert a.team_of(BUYER, T0 + 40 * DAY).capacity == 4


def test_an_upgrade_keeps_the_extra_people_already_paid_for(tmp_path):
    a, _ = team(tmp_path)
    a.set_extra_people(BUYER, 1, T0 + 30 * DAY)
    credit = paid(a, "l1", BUYER, "volume", T0 + 5 * DAY)
    assert credit.until == T0 + 35 * DAY
    assert a.team_of(BUYER, T0 + 34 * DAY).capacity == 5


def test_buying_a_person_adds_a_place_until_the_plan_ends(tmp_path):
    a, _ = team(tmp_path)
    credit = paid(a, "p1", BUYER, "person", T0 + DAY, extra=1)
    assert not credit.refused and credit.plan == "person" and credit.until == T0 + 30 * DAY
    paid(a, "p2", BUYER, "person", T0 + 2 * DAY, extra=1)
    assert a.team_of(BUYER, T0 + 3 * DAY).capacity == 6
    assert a.access(BUYER, T0 + 3 * DAY).paid_until == T0 + 30 * DAY, "the plan itself is unchanged"


def test_a_person_bought_with_no_running_plan_is_refused(tmp_path):
    a, _ = team(tmp_path)
    credit = paid(a, "p1", BUYER, "person", T0 + 31 * DAY, extra=1)
    assert credit.refused


def test_a_member_renews_the_buyers_plan(tmp_path):
    a, code = team(tmp_path)
    a.join(code, A, "Asha", T0)
    later = T0 + 31 * DAY
    credit = paid(a, "l1", BUYER, "essential", later, requested_by=A)
    assert credit.tg_id == BUYER and credit.until == later + 30 * DAY
    assert a.access(A, later).active and a.holder_of(A) == BUYER
    assert a.access(A, later).paid_until == a.access(BUYER, later).paid_until


def test_a_member_sees_the_links_they_asked_for(tmp_path):
    a, code = team(tmp_path)
    a.join(code, A, "Asha", T0)
    a.add_link("l1", BUYER, "u", 1999_00, 30, T0 + DAY, T0, "essential", requested_by=A)
    assert [l.id for l in a.links_of(A)] == ["l1"]
    assert [l.id for l in a.links_of(BUYER)] == ["l1"]
    assert a.links_of(B) == []
    assert a.links_of(A)[0].requested_by == A


def test_an_open_link_is_reused_only_for_the_same_price(tmp_path):
    a, _ = team(tmp_path)
    a.add_link("l1", BUYER, "u", 1999_00, 30, T0 + DAY, T0, "essential")
    assert a.open_link(BUYER, T0, plan="essential", amount=1999_00).id == "l1"
    assert a.open_link(BUYER, T0, plan="essential", amount=2199_00) is None


def test_stats_money_by_plan_renewals_and_people(tmp_path):
    a, code = team(tmp_path)  # BUYER has a granted plan (no payment)
    a.join(code, A, "Asha", T0)
    paid(a, "l1", C, "starter", T0 - 40 * DAY)  # C paid 40 days ago...
    paid(a, "l2", C, "essential", T0 - DAY)  # ...and again: a renewal
    paid(a, "p1", BUYER, "person", T0 - DAY, extra=1)
    s = a.stats(T0, T0 - 3600)
    assert s.money_30d_by_plan == {"essential": (1, 1999), "person": (1, 200)}
    assert s.renewals_30d == 1 and s.extra_people == 1
    assert s.people_with_access == 3, "BUYER, their member A, and C"
