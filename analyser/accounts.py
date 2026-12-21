"""Paid access: who has a plan, until when, how many reports they made, and their payment links.

One SQLite file (data/users.db). Times are Unix seconds. A connection per call keeps it safe to use from
the bot's handlers and its background payment check at once; crediting a payment is one transaction, so
the same payment can never add its days twice.
"""
from __future__ import annotations

import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

DAY = 86_400
REPORT_WINDOW_DAYS = 30  # people who paid before plans: their reports count over the last 30 days
RENEW_WINDOW_DAYS = 3  # in a plan's last 3 days any plan may be bought; it starts after the current end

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
"""


@dataclass(frozen=True)
class Plan:
    id: str = "essential"
    name: str = "Essential"
    price_inr: int = 1999
    days: int = 30
    report_cap: int = 60  # reports in one plan period

    @property
    def price_paise(self) -> int:
        return self.price_inr * 100


PLANS = (Plan("starter", "Starter", 899, 30, 20),
         Plan("essential", "Essential", 1999, 30, 60),
         Plan("volume", "More volume", 2199, 30, 120))
DEFAULT_PLAN = "essential"  # for days given by /grant without a plan, and for people who paid before plans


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


_LINK_COLUMNS = "id, tg_id, short_url, amount, days, expire_by, plan"


def _link(row: tuple) -> Link:
    *rest, plan = row
    return Link(*rest, plan=plan or "")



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

class Accounts:
    def __init__(self, path: str | Path, plans: tuple[Plan, ...] = PLANS):
        self.plans = plans
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as c:
            c.executescript(SCHEMA)
            # A database from before there were plans: add the columns (existing rows keep NULL)
            for table, column in (("users", "plan"), ("payment_links", "plan"),
                                  ("users", "period_start"), ("users", "allowance")):
                cols = {row[1] for row in c.execute(f"pragma table_info({table})")}
                if column not in cols:
                    c.execute(f"alter table {table} add column {column} {'text' if column == 'plan' else 'integer'}")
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

    def access(self, tg_id: int, now: int) -> Access:
        with closing(self._connect()) as c:
            return self._access(c, tg_id, now)

    def _access(self, c: sqlite3.Connection, tg_id: int, now: int) -> Access:
        row = c.execute("select paid_until, plan, period_start, allowance from users where tg_id = ?",
                        (tg_id,)).fetchone()
        until, plan, start, allowance = row if row else (None, None, None, None)
        if until is None:
            return Access(active=False, paid_until=None, reports_used=0)
        if start is None:  # paid before plans: the plan's reports over the last 30 days
            start, allowance = now - REPORT_WINDOW_DAYS * DAY, plan_of(plan, self.plans).report_cap
        used = c.execute("select count(*) from reports where tg_id = ? and at >= ?", (tg_id, start)).fetchone()[0]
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
               from_end: bool) -> int:
        """A new plan period from now: the plan's reports plus the unused ones, until `from_end` (after the
        current end) or now, plus the days."""
        carried = acc.reports_left if acc.active else 0
        start = max(now, acc.paid_until) if from_end and acc.active else now
        until = start + days * DAY
        c.execute("insert into users (tg_id, paid_until, plan, period_start, allowance) values (?, ?, ?, ?, ?) "
                  "on conflict (tg_id) do update set paid_until = excluded.paid_until, plan = excluded.plan, "
                  "period_start = excluded.period_start, allowance = excluded.allowance",
                  (tg_id, until, plan_id, now, plan_of(plan_id, self.plans).report_cap + carried))
        return until

    # ------------------------------------------------------------ reports

    def record_report(self, tg_id: int, now: int) -> None:
        with self._write() as c:
            c.execute("insert into reports (tg_id, at) values (?, ?)", (tg_id, now))

    def reports_used(self, tg_id: int, now: int) -> int:
        since = now - REPORT_WINDOW_DAYS * DAY
        return self._read("select count(*) from reports where tg_id = ? and at > ?", (tg_id, since))[0][0]

    def record_ai_read(self, tg_id: int, now: int) -> None:
        """One statement for which Claude was asked to name the columns (it costs money)."""
        with self._write() as c:
            c.execute("insert into ai_reads (tg_id, at) values (?, ?)", (tg_id, now))

    def ai_reads(self, tg_id: int, now: int) -> int:
        """Claude readings in the last 24 hours."""
        return self._read("select count(*) from ai_reads where tg_id = ? and at > ?", (tg_id, now - DAY))[0][0]

    # ------------------------------------------------------------ statements forwarded to the developer

    def add_forward(self, chat_id: int, message_id: int, delete_at: int) -> None:
        """A message carrying a customer's statement, to be deleted from that chat at delete_at."""
        with self._write() as c:
            c.execute("insert or replace into forwards (chat_id, message_id, delete_at) values (?, ?, ?)",
                      (chat_id, message_id, delete_at))

    def due_forwards(self, now: int) -> list[tuple[int, int]]:
        """(chat_id, message_id) of every forward whose time has come, oldest first."""
        return [(chat, msg) for chat, msg in self._read(
            "select chat_id, message_id from forwards where delete_at <= ? order by delete_at", (now,))]

    def forget_forward(self, chat_id: int, message_id: int) -> None:
        with self._write() as c:
            c.execute("delete from forwards where chat_id = ? and message_id = ?", (chat_id, message_id))

    # ------------------------------------------------------------ owner's numbers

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
                                 "order by 2 desc, 1 limit 3", (week,)).fetchall())

    # ------------------------------------------------------------ payment links

    def add_link(self, link_id: str, tg_id: int, short_url: str, amount: int, days: int,
                 expire_by: int, now: int, plan: str = "") -> None:
        with self._write() as c:
            c.execute("insert into payment_links (id, tg_id, short_url, amount, days, expire_by, created_at, plan) "
                      "values (?, ?, ?, ?, ?, ?, ?, ?)",
                      (link_id, tg_id, short_url, amount, days, expire_by, now, plan or None))

    def open_link(self, tg_id: int, now: int, min_left: int = 1800, plan: str | None = None) -> Link | None:
        """This person's newest unpaid link (for this plan, when given), if it has time left to be paid."""
        rows = self._read(f"select {_LINK_COLUMNS} from payment_links where tg_id = ? and state = 'open' "
                          "and expire_by > ? and (? is null or plan = ?) order by created_at desc limit 1",
                          (tg_id, now + min_left, plan, plan))
        return _link(rows[0]) if rows else None

    def links_of(self, tg_id: int) -> list[Link]:
        rows = self._read(f"select {_LINK_COLUMNS} from payment_links "
                          "where tg_id = ? and state = 'open' order by created_at", (tg_id,))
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
            row = c.execute("select tg_id, days, plan from payment_links where id = ? and state = 'open'",
                            (link_id,)).fetchone()
            if row is None:
                return None
            tg_id, days, plan_id = row
            plan = plan_of(plan_id, self.plans)
            acc = self._access(c, tg_id, now)
            if plan not in buyable(acc, now, self.plans):
                c.execute("update payment_links set state = 'refused', paid_at = ? where id = ?", (now, link_id))
                return Credit(tg_id, plan.id, None, refused=True)
            c.execute("update payment_links set state = 'paid', paid_at = ? where id = ?", (now, link_id))
            renewal = acc.active and acc.paid_until - now <= RENEW_WINDOW_DAYS * DAY
            return Credit(tg_id, plan.id, self._start(c, tg_id, plan.id, days, now, acc, from_end=renewal))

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
