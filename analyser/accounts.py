"""Paid access: who has a plan, until when, how many reports they made, and their payment links.

One SQLite file (data/users.db). Times are Unix seconds. A connection per call keeps it safe to use from
the bot's handlers and its background payment check at once; crediting a payment is one transaction, so
the same payment can never add its days twice.
"""
from __future__ import annotations

import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path

DAY = 86_400
HOUR = 3_600
INDIA = 5 * HOUR + HOUR // 2  # ahead of UTC
REPORT_WINDOW_DAYS = 30  # people who paid before plans: their reports count over the last 30 days
RENEW_WINDOW_DAYS = 3  # in a plan's last 3 days any plan may be bought; it starts after the current end
TEAM_INCLUDED = 4  # people who share one plan, the buyer included
PERSON_PRICE_INR = 200  # each person beyond TEAM_INCLUDED, until the plan's end date

SCHEMA = """
create table if not exists users (
    tg_id          integer primary key,
    paid_until     integer,
    reminded_until integer
);
create table if not exists reports (
    tg_id integer not null,
    at    integer not null
);
create index if not exists reports_by_user on reports (tg_id, at);
create table if not exists payment_links (
    id         text primary key,
    tg_id      integer not null,
    short_url  text not null,
    amount     integer not null,  -- paise
    days       integer not null,
    expire_by  integer not null,
    created_at integer not null,
    state      text not null default 'open',  -- open, paid, expired, cancelled, refused (paid, not added: refund it)
    paid_at    integer
);
create index if not exists links_by_user on payment_links (tg_id, state);
create table if not exists ai_reads (
    tg_id integer not null,
    at    integer not null
);
create index if not exists ai_reads_by_user on ai_reads (tg_id, at);
create table if not exists forwards (  -- statements sent to the developer, deleted from that chat at delete_at
    chat_id    integer not null,
    message_id integer not null,
    delete_at  integer not null,
    primary key (chat_id, message_id)
);
create table if not exists teams (  -- a buyer's invite code and the extra people they paid for
    buyer_id     integer primary key,
    code         text not null unique,
    buyer_name   text not null default '',
    extra_people integer not null default 0,
    extra_until  integer
);
create table if not exists team_members (  -- people who use their buyer's plan (one team each)
    member_id integer primary key,
    buyer_id  integer not null,
    name      text not null default '',
    joined_at integer not null
);
create index if not exists members_by_buyer on team_members (buyer_id);
create table if not exists visitors (  -- everyone who has started the bot, so the owner hears of each once
    tg_id      integer primary key,
    first_seen integer not null
);
create table if not exists wrong_files (  -- files that were no statement, since this person's last right one
    tg_id        integer primary key,
    count        integer not null,
    last_at      integer not null,
    paused_until integer not null default 0
);
create table if not exists ai_costs (  -- what Claude cost, for the limits of one day
    tg_id integer not null,
    at    integer not null,
    inr   real not null
);
create index if not exists ai_costs_by_time on ai_costs (at);
create table if not exists numbers (  -- counted for each day in India, for the owner's page: no person in it
    day  text not null,
    kind text not null,  -- reading, bank made, bank failed, fix, claude paise
    name text not null,
    n    integer not null,
    primary key (day, kind, name)
);
"""

READ = ("ok", "check", "suspicious")  # service.py's words for a statement that can go into a report
WRONG_FILES = 3  # so many in 24 hours: uploads stop for an hour; twice as many: for a day


@dataclass(frozen=True)
class Plan:
    id: str = "essential"
    name: str = "Pro"
    price_inr: int = 1499
    days: int = 30
    report_cap: int = 50  # reports in one plan period

    @property
    def price_paise(self) -> int:
        return self.price_inr * 100


# The ids stay as they were: the database knows people's plans by them. The names are what customers see.
PLANS = (Plan("starter", "Starter", 699, 30, 20),
         Plan("essential", "Pro", 1499, 30, 50),
         Plan("volume", "Business", 2499, 30, 100))
# Reports sold before 31 Dec 2026, by plan and price: a payment page opened then still gives what it showed.
OLD_REPORTS = {("essential", 1999): 60, ("volume", 2199): 120}
BEFORE_PLANS_REPORTS = 60  # for people who paid before plans existed
DEFAULT_PLAN = "essential"  # for days given by /grant without a plan, and for people who paid before plans


PERSON = "person"  # the plan id of a payment link for one extra team member


def price_paise(plan: Plan | None, extra: int = 0) -> int:
    """A plan (None: no plan, only people) plus `extra` people at PERSON_PRICE_INR each."""
    return (plan.price_paise if plan else 0) + extra * PERSON_PRICE_INR * 100


def plan_of(plan_id: str | None, plans: tuple[Plan, ...] = PLANS) -> Plan:
    """The plan with this id; the default plan (or the first) for an unknown or missing id."""
    by_id = {p.id: p for p in plans}
    return by_id.get(plan_id or DEFAULT_PLAN) or by_id.get(DEFAULT_PLAN) or plans[0]


