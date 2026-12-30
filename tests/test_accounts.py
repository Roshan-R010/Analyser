"""Who has paid, until when, how many reports they made, and which payment links are open."""
from __future__ import annotations

import sqlite3
import threading

from analyser.accounts import DAY, PLANS, Accounts, buyable, plan_of

T0 = 1_800_000_000  # a fixed "now" (Jan 2027)


def accounts(tmp_path):
    return Accounts(tmp_path / "users.db")


def test_a_new_person_has_no_plan(tmp_path):
    a = accounts(tmp_path)
    acc = a.access(5, T0)
    assert not acc.active and acc.paid_until is None and acc.reports_used == 0


def test_paying_gives_thirty_days(tmp_path):
    a = accounts(tmp_path)
    until = a.extend(5, 30, T0)
    assert until == T0 + 30 * DAY
    assert a.access(5, T0 + 29 * DAY).active
    assert not a.access(5, T0 + 30 * DAY + 1).active
    assert not a.access(6, T0).active, "one person's payment must never unlock another"


def test_renewing_early_adds_to_the_old_end_date(tmp_path):
    a = accounts(tmp_path)
    a.extend(5, 30, T0)
    assert a.extend(5, 30, T0 + 25 * DAY) == T0 + 60 * DAY


def test_renewing_after_it_ended_starts_from_today(tmp_path):
    a = accounts(tmp_path)
    a.extend(5, 30, T0)
    later = T0 + 40 * DAY
    assert a.extend(5, 30, later) == later + 30 * DAY


def test_reports_are_counted_over_the_last_thirty_days(tmp_path):
    a = accounts(tmp_path)
    a.record_report(5, T0)
    a.record_report(5, T0 + 10 * DAY)
    a.record_report(6, T0 + 10 * DAY)
    assert a.reports_used(5, T0 + 11 * DAY) == 2
    assert a.reports_used(5, T0 + 31 * DAY) == 1, "a report older than 30 days frees its slot"
    assert a.access(6, T0 + 11 * DAY).reports_used == 0, "without a plan nothing counts against one"


def test_an_open_link_is_reused_until_it_is_about_to_expire(tmp_path):
    a = accounts(tmp_path)
    a.add_link("plink_A", 5, "https://rzp.io/A", 200000, 30, expire_by=T0 + DAY, now=T0)
    assert a.open_link(5, T0 + 60).id == "plink_A"
    assert a.open_link(6, T0 + 60) is None
    assert a.open_link(5, T0 + DAY - 60) is None, "too close to expiry to hand out again"


def test_settling_a_link_credits_its_days_exactly_once(tmp_path):
    a = accounts(tmp_path)
    a.add_link("plink_A", 5, "https://rzp.io/A", 200000, 30, expire_by=T0 + DAY, now=T0)
    assert a.settle_link("plink_A", T0 + 100).until == T0 + 100 + 30 * DAY
    assert a.settle_link("plink_A", T0 + 200) is None, "a second check must not add another 30 days"
    assert a.access(5, T0 + 300).paid_until == T0 + 100 + 30 * DAY
    assert a.pending_links() == []


