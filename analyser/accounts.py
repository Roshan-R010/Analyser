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
REPORT_WINDOW_DAYS = 30  # the report cap counts reports made in the last 30 days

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
    state      text not null default 'open',  -- open, paid, expired, cancelled
    paid_at    integer
);
create index if not exists links_by_user on payment_links (tg_id, state);
"""


@dataclass(frozen=True)
class Plan:
    price_inr: int = 2000
    days: int = 30
    report_cap: int = 100

    @property
    def price_paise(self) -> int:
        return self.price_inr * 100


@dataclass(frozen=True)
class Access:
    active: bool
    paid_until: int | None  # None: never paid
    reports_used: int  # in the last REPORT_WINDOW_DAYS


@dataclass(frozen=True)
class Link:
    id: str
    tg_id: int
    short_url: str
    amount: int
    days: int
    expire_by: int


class Accounts:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as c:
            c.executescript(SCHEMA)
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
        row = self._read("select paid_until from users where tg_id = ?", (tg_id,))
        until = row[0][0] if row else None
        return Access(active=until is not None and now <= until, paid_until=until,
                      reports_used=self.reports_used(tg_id, now))

    def extend(self, tg_id: int, days: int, now: int) -> int:
        """Add days: from the current end date while the plan runs, otherwise from now."""
        with self._write() as c:
            return self._extend(c, tg_id, days, now)

    @staticmethod
    def _extend(c: sqlite3.Connection, tg_id: int, days: int, now: int) -> int:
        row = c.execute("select paid_until from users where tg_id = ?", (tg_id,)).fetchone()
        start = max(now, row[0]) if row and row[0] is not None else now
        until = start + days * DAY
        c.execute("insert into users (tg_id, paid_until) values (?, ?) "
                  "on conflict (tg_id) do update set paid_until = excluded.paid_until", (tg_id, until))
        return until

    # ------------------------------------------------------------ reports

    def record_report(self, tg_id: int, now: int) -> None:
        with self._write() as c:
            c.execute("insert into reports (tg_id, at) values (?, ?)", (tg_id, now))

    def reports_used(self, tg_id: int, now: int) -> int:
        since = now - REPORT_WINDOW_DAYS * DAY
        return self._read("select count(*) from reports where tg_id = ? and at > ?", (tg_id, since))[0][0]

    # ------------------------------------------------------------ payment links

    def add_link(self, link_id: str, tg_id: int, short_url: str, amount: int, days: int,
                 expire_by: int, now: int) -> None:
        with self._write() as c:
            c.execute("insert into payment_links (id, tg_id, short_url, amount, days, expire_by, created_at) "
                      "values (?, ?, ?, ?, ?, ?, ?)", (link_id, tg_id, short_url, amount, days, expire_by, now))

    def open_link(self, tg_id: int, now: int, min_left: int = 1800) -> Link | None:
        """This person's newest unpaid link, if it has time left to be paid."""
        rows = self._read("select id, tg_id, short_url, amount, days, expire_by from payment_links "
                          "where tg_id = ? and state = 'open' and expire_by > ? order by created_at desc limit 1",
                          (tg_id, now + min_left))
        return Link(*rows[0]) if rows else None

    def links_of(self, tg_id: int) -> list[Link]:
        rows = self._read("select id, tg_id, short_url, amount, days, expire_by from payment_links "
                          "where tg_id = ? and state = 'open' order by created_at", (tg_id,))
        return [Link(*r) for r in rows]

    def pending_links(self) -> list[Link]:
        rows = self._read("select id, tg_id, short_url, amount, days, expire_by from payment_links "
                          "where state = 'open' order by created_at")
        return [Link(*r) for r in rows]

    def close_link(self, link_id: str, state: str) -> None:
        assert state in ("expired", "cancelled")
        with self._write() as c:
            c.execute("update payment_links set state = ? where id = ? and state = 'open'", (state, link_id))

    def settle_link(self, link_id: str, now: int) -> int | None:
        """Mark a link paid and add its days to its owner. Returns the new end date, or None when this
        link was already credited (or is unknown/closed): a payment is only ever counted once."""
        with self._write() as c:
            row = c.execute("select tg_id, days from payment_links where id = ? and state = 'open'",
                            (link_id,)).fetchone()
            if row is None:
                return None
            c.execute("update payment_links set state = 'paid', paid_at = ? where id = ?", (now, link_id))
            return self._extend(c, row[0], row[1], now)

    # ------------------------------------------------------------ reminders

    def due_reminders(self, now: int, before_days: int = 3) -> list[tuple[int, int]]:
        """(tg_id, paid_until) of plans ending within `before_days` that were not reminded yet."""
        return self._read("select tg_id, paid_until from users where paid_until > ? and paid_until <= ? "
                          "and (reminded_until is null or reminded_until != paid_until) order by tg_id",
                          (now, now + before_days * DAY))

    def mark_reminded(self, tg_id: int, paid_until: int) -> None:
        with self._write() as c:
            c.execute("update users set reminded_until = ? where tg_id = ?", (paid_until, tg_id))
