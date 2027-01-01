"""The bot's own numbers for the owner's page on the website: counted here, written to a file, no names and no full ids."""
import json
import os
from datetime import datetime

import pytest
from test_billing_bot import ME
from test_wrong_files_bot import Customer

from analyser import numbers, service
from analyser.accounts import DAY, Accounts
from analyser.frontends import tgbot

T0 = int(datetime(2027, 1, 20, 15, 0, tzinfo=numbers.IST).timestamp())
ANU, BALA, CHITRA = 712344821, 812345555, 912340007


@pytest.fixture
def accounts(tmp_path):
    return Accounts(tmp_path / "users.db")


def pay(a, who, plan, at, link):
    price = {"starter": 69900, "essential": 149900}[plan]
    a.add_link(link, who, "https://rzp.example/1", price, 30, at + 900, at - 60, plan)
    assert a.settle_link(link, at)


def test_each_period_has_its_own_numbers(accounts):
    a = accounts
    a.first_visit(ANU, T0 - 20 * DAY)
    a.first_visit(BALA, T0)
    pay(a, ANU, "starter", T0 - 10 * DAY, "l1")
    pay(a, BALA, "essential", T0, "l2")
    for at in (T0, T0 - 60, T0 - 3 * DAY, T0 - 15 * DAY):
        a.record_report(ANU, at)
    a.record_report(BALA, T0 - 40 * DAY)
    a.record_ai_cost(ANU, 2.5, T0 - 5 * DAY)
    a.record_ai_cost(ANU, 1.25, T0)  # an old cost is forgotten, but not its day's total
    for status, bank, fixed, at in ((service.OK, "SBI", "", T0), (service.CHECK, "SBI", "cut entry", T0), (service.REJECTED, "SBI", "", T0 - DAY),
                                    (service.SUSPICIOUS, "HDFC", "", T0), (service.SCAN, None, "", T0 - 10 * DAY)):
        a.record_reading(status, bank, fixed, at)
    got = numbers.numbers(a, T0, 100)
    assert set(got) == {"customers", "periods"} and set(got["periods"]) == {"1", "7", "30", "all"}
    today, week, month, ever = (got["periods"][k] for k in ("1", "7", "30", "all"))
    assert [p["reports"]["made"] for p in (today, week, month, ever)] == [2, 3, 4, 5]
    assert today["reports"] == {"made": 2, "check": 1, "suspicious": 1, "failed": 0} and week["reports"]["failed"] == 1
    assert week["reasons"] == [{"name": "rejected", "count": 1}]
    assert {"name": "scan", "count": 1} in month["reasons"]
    assert week["banks"] == [{"name": "SBI", "made": 2, "failed": 1}, {"name": "HDFC", "made": 1, "failed": 0}]
    assert today["claude"] == {"paise": 125, "todayPaise": 125, "limitPaise": 10000} and week["claude"]["paise"] == 375
    assert today["money"] == {"paise": 149900, "plans": [{"plan": "essential", "payments": 1, "paise": 149900}]}
    assert month["money"]["paise"] == 219800
    assert (today["people"], month["people"]["signUps"]) == ({"signUps": 1, "signIns": None, "active": 1}, 2)
    assert today["fixes"] == {"claude": 1, "saved": 0, "failed": 0}
    assert len(today["days"]) == 7 and today["days"][-1] == {"day": "2027-01-20", "made": 2, "failed": 0} and len(ever["days"]) == 90
    assert today["workerAt"] is None


def test_customers_without_a_name_or_a_full_id(accounts):
    pay(accounts, ANU, "starter", T0, "l1")
    accounts.record_report(ANU, T0)
    accounts.record_report(CHITRA, T0 - DAY)
    got = numbers.numbers(accounts, T0, 100)
    assert got["customers"] == [
        {"who": "…4821", "plan": "starter", "left": 19, "reports": 1, "paidPaise": 69900, "lastAt": "2027-01-20T09:30:00Z"},
        {"who": "…0007", "plan": None, "left": 0, "reports": 1, "paidPaise": 0, "lastAt": "2027-01-19T09:30:00Z"}]
    for who in (ANU, CHITRA):
        assert str(who) not in json.dumps(got)


def test_an_empty_bot_has_zeros(accounts):
    got = numbers.numbers(accounts, T0, 100)
    assert got["customers"] == [] and got["periods"]["all"]["reports"] == {"made": 0, "check": 0, "suspicious": 0, "failed": 0}


def test_midnight_is_indias(accounts):
    midnight = int(datetime(2027, 1, 20, tzinfo=numbers.IST).timestamp())
    accounts.record_report(ANU, midnight - 1)
    accounts.record_report(ANU, midnight)
    accounts.record_reading(service.REJECTED, "SBI", "", midnight - 1)
    assert numbers.numbers(accounts, T0, 100)["periods"]["1"]["reports"] == {"made": 1, "check": 0, "suspicious": 0, "failed": 0}


def test_written_where_the_website_looks_and_only_when_that_folder_is_there(accounts, tmp_path, monkeypatch):
    monkeypatch.delenv("HEAVY_LOCK", raising=False)
    assert numbers.write(accounts, T0, 100) is None
    monkeypatch.setenv("HEAVY_LOCK", str(tmp_path / "state" / "heavy.lock"))
    assert numbers.write(accounts, T0, 100) is None and not (tmp_path / "state").exists()
    (tmp_path / "state" / "bot").mkdir(parents=True)
    file = numbers.write(accounts, T0, 100)
    assert file == tmp_path / "state" / "bot" / "numbers.json" and set(json.loads(file.read_text("utf-8"))) == {"customers", "periods"}
    assert os.listdir(file.parent) == ["numbers.json"], "nothing half written stays"


# ---------------------------------------------------------------- in the bot

def of(c):
    return numbers.numbers(c.accounts, c.at, 300)["periods"]["1"]


def test_every_statement_read_is_counted(tmp_path, monkeypatch):
    c = Customer(tmp_path, monkeypatch, service.OK, service.SCAN)
    c.send()
    c.send()
    got = of(c)
    assert got["reports"]["failed"] == 1 and got["reasons"] == [{"name": "scan", "count": 1}] and got["banks"][0]["made"] == 1


def test_one_waiting_for_its_password_is_not_counted(tmp_path, monkeypatch):
    c = Customer(tmp_path, monkeypatch)
    monkeypatch.setattr(tgbot.service, "read_file", lambda path, *a, **k: service.FileOutcome(service.NEEDS_PASSWORD, path.name, "locked"))
    c.send()
    assert of(c)["reports"]["failed"] == 0


def test_a_number_that_cannot_be_kept_costs_nobody_their_report(tmp_path, monkeypatch):
    c = Customer(tmp_path, monkeypatch, service.OK)
    monkeypatch.setattr(c.accounts, "record_reading", lambda *a: 1 / 0)
    assert "fine" in c.send()


def test_the_bot_writes_them_every_five_minutes(tmp_path, monkeypatch):
    import asyncio
    c = Customer(tmp_path, monkeypatch)
    (tmp_path / "state" / "bot").mkdir(parents=True)
    monkeypatch.setenv("HEAVY_LOCK", str(tmp_path / "state" / "heavy.lock"))
    file = tmp_path / "state" / "bot" / "numbers.json"

    def made():
        asyncio.run(tgbot.write_numbers(c.app))
        return json.loads(file.read_text("utf-8"))["periods"]["all"]["reports"]["made"]
    assert made() == 0
    c.accounts.record_report(ME, c.at)
    c.at += 60
    assert made() == 0
    c.at += 300
    assert made() == 1