@dataclass(frozen=True)
class Access:
    active: bool
    paid_until: int | None  # None: never paid
    reports_used: int  # in the current plan period
    plan: str | None = None  # plan id; None: paid before plans existed (counts as the default plan)
    allowance: int = 0  # reports this period: the plan's own plus any carried over

    @property
    def reports_left(self) -> int:
        return max(0, self.allowance - self.reports_used)


def is_upgrade(acc: Access, now: int) -> bool:
    """Buying now would be an upgrade: a plan runs with reports left and is not in its renew window. An
    upgrade keeps the extra team members already paid for; anything else (renewal, new plan) pays for them."""
    return acc.active and acc.reports_left > 0 and acc.paid_until - now > RENEW_WINDOW_DAYS * DAY


def buyable(acc: Access, now: int, plans: tuple[Plan, ...] = PLANS) -> list[Plan]:
    """One plan at a time. Any plan when there is none running, its reports are used up, or it ends
    within RENEW_WINDOW_DAYS; otherwise only a bigger plan (an upgrade)."""
    if not acc.active or acc.reports_left <= 0 or acc.paid_until - now <= RENEW_WINDOW_DAYS * DAY:
        return list(plans)
    current = plan_of(acc.plan, plans).report_cap
    return [p for p in plans if p.report_cap > current]


@dataclass(frozen=True)
class Credit:
    """What settling a paid link did: added the plan (until = the new end), or refused it (a second
    plan while one still has reports left; the payment must be refunded)."""
    tg_id: int
    plan: str
    until: int | None
    refused: bool = False


@dataclass(frozen=True)
class Link:
    id: str
    tg_id: int
    short_url: str
    amount: int
    days: int
    expire_by: int
    plan: str = ""
    extra: int = 0  # extra team members included in the price
    requested_by: int | None = None  # who asked for it, when not tg_id (a team member paying for the team)

    @property
    def payer(self) -> int:
        return self.requested_by or self.tg_id


_LINK_COLUMNS = "id, tg_id, short_url, amount, days, expire_by, plan, extra, requested_by"


def _link(row: tuple) -> Link:
    *rest, plan, extra, requested_by = row
    return Link(*rest, plan=plan or "", extra=extra or 0, requested_by=requested_by)


@dataclass(frozen=True)
class Join:
    """What an invite link did. status: joined, bad_code (unknown or replaced), own_team_link (the buyer
    tapped their own), already_in, other_team (on another team: leave it first), has_team (has members of
    their own), own_plan (their own plan still runs, until `until`), full."""
    status: str
    buyer_id: int | None = None
    buyer_name: str = ""
    until: int | None = None


@dataclass(frozen=True)
class Member:
    id: int
    name: str
    reports: int  # in the buyer's current plan period


@dataclass(frozen=True)
class Team:
    buyer_id: int
    buyer_name: str
    members: list[Member]
    capacity: int  # people who fit, the buyer included
    buyer_reports: int = 0

    @property
    def size(self) -> int:
        return 1 + len(self.members)


# reports and ai_reads rows count for their holder; rows from before teams (holder NULL) for their own person
_BY_HOLDER = "(holder = ? or (holder is null and tg_id = ?))"


def _holder(c: sqlite3.Connection, tg_id: int) -> int:
    row = c.execute("select buyer_id from team_members where member_id = ?", (tg_id,)).fetchone()
    return row[0] if row else tg_id


def _size(c: sqlite3.Connection, buyer_id: int) -> int:
    return 1 + c.execute("select count(*) from team_members where buyer_id = ?", (buyer_id,)).fetchone()[0]


def _paid_extra(c: sqlite3.Connection, buyer_id: int, now: int) -> int:
    """Extra people paid for whose time has not run out."""
    row = c.execute("select extra_people, extra_until from teams where buyer_id = ?", (buyer_id,)).fetchone()
    return row[0] if row and row[1] is not None and row[1] >= now else 0


def _capacity(c: sqlite3.Connection, buyer_id: int, now: int) -> int:
    return TEAM_INCLUDED + _paid_extra(c, buyer_id, now)


def _set_extra(c: sqlite3.Connection, buyer_id: int, people: int, until: int) -> None:
    c.execute("insert into teams (buyer_id, code, extra_people, extra_until) values (?, ?, ?, ?) "
              "on conflict (buyer_id) do update set extra_people = excluded.extra_people, "
              "extra_until = excluded.extra_until", (buyer_id, _new_code(), people, until))


def _count(c: sqlite3.Connection, at: int, kind: str, name: str, n: int = 1) -> None:
    day = time.strftime("%Y-%m-%d", time.gmtime(at + INDIA))
    c.execute("insert into numbers (day, kind, name, n) values (?, ?, ?, ?) "
              "on conflict (day, kind, name) do update set n = n + excluded.n", (day, kind, name, n))


def _new_code() -> str:
    """A random invite code for a t.me/<bot>?start=join_<code> link (letters, digits, _ and -)."""
    return secrets.token_urlsafe(9)



