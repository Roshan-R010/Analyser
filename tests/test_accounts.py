"""Who has paid, until when, how many reports they made, and which payment links are open."""
from __future__ import annotations

import sqlite3
import threading

from analyser.accounts import DAY, Accounts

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
    assert a.access(6, T0 + 11 * DAY).reports_used == 1


def test_an_open_link_is_reused_until_it_is_about_to_expire(tmp_path):
    a = accounts(tmp_path)
    a.add_link("plink_A", 5, "https://rzp.io/A", 200000, 30, expire_by=T0 + DAY, now=T0)
    assert a.open_link(5, T0 + 60).id == "plink_A"
    assert a.open_link(6, T0 + 60) is None
    assert a.open_link(5, T0 + DAY - 60) is None, "too close to expiry to hand out again"


def test_settling_a_link_credits_its_days_exactly_once(tmp_path):
    a = accounts(tmp_path)
    a.add_link("plink_A", 5, "https://rzp.io/A", 200000, 30, expire_by=T0 + DAY, now=T0)
    assert a.settle_link("plink_A", T0 + 100) == T0 + 100 + 30 * DAY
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