def test_two_checks_at_the_same_moment_still_credit_once(tmp_path):
    """The background check and the "I've paid" button can land together."""
    a = accounts(tmp_path)
    a.add_link("plink_A", 5, "https://rzp.io/A", 200000, 30, expire_by=T0 + DAY, now=T0)
    results = []
    threads = [threading.Thread(target=lambda: results.append(Accounts(tmp_path / "users.db")
                                                              .settle_link("plink_A", T0 + 100)))
               for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(r is not None for r in results) == 1
    assert a.access(5, T0 + 101).paid_until == T0 + 100 + 30 * DAY


def test_unknown_link_is_never_credited(tmp_path):
    a = accounts(tmp_path)
    assert a.settle_link("plink_nobody", T0) is None
    assert not a.access(5, T0).active


def test_expired_links_leave_the_pending_list(tmp_path):
    a = accounts(tmp_path)
    a.add_link("plink_A", 5, "u", 200000, 30, expire_by=T0 + DAY, now=T0)
    a.add_link("plink_B", 6, "u", 200000, 30, expire_by=T0 + DAY, now=T0)
    a.close_link("plink_A", "expired")
    assert [l.id for l in a.pending_links()] == ["plink_B"]
    assert a.settle_link("plink_A", T0) is None


def test_reminder_is_due_three_days_before_and_sent_once(tmp_path):
    a = accounts(tmp_path)
    until = a.extend(5, 30, T0)
    assert a.due_reminders(until - 4 * DAY) == []
    assert a.due_reminders(until - 2 * DAY) == [(5, until)]
    a.mark_reminded(5, until)
    assert a.due_reminders(until - 1 * DAY) == []
    assert a.due_reminders(until + DAY) == [], "no reminder once it has already ended"
    new_until = a.extend(5, 30, until - DAY)  # renewed: the next period gets its own reminder
    assert a.due_reminders(new_until - DAY) == [(5, new_until)]


def test_the_database_file_survives_a_restart(tmp_path):
    accounts(tmp_path).extend(5, 30, T0)
    assert accounts(tmp_path).access(5, T0).active
    with sqlite3.connect(tmp_path / "users.db") as c:
        assert c.execute("select count(*) from users").fetchone()[0] == 1


# ---------------------------------------------------------------- reports belong to a plan's own period

def test_a_plan_gives_its_reports_for_its_own_period(tmp_path):
    a = accounts(tmp_path)
    a.extend(5, 30, T0, plan="starter")
    for _ in range(20):
        a.record_report(5, T0 + DAY)
    acc = a.access(5, T0 + 2 * DAY)
    assert (acc.allowance, acc.reports_used, acc.reports_left) == (20, 20, 0)


def test_buying_again_when_out_of_reports_gives_fresh_reports_now(tmp_path):
    a = accounts(tmp_path)
    a.extend(5, 30, T0, plan="starter")
    for _ in range(20):
        a.record_report(5, T0 + DAY)
    a.add_link("plink_A", 5, "u", 69900, 30, expire_by=T0 + 11 * DAY, now=T0 + 10 * DAY, plan="starter")
    credit = a.settle_link("plink_A", T0 + 10 * DAY)
    assert not credit.refused and credit.until == T0 + 40 * DAY
    assert a.access(5, T0 + 10 * DAY).reports_left == 20


def test_the_same_or_a_smaller_plan_is_refused_while_reports_are_left(tmp_path):
    a = accounts(tmp_path)
    a.extend(5, 30, T0, plan="essential")
    a.add_link("plink_A", 5, "u", 69900, 30, expire_by=T0 + 6 * DAY, now=T0 + 5 * DAY, plan="starter")
    credit = a.settle_link("plink_A", T0 + 5 * DAY)
    assert credit.refused and credit.tg_id == 5
    acc = a.access(5, T0 + 5 * DAY)
    assert acc.plan == "essential" and acc.paid_until == T0 + 30 * DAY and acc.reports_left == 50
    assert a.pending_links() == [] and a.settle_link("plink_A", T0 + 5 * DAY) is None, "refused once, never credited later"
    assert a.refused_links() == [("plink_A", 5, 69900)]


def test_renewing_in_the_last_three_days_adds_after_the_end_and_keeps_reports(tmp_path):
    a = accounts(tmp_path)
    a.extend(5, 30, T0, plan="essential")
    a.record_report(5, T0 + DAY)
    a.add_link("plink_A", 5, "u", 149900, 30, expire_by=T0 + 29 * DAY, now=T0 + 28 * DAY, plan="essential")
    credit = a.settle_link("plink_A", T0 + 28 * DAY)
    assert credit.until == T0 + 60 * DAY
    assert a.access(5, T0 + 28 * DAY).reports_left == 49 + 50


def test_which_plans_can_be_bought(tmp_path):
    a = accounts(tmp_path)
    ids = lambda acc, now: [p.id for p in buyable(acc, now)]
    assert ids(a.access(5, T0), T0) == ["starter", "essential", "volume"], "no plan: any"
    a.extend(5, 30, T0, plan="starter")
    assert ids(a.access(5, T0), T0) == ["essential", "volume"], "reports left: only bigger plans"
    a.extend(6, 30, T0, plan="volume")
    assert ids(a.access(6, T0), T0) == [], "the biggest plan with reports left: nothing until the end is near"
    assert ids(a.access(6, T0 + 27 * DAY), T0 + 27 * DAY) == ["starter", "essential", "volume"], "last 3 days: any"
    for _ in range(20):
        a.record_report(5, T0 + DAY)
    assert ids(a.access(5, T0 + DAY), T0 + DAY) == ["starter", "essential", "volume"], "out of reports: any"
    assert ids(a.access(5, T0 + 31 * DAY), T0 + 31 * DAY) == ["starter", "essential", "volume"], "ended: any"


def test_ending_a_plan_stops_it_now_and_says_whether_there_was_one(tmp_path):
    a = Accounts(tmp_path / "users.db")
    a.extend(5, 30, T0)
    assert a.end(5, T0 + DAY) is True
    assert not a.access(5, T0 + DAY).active
    assert list(buyable(a.access(5, T0 + DAY), T0 + DAY, PLANS)) == list(PLANS), "they can buy any plan again"
    assert a.end(5, T0 + DAY) is False, "nothing left to end"
    assert a.end(6, T0) is False, "never had a plan"


def test_stats_count_reports_payments_plans_and_claude_reads(tmp_path):
    a = Accounts(tmp_path / "users.db")
    today = T0 - 5 * 3600  # midnight, five hours before "now"
    # Payments: one today (Starter), one 3 days ago (Business), one 40 days ago (Pro).
    a.add_link("plink_A", 1, "u", 69900, 30, T0 + DAY, T0 - 3600, plan="starter")
    a.settle_link("plink_A", T0 - 3600)
    a.add_link("plink_B", 2, "u", 249900, 30, T0, T0 - 3 * DAY, plan="volume")
    a.settle_link("plink_B", T0 - 3 * DAY)
    a.add_link("plink_C", 3, "u", 149900, 30, T0 - 39 * DAY, T0 - 40 * DAY, plan="essential")
    a.settle_link("plink_C", T0 - 40 * DAY)
    a.add_link("plink_D", 4, "u", 69900, 30, T0 + DAY, T0 - 60, plan="starter")  # still waiting
    # Reports: 3 today by 2 people, 1 yesterday, 1 ten days ago.
    for who, at in ((1, T0 - 60), (1, T0 - 120), (2, T0 - 180), (2, today - 60), (3, T0 - 10 * DAY)):
        a.record_report(who, at)
    a.record_ai_read(1, T0 - 60)
    a.extend(5, 2, T0, plan="essential")  # a plan that ends within 3 days
    s = a.stats(T0, today)
    assert (s.reports_today, s.reports_yesterday, s.reports_7d, s.reports_30d, s.reports_all) == (3, 1, 4, 5, 5)
    assert (s.people_today, s.people_7d) == (2, 2)
    assert (s.paid_today, s.paid_today_inr) == (1, 699)
    assert (s.paid_7d, s.paid_7d_inr) == (2, 3198)
    assert (s.paid_30d, s.paid_all, s.paid_all_inr) == (2, 3, 4697)
    assert s.new_customers_30d == 2
    assert s.active == {"starter": 1, "volume": 1, "essential": 1}
    assert s.ending_soon == 1, "the 2-day plan ends within 3 days"
    assert s.waiting_links == 1 and s.refunds_needed == 0
    assert s.ai_today == 1
    assert s.top_7d[0] == (1, 2) or s.top_7d[0] == (2, 2)


def test_a_payment_page_opened_at_the_old_price_still_gives_what_it_showed(tmp_path):
    """31 Dec 2026: 60 and 120 reports became 50 and 100. A payment page stays open for 2 days."""
    a = Accounts(tmp_path / "users.db")
    for who, plan, amount, extra, reports in ((1, "essential", 1999_00, 0, 60), (2, "volume", 2199_00, 0, 120),
                                              (3, "essential", 2399_00, 2, 60), (4, "essential", 1499_00, 0, 50),
                                              (5, "volume", 2499_00, 0, 100), (6, "starter", 899_00, 0, 20),
                                              (7, "essential", 1899_00, 2, 50)):
        a.add_link(f"plink_{who}", who, "u", amount, 30, T0 + DAY, T0, plan=plan, extra=extra)
        a.settle_link(f"plink_{who}", T0)
        assert a.access(who, T0).reports_left == reports, (plan, amount)