@dataclass
class Stats:
    """The owner's /stats: reports, people, payments (rupees), plans and Claude readings."""
    reports_today: int
    reports_yesterday: int
    reports_7d: int
    reports_30d: int
    reports_all: int
    people_today: int
    people_7d: int
    paid_today: int
    paid_today_inr: int
    paid_7d: int
    paid_7d_inr: int
    paid_30d: int
    paid_30d_inr: int
    paid_all: int
    paid_all_inr: int
    paid_30d_by_plan: dict[str, int]
    new_customers_30d: int
    active: dict[str, int]
    ending_soon: int
    ended_7d: int
    waiting_links: int
    refunds_needed: int
    ai_today: int
    ai_7d: int
    top_7d: list[tuple[int, int]]
    teams: int = 0
    team_members: int = 0
    money_30d_by_plan: dict[str, tuple[int, int]] = field(default_factory=dict)  # plan id: (payments, rupees)
    renewals_30d: int = 0  # payments in 30 days by people who had paid before
    extra_people: int = 0  # extra team members paid for, still valid
    people_with_access: int = 0  # buyers with a running plan plus their teams' members
    ai_30d: int = 0
    ai_all: int = 0
    # (buyer id, [(member id, (today, 7 days, all time)), ...] buyer first): every customer and team,
    # most reports first
    reports_by_customer: list[tuple[int, list[tuple[int, tuple[int, int, int]]]]] = field(default_factory=list)
    money_all_by_plan: dict[str, tuple[int, int]] = field(default_factory=dict)  # plan id: (payments, rupees)

