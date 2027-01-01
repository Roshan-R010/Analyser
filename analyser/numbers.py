"""The bot's numbers for the owner's private page on the website (/stats): reports, statements, people, money, Claude.

The bot writes them to a file on its own server. The website's report maker, on the same server, passes them on (WORKER_BOT_NUMBERS),
so the bot needs no key and no door for it. Customers are only the last 4 digits of their Telegram id.
The shape is `Stats` in statementsense-app/contracts/v2/types.ts: change both together.
"""
from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

from analyser.accounts import Accounts

IST = timezone(timedelta(hours=5, minutes=30))
PERIODS = {"1": 1, "7": 7, "30": 30, "all": None}


def numbers(accounts: Accounts, now: int, ai_rupees_a_day: float) -> dict:
    today = datetime.fromtimestamp(now, IST).replace(hour=0, minute=0, second=0, microsecond=0)
    out = {}
    for name, days in PERIODS.items():
        since = today - timedelta(days=days - 1) if days else None
        shown = [today - timedelta(days=n) for n in reversed(range(min(max(days or 90, 7), 90)))]
        got = accounts.numbers(int(since.timestamp()) if since else 0, f"{since:%Y-%m-%d}" if since else "", f"{today:%Y-%m-%d}",
                               [(f"{d:%Y-%m-%d}", int(d.timestamp()), int((d + timedelta(days=1)).timestamp())) for d in shown])
        got["claude"]["limitPaise"] = round(ai_rupees_a_day * 100)
        out[name] = got
    customers = [{"who": f"…{str(who)[-4:]}", "plan": plan, "left": left, "reports": reports, "paidPaise": paid,
                  "lastAt": datetime.fromtimestamp(last, UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if last else None}
                 for who, plan, left, reports, paid, last in accounts.customers(now)]
    return {"customers": customers, "periods": out}


def write(accounts: Accounts, now: int, ai_rupees_a_day: float) -> Path | None:
    """None: this is not the server the website's report maker is on."""
    lock = os.environ.get("HEAVY_LOCK", "").strip()
    folder = Path(lock).parent / "bot"
    if not lock or not folder.is_dir():
        return None
    file, new = folder / "numbers.json", folder / "numbers.new"
    new.write_text(json.dumps(numbers(accounts, now, ai_rupees_a_day), ensure_ascii=False), "utf-8")
    new.replace(file)
    return file