class Accounts:
    def __init__(self, path: str | Path, plans: tuple[Plan, ...] = PLANS):
        self.plans = plans
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as c:
            c.executescript(SCHEMA)
            # A database from before plans or teams: add the columns (existing rows keep NULL)
            for table, column, kind in (("users", "plan", "text"), ("payment_links", "plan", "text"),
                                        ("users", "period_start", "integer"), ("users", "allowance", "integer"),
                                        ("reports", "holder", "integer"), ("ai_reads", "holder", "integer"),
                                        ("payment_links", "extra", "integer"),
                                        ("payment_links", "requested_by", "integer"),
                                        ("forwards", "customer_id", "integer")):
                cols = {row[1] for row in c.execute(f"pragma table_info({table})")}
                if column not in cols:
                    c.execute(f"alter table {table} add column {column} {kind}")
            c.execute("create index if not exists reports_by_holder on reports (holder, at)")
            # People known from before visitors were kept are not new (first_seen 0: unknown)
            for table, column in (("users", "tg_id"), ("payment_links", "tg_id"),
                                  ("team_members", "member_id"), ("reports", "tg_id")):
                c.execute(f"insert or ignore into visitors (tg_id, first_seen) select distinct {column}, 0 from {table}")
        try:
            self.path.chmod(0o600)  # only the bot's own user reads who paid (no effect on Windows)
        except OSError:
            pass

    def _connect(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.path, timeout=30, isolation_level=None)  # transactions are explicit
        c.execute("pragma busy_timeout = 30000")
        return c

    @contextmanager
    def _write(self):
        """One write transaction that takes the lock up front, so two writers queue instead of racing."""
        with closing(self._connect()) as c:
            c.execute("begin immediate")
            try:
                yield c
            except BaseException:
                c.execute("rollback")
                raise
            c.execute("commit")

    def _read(self, sql: str, args=()) -> list[tuple]:
        with closing(self._connect()) as c:
            return c.execute(sql, args).fetchall()

    # ------------------------------------------------------------ access

    def first_visit(self, tg_id: int, now: int) -> bool:
        """Note that this person started the bot. True only the first time ever."""
        with self._write() as c:
            return c.execute("insert or ignore into visitors (tg_id, first_seen) values (?, ?)",
                             (tg_id, now)).rowcount == 1

    def access(self, tg_id: int, now: int) -> Access:
        """The plan this person uses: their team's (their buyer's), or their own."""
        with closing(self._connect()) as c:
            return self._access(c, _holder(c, tg_id), now)

    def _access(self, c: sqlite3.Connection, tg_id: int, now: int) -> Access:
        row = c.execute("select paid_until, plan, period_start, allowance from users where tg_id = ?",
                        (tg_id,)).fetchone()
        until, plan, start, allowance = row if row else (None, None, None, None)
        if until is None:
            return Access(active=False, paid_until=None, reports_used=0)
        if start is None:  # paid before plans: the plan's reports over the last 30 days
            start, allowance = now - REPORT_WINDOW_DAYS * DAY, (plan_of(plan, self.plans).report_cap if plan
                                                                 else BEFORE_PLANS_REPORTS)
        used = c.execute(f"select count(*) from reports where {_BY_HOLDER} and at >= ?",
                         (tg_id, tg_id, start)).fetchone()[0]
        return Access(active=now <= until, paid_until=until, reports_used=used, plan=plan, allowance=allowance)

    def extend(self, tg_id: int, days: int, now: int, plan: str | None = None) -> int:
        """/grant: the plan (the current one, or the default) starts now with its reports plus any unused
        ones; the days are added after the current end while it runs, otherwise from now."""
        with self._write() as c:
            acc = self._access(c, tg_id, now)
            return self._start(c, tg_id, plan or acc.plan or DEFAULT_PLAN, days, now, acc, from_end=True)

    def end(self, tg_id: int, now: int) -> bool:
        """/revoke (after a refund): the plan ends now. False when there was no running plan to end."""
        with self._write() as c:
            if not self._access(c, tg_id, now).active:
                return False
            c.execute("update users set paid_until = ? where tg_id = ?", (now - 1, tg_id))  # active up to its end second
            return True

    def _start(self, c: sqlite3.Connection, tg_id: int, plan_id: str, days: int, now: int, acc: Access,
               from_end: bool, reports: int | None = None) -> int:
        """A new plan period from now: the plan's reports (or `reports`, when it was sold with another
        number) plus the unused ones, until `from_end` (after the
        current end) or now, plus the days."""
        carried = acc.reports_left if acc.active else 0
        start = max(now, acc.paid_until) if from_end and acc.active else now
        until = start + days * DAY
        c.execute("insert into users (tg_id, paid_until, plan, period_start, allowance) values (?, ?, ?, ?, ?) "
                  "on conflict (tg_id) do update set paid_until = excluded.paid_until, plan = excluded.plan, "
                  "period_start = excluded.period_start, allowance = excluded.allowance",
                  (tg_id, until, plan_id, now, (reports or plan_of(plan_id, self.plans).report_cap) + carried))
        return until

    # ------------------------------------------------------------ reports

    def record_report(self, tg_id: int, now: int) -> None:
        """A report by this person, counted against their team's plan (or their own)."""
        with self._write() as c:
            c.execute("insert into reports (tg_id, at, holder) values (?, ?, ?)", (tg_id, now, _holder(c, tg_id)))

    def reports_used(self, tg_id: int, now: int) -> int:
        since = now - REPORT_WINDOW_DAYS * DAY
        return self._read("select count(*) from reports where tg_id = ? and at > ?", (tg_id, since))[0][0]

    def record_ai_read(self, tg_id: int, now: int) -> None:
        """One statement for which Claude was asked to name the columns (it costs money)."""
        with self._write() as c:
            c.execute("insert into ai_reads (tg_id, at, holder) values (?, ?, ?)", (tg_id, now, _holder(c, tg_id)))

    def ai_reads(self, tg_id: int, now: int) -> int:
        """Claude readings in the last 24 hours by this person's whole team (or by them alone)."""
        with closing(self._connect()) as c:
            h = _holder(c, tg_id)
            return c.execute(f"select count(*) from ai_reads where {_BY_HOLDER} and at > ?",
                             (h, h, now - DAY)).fetchone()[0]

    def record_ai_cost(self, tg_id: int, inr: float, now: int) -> None:
        with self._write() as c:
            c.execute("delete from ai_costs where at <= ?", (now - 2 * DAY,))
            c.execute("insert into ai_costs (tg_id, at, inr) values (?, ?, ?)", (_holder(c, tg_id), now, inr))
            _count(c, now, "claude paise", "", round(inr * 100))

    def ai_cost(self, now: int, tg_id: int | None = None) -> float:
        """Rupees Claude cost in the last 24 hours: for everyone, or for this person's whole team."""
        with closing(self._connect()) as c:
            who, args = ("", ()) if tg_id is None else (" and tg_id = ?", (_holder(c, tg_id),))
            return c.execute(f"select coalesce(sum(inr), 0) from ai_costs where at > ?{who}", (now - DAY, *args)).fetchone()[0]

    # ------------------------------------------------------------ files that are no statement

    def wrong_file(self, tg_id: int, now: int, sent: int | None = None) -> tuple[int, int]:
        """One more. (how many now, paused until or 0). One sent before we had answered the last wrong one is not
        counted: files sent together are one mistake."""
        with self._write() as c:
            count, last, until = c.execute("select count, last_at, paused_until from wrong_files where tg_id = ?", (tg_id,)).fetchone() or (0, 0, 0)
            if until > now or (count and sent is not None and sent <= last):
                return count, until if until > now else 0
            count = 1 if now - last > DAY else count + 1
            until = now + DAY if count >= 2 * WRONG_FILES else now + HOUR if count == WRONG_FILES else 0
            c.execute("insert or replace into wrong_files (tg_id, count, last_at, paused_until) values (?, ?, ?, ?)", (tg_id, count, now, until))
            return count, until

    def right_file(self, tg_id: int) -> None:
        with self._write() as c:
            c.execute("delete from wrong_files where tg_id = ?", (tg_id,))

    def uploads_paused_until(self, tg_id: int, now: int) -> int:
        """0: not paused."""
        rows = self._read("select paused_until from wrong_files where tg_id = ? and paused_until > ?", (tg_id, now))
        return rows[0][0] if rows else 0

    # ------------------------------------------------------------ teams

    def holder_of(self, tg_id: int) -> int:
        """Whose plan this person uses: their team's buyer, or themselves."""
        with closing(self._connect()) as c:
            return _holder(c, tg_id)

    def team_code(self, buyer_id: int, name: str, new: bool = False) -> str | None:
        """The buyer's invite code (a fresh one with new=True, which stops the old link). None for someone
        who never had a plan, or who is in someone else's team."""
        with self._write() as c:
            has_plan = c.execute("select paid_until from users where tg_id = ?", (buyer_id,)).fetchone()
            if not has_plan or has_plan[0] is None or _holder(c, buyer_id) != buyer_id:
                return None
            row = c.execute("select code from teams where buyer_id = ?", (buyer_id,)).fetchone()
            code = _new_code() if new or row is None else row[0]
            c.execute("insert into teams (buyer_id, code, buyer_name) values (?, ?, ?) on conflict (buyer_id) "
                      "do update set code = excluded.code, buyer_name = coalesce(nullif(excluded.buyer_name, ''), "
                      "teams.buyer_name)", (buyer_id, code, name))
            return code

    def join(self, code: str, tg_id: int, name: str, now: int) -> Join:
        """Put this person on the team whose invite code this is, if the rules allow (see Join.status)."""
        with self._write() as c:
            row = c.execute("select buyer_id, buyer_name from teams where code = ?", (code,)).fetchone()
            if row is None:
                return Join("bad_code")
            buyer, buyer_name = row
            if buyer == tg_id:
                return Join("own_team_link", buyer, buyer_name)
            current = c.execute("select buyer_id from team_members where member_id = ?", (tg_id,)).fetchone()
            if current:
                return Join("already_in" if current[0] == buyer else "other_team", buyer, buyer_name)
            if c.execute("select 1 from team_members where buyer_id = ? limit 1", (tg_id,)).fetchone():
                return Join("has_team", buyer, buyer_name)
            own = self._access(c, tg_id, now)
            if own.active:
                return Join("own_plan", buyer, buyer_name, own.paid_until)
            if _size(c, buyer) >= _capacity(c, buyer, now):
                return Join("full", buyer, buyer_name)
            c.execute("insert into team_members (member_id, buyer_id, name, joined_at) values (?, ?, ?, ?)",
                      (tg_id, buyer, name, now))
            return Join("joined", buyer, buyer_name)

    def leave(self, tg_id: int) -> int | None:
        """Take this person off their team. The buyer's id, or None when they were on none."""
        with self._write() as c:
            row = c.execute("select buyer_id from team_members where member_id = ?", (tg_id,)).fetchone()
            c.execute("delete from team_members where member_id = ?", (tg_id,))
            return row[0] if row else None

    def remove(self, buyer_id: int, member_id: int) -> bool:
        """The buyer takes someone off their own team. False when that person is not on it."""
        with self._write() as c:
            return c.execute("delete from team_members where member_id = ? and buyer_id = ?",
                             (member_id, buyer_id)).rowcount > 0

    def team_of(self, buyer_id: int, now: int) -> Team:
        """The buyer's team: members with their reports this plan period, and how many people fit."""
        with closing(self._connect()) as c:
            row = c.execute("select buyer_name from teams where buyer_id = ?", (buyer_id,)).fetchone()
            start = c.execute("select period_start from users where tg_id = ?", (buyer_id,)).fetchone()
            since = start[0] if start and start[0] is not None else now - REPORT_WINDOW_DAYS * DAY
            count = lambda who, extra="": c.execute(
                f"select count(*) from reports where tg_id = ? and at >= ? and {_BY_HOLDER}{extra}",
                (who, since, buyer_id, buyer_id)).fetchone()[0]
            members = [Member(m, name, count(m)) for m, name in c.execute(
                "select member_id, name from team_members where buyer_id = ? order by joined_at, member_id",
                (buyer_id,)).fetchall()]
            return Team(buyer_id, row[0] if row else "", members, _capacity(c, buyer_id, now), count(buyer_id))

    def set_extra_people(self, buyer_id: int, people: int, until: int) -> None:
        """The extra people the buyer paid for, valid until `until` (the plan's end date)."""
        with self._write() as c:
            _set_extra(c, buyer_id, people, until)

    def extra_needed(self, buyer_id: int) -> int:
        """People on the team beyond TEAM_INCLUDED: what a renewal charges PERSON_PRICE_INR for."""
        with closing(self._connect()) as c:
            return max(0, _size(c, buyer_id) - TEAM_INCLUDED)

    # ------------------------------------------------------------ statements forwarded to the developer

    def add_forward(self, chat_id: int, message_id: int, delete_at: int, customer_id: int | None = None) -> None:
        """A message carrying a customer's statement (customer_id: whose), to be deleted from that chat at
        delete_at."""
        with self._write() as c:
            c.execute("insert or replace into forwards (chat_id, message_id, delete_at, customer_id) "
                      "values (?, ?, ?, ?)", (chat_id, message_id, delete_at, customer_id))

    def forward_customer(self, chat_id: int, message_id: int) -> int | None:
        """Whose statement a forwarded message carries; None if not recorded (or forwarded before this was kept)."""
        rows = self._read("select customer_id from forwards where chat_id = ? and message_id = ?",
                          (chat_id, message_id))
        return rows[0][0] if rows else None

    def due_forwards(self, now: int) -> list[tuple[int, int]]:
        """(chat_id, message_id) of every forward whose time has come, oldest first."""
        return [(chat, msg) for chat, msg in self._read(
            "select chat_id, message_id from forwards where delete_at <= ? order by delete_at", (now,))]

    def forget_forward(self, chat_id: int, message_id: int) -> None:
        with self._write() as c:
            c.execute("delete from forwards where chat_id = ? and message_id = ?", (chat_id, message_id))

    # ------------------------------------------------------------ owner's numbers

    def record_reading(self, status: str, bank: str | None, self_fixed: str, now: int, tried: bool = False) -> None:
        """How one statement was read. `self_fixed`: what Claude's last step put right; `tried`: it did not help."""
        good = status in READ
        with self._write() as c:
            _count(c, now, "reading", status)
            if bank:
                _count(c, now, "bank made" if good else "bank failed", bank[:60])
            if self_fixed or tried:
                _count(c, now, "fix", "saved" if self_fixed.startswith("saved fix") else "claude" if self_fixed else "failed")

    def numbers(self, since: int, first_day: str, today: str, days: list[tuple[str, int, int]]) -> dict:
        """One period of the owner's page (numbers.py). since and first_day: the same moment, for what has a time and what
        is counted by day. days: (day, from, until) of the chart."""
        with closing(self._connect()) as c:
            one = lambda sql, *args: c.execute(sql, args).fetchone()[0] or 0
            by = lambda kind: dict(c.execute("select name, sum(n) from numbers where kind = ? and day >= ? group by 1", (kind, first_day)))
            read, made, failed, fix = by("reading"), by("bank made"), by("bank failed"), by("fix")
            bad = {name: n for name, n in read.items() if name not in READ}
            bad_on = dict(c.execute(f"select day, sum(n) from numbers where kind = 'reading' and name not in ({','.join('?' * len(READ))}) "
                                    "group by 1", READ))
            plans = c.execute("select coalesce(nullif(plan, ''), ?), count(*), sum(amount) from payment_links where state = 'paid' and paid_at >= ? "
                              "group by 1 order by 3 desc, 1", (DEFAULT_PLAN, since)).fetchall()
            return {
                "reports": {"made": one("select count(*) from reports where at >= ?", since), "check": read.get("check", 0),
                            "suspicious": read.get("suspicious", 0), "failed": sum(bad.values())},
                "reasons": [{"name": k, "count": n} for k, n in sorted(bad.items(), key=lambda x: (-x[1], x[0]))],
                "banks": [{"name": b, "made": made.get(b, 0), "failed": failed.get(b, 0)} for b in sorted(
                    made.keys() | failed.keys(), key=lambda b: (-made.get(b, 0) - failed.get(b, 0), b))][:50],
                "days": [{"day": day, "made": one("select count(*) from reports where at >= ? and at < ?", start, end),
                          "failed": bad_on.get(day, 0)} for day, start, end in days],
                "people": {"signUps": one("select count(*) from visitors where first_seen >= ?", since), "signIns": None,
                           "active": one("select count(distinct tg_id) from reports where at >= ?", since)},
                "money": {"paise": sum(p for _, _, p in plans), "plans": [{"plan": k, "payments": n, "paise": p} for k, n, p in plans]},
                "claude": {"paise": sum(by("claude paise").values()),
                           "todayPaise": one("select sum(n) from numbers where kind = 'claude paise' and day = ?", today)},
                "fixes": {how: fix.get(how, 0) for how in ("claude", "saved", "failed")},
                "workerAt": None,
            }

    def customers(self, now: int) -> list[tuple]:
        """(Telegram id, plan, reports left, reports made, paise paid, last report) for each buyer and everyone who made a report;
        a team counts under its buyer. The last active first."""
        with closing(self._connect()) as c:
            made = {who: (n, last) for who, n, last in c.execute(
                "select coalesce(m.buyer_id, r.tg_id), count(*), max(r.at) from reports r left join team_members m on m.member_id = r.tg_id group by 1")}
            paid = dict(c.execute("select tg_id, sum(amount) from payment_links where state = 'paid' group by 1"))
            known = made.keys() | paid.keys() | {who for who, in c.execute("select tg_id from users where paid_until is not null")}
            out = []
            for who in sorted(known, key=lambda w: (-made.get(w, (0, 0))[1], w))[:500]:
                acc = self._access(c, who, now)
                out.append((who, (acc.plan or DEFAULT_PLAN) if acc.active else None, acc.reports_left if acc.active else 0,
                            made.get(who, (0, 0))[0], paid.get(who, 0), made.get(who, (0, 0))[1]))
            return out

    @staticmethod
    def _reports_by_customer(c, today_start: int, week: int):
        """Reports made today, in 7 days and all time, grouped by team (a member's count goes under their
        buyer)."""
        groups: dict[int, dict[int, tuple[int, int, int]]] = {}
        for holder, who, today, seven, total in c.execute(
                "select coalesce(m.buyer_id, r.tg_id), r.tg_id, sum(r.at >= ?), sum(r.at >= ?), count(*) "
                "from reports r left join team_members m on m.member_id = r.tg_id group by r.tg_id",
                (today_start, week)):
            groups.setdefault(holder, {})[who] = (today, seven, total)
        for buyer, member in c.execute("select buyer_id, member_id from team_members"):
            groups.setdefault(buyer, {}).setdefault(member, (0, 0, 0))  # a member who has made none still shows
            groups[buyer].setdefault(buyer, (0, 0, 0))
        out = [(buyer, sorted(people.items(), key=lambda kv: (kv[0] != buyer, -kv[1][2], kv[0])))
               for buyer, people in groups.items()]
        return sorted(out, key=lambda g: (-sum(n[2] for _, n in g[1]), g[0]))

    def stats(self, now: int, today_start: int) -> Stats:
        """Counts for /stats. `today_start` is midnight today (India time); weeks and months are the
        last 7 and 30 days."""
        week, month, yesterday = now - 7 * DAY, now - 30 * DAY, today_start - DAY
        with closing(self._connect()) as c:
            one = lambda sql, args=(): c.execute(sql, args).fetchone()[0]
            reports = lambda since, until=now + 1: one(
                "select count(*) from reports where at >= ? and at < ?", (since, until))
            people = lambda since: one("select count(distinct tg_id) from reports where at >= ?", (since,))

            def paid(since):
                n, paise = c.execute("select count(*), coalesce(sum(amount), 0) from payment_links "
                                     "where state = 'paid' and paid_at >= ?", (since,)).fetchone()
                return n, paise // 100

            active: dict[str, int] = {}
            for plan, n in c.execute("select coalesce(plan, ?), count(*) from users where paid_until >= ? "
                                     "group by 1", (DEFAULT_PLAN, now)):
                active[plan] = n
            (pt, pti), (p7, p7i), (p30, p30i), (pa, pai) = paid(today_start), paid(week), paid(month), paid(0)
            return Stats(
                reports_today=reports(today_start), reports_yesterday=reports(yesterday, today_start),
                reports_7d=reports(week), reports_30d=reports(month), reports_all=reports(0),
                people_today=people(today_start), people_7d=people(week),
                paid_today=pt, paid_today_inr=pti, paid_7d=p7, paid_7d_inr=p7i,
                paid_30d=p30, paid_30d_inr=p30i, paid_all=pa, paid_all_inr=pai,
                paid_30d_by_plan=dict(c.execute(
                    "select coalesce(nullif(plan, ''), ?), count(*) from payment_links "
                    "where state = 'paid' and paid_at >= ? group by 1", (DEFAULT_PLAN, month)).fetchall()),
                new_customers_30d=one("select count(*) from (select tg_id from payment_links where state = 'paid' "
                                      "group by tg_id having min(paid_at) >= ?)", (month,)),
                active=active,
                ending_soon=one("select count(*) from users where paid_until >= ? and paid_until <= ?",
                                (now, now + 3 * DAY)),
                ended_7d=one("select count(*) from users where paid_until < ? and paid_until >= ?", (now, week)),
                waiting_links=one("select count(*) from payment_links where state = 'open' and expire_by > ?",
                                  (now,)),
                refunds_needed=one("select count(*) from payment_links where state = 'refused'"),
                ai_today=one("select count(*) from ai_reads where at >= ?", (today_start,)),
                ai_7d=one("select count(*) from ai_reads where at >= ?", (week,)),
                top_7d=c.execute("select tg_id, count(*) from reports where at >= ? group by tg_id "
                                 "order by 2 desc, 1 limit 3", (week,)).fetchall(),
                teams=one("select count(distinct buyer_id) from team_members"),
                team_members=one("select count(*) from team_members"),
                money_30d_by_plan={plan: (n, paise // 100) for plan, n, paise in c.execute(
                    "select coalesce(nullif(plan, ''), ?), count(*), coalesce(sum(amount), 0) from payment_links "
                    "where state = 'paid' and paid_at >= ? group by 1", (DEFAULT_PLAN, month))},
                renewals_30d=one("select count(*) from payment_links p where state = 'paid' and paid_at >= ? "
                                 "and coalesce(plan, '') != ? and exists (select 1 from payment_links q "
                                 "where q.tg_id = p.tg_id and q.state = 'paid' and q.paid_at < p.paid_at "
                                 "and coalesce(q.plan, '') != ?)", (month, PERSON, PERSON)),
                extra_people=one("select coalesce(sum(extra_people), 0) from teams where extra_until >= ?", (now,)),
                people_with_access=one("select count(*) from users where paid_until >= ?", (now,)) + one(
                    "select count(*) from team_members m join users u on u.tg_id = m.buyer_id "
                    "where u.paid_until >= ?", (now,)),
                ai_30d=one("select count(*) from ai_reads where at >= ?", (month,)),
                ai_all=one("select count(*) from ai_reads"),
                reports_by_customer=self._reports_by_customer(c, today_start, week),
                money_all_by_plan={plan: (n, paise // 100) for plan, n, paise in c.execute(
                    "select coalesce(nullif(plan, ''), ?), count(*), coalesce(sum(amount), 0) from payment_links "
                    "where state = 'paid' group by 1", (DEFAULT_PLAN,))})

    # ------------------------------------------------------------ payment links

    def add_link(self, link_id: str, tg_id: int, short_url: str, amount: int, days: int,
                 expire_by: int, now: int, plan: str = "", extra: int = 0, requested_by: int | None = None) -> None:
        """tg_id is whose plan it pays for (a team's buyer); requested_by the team member who asked, if not them."""
        with self._write() as c:
            c.execute("insert into payment_links (id, tg_id, short_url, amount, days, expire_by, created_at, plan, "
                      "extra, requested_by) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                      (link_id, tg_id, short_url, amount, days, expire_by, now, plan or None, extra,
                       requested_by if requested_by != tg_id else None))

    def open_link(self, tg_id: int, now: int, min_left: int = 1800, plan: str | None = None,
                  amount: int | None = None) -> Link | None:
        """The newest unpaid link for this plan holder (for this plan and price, when given), if it has time
        left to be paid."""
        rows = self._read(f"select {_LINK_COLUMNS} from payment_links where tg_id = ? and state = 'open' "
                          "and expire_by > ? and (? is null or plan = ?) and (? is null or amount = ?) "
                          "order by created_at desc limit 1", (tg_id, now + min_left, plan, plan, amount, amount))
        return _link(rows[0]) if rows else None

    def links_of(self, tg_id: int) -> list[Link]:
        """Open links for this person's plan, or that they asked for."""
        rows = self._read(f"select {_LINK_COLUMNS} from payment_links "
                          "where (tg_id = ? or requested_by = ?) and state = 'open' order by created_at",
                          (tg_id, tg_id))
        return [_link(r) for r in rows]

    def pending_links(self) -> list[Link]:
        rows = self._read(f"select {_LINK_COLUMNS} from payment_links where state = 'open' order by created_at")
        return [_link(r) for r in rows]

    def close_link(self, link_id: str, state: str) -> None:
        assert state in ("expired", "cancelled")
        with self._write() as c:
            c.execute("update payment_links set state = ? where id = ? and state = 'open'", (state, link_id))

    def settle_link(self, link_id: str, now: int) -> Credit | None:
        """A paid link: start its plan for its owner, or refuse it when it would be a second plan (see
        buyable; checked again here because two links can be paid at once). None when this link was
        already settled, or is unknown or closed: a payment is only ever counted once."""
        with self._write() as c:
            row = c.execute("select tg_id, days, plan, extra, amount from payment_links where id = ? and state = 'open'",
                            (link_id,)).fetchone()
            if row is None:
                return None
            tg_id, days, plan_id, extra, amount = row
            acc = self._access(c, tg_id, now)

            def refuse(plan_name: str) -> Credit:
                c.execute("update payment_links set state = 'refused', paid_at = ? where id = ?", (now, link_id))
                return Credit(tg_id, plan_name, None, refused=True)
            if plan_id == PERSON:  # one more team member, until the plan's end date
                if not acc.active:
                    return refuse(PERSON)
                c.execute("update payment_links set state = 'paid', paid_at = ? where id = ?", (now, link_id))
                _set_extra(c, tg_id, _paid_extra(c, tg_id, now) + (extra or 1), acc.paid_until)
                return Credit(tg_id, PERSON, acc.paid_until)
            plan = plan_of(plan_id, self.plans)
            if plan not in buyable(acc, now, self.plans):
                return refuse(plan.id)
            c.execute("update payment_links set state = 'paid', paid_at = ? where id = ?", (now, link_id))
            renewal = acc.active and acc.paid_until - now <= RENEW_WINDOW_DAYS * DAY
            upgrade = is_upgrade(acc, now)
            kept = _paid_extra(c, tg_id, now)
            sold = OLD_REPORTS.get((plan.id, amount // 100 - (extra or 0) * PERSON_PRICE_INR))
            until = self._start(c, tg_id, plan.id, days, now, acc, from_end=renewal, reports=sold)
            people = kept if upgrade else (extra or 0)  # an upgrade keeps the extras; a renewal pays for them
            if people or kept:
                _set_extra(c, tg_id, people, until)
            return Credit(tg_id, plan.id, until)

    def refused_links(self) -> list[tuple[str, int, int]]:
        """(link id, tg_id, amount in paise) of payments that were not added and must be refunded."""
        return self._read("select id, tg_id, amount from payment_links where state = 'refused' order by paid_at")

    # ------------------------------------------------------------ reminders

    def due_reminders(self, now: int, before_days: int = 3) -> list[tuple[int, int]]:
        """(tg_id, paid_until) of plans ending within `before_days` that were not reminded yet."""
        return self._read("select tg_id, paid_until from users where paid_until > ? and paid_until <= ? "
                          "and (reminded_until is null or reminded_until != paid_until) order by tg_id",
                          (now, now + before_days * DAY))

    def mark_reminded(self, tg_id: int, paid_until: int) -> None:
        with self._write() as c:
            c.execute("update users set reminded_until = ? where tg_id = ?", (paid_until, tg_id))
