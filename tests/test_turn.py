"""HEAVY_LOCK: the bot and Cloud's worker take turns, and Cloud can never stop the bot."""
from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from pathlib import Path

import pytest

from analyser.frontends import tgbot, turn

HOLD = """import sys, time
sys.path.insert(0, sys.argv[1])
from analyser.frontends.turn import open_lock, take
assert take(open_lock(sys.argv[2]))
print("held", flush=True)
time.sleep(60)"""


@pytest.fixture
def cloud(tmp_path, monkeypatch):
    """Another program that is working: returns the lock file and that program."""
    path = str(tmp_path / "heavy.lock")
    monkeypatch.setenv("HEAVY_LOCK", path)
    other = subprocess.Popen([sys.executable, "-c", HOLD, str(Path(turn.__file__).parents[2]), path], stdout=subprocess.PIPE, text=True)
    assert other.stdout.readline().strip() == "held"
    yield path, other
    other.kill()
    other.wait()


def free(path):
    fd = turn.open_lock(path)
    got = turn.take(fd)
    if got:
        turn.release(fd)
    turn.os.close(fd)
    return got


def test_the_bot_waits_answers_others_meanwhile_and_goes_on_when_cloud_crashes(cloud):
    path, other = cloud
    ticks = []

    async def others():
        while True:
            ticks.append(1)
            await asyncio.sleep(0.05)

    async def main():
        chat = asyncio.create_task(others())
        asyncio.get_running_loop().call_later(1, other.kill)  # no tidy ending: the system must free the lock
        started = time.monotonic()
        async with tgbot.heavy():
            waited = time.monotonic() - started
            assert not free(path), "Cloud cannot start now"
        chat.cancel()
        return waited
    assert 0.9 < asyncio.run(main()) < 10
    assert len(ticks) > 10, "the bot was not frozen"
    assert free(path) and not tgbot.BUSY.locked()


def test_the_bot_does_not_wait_for_ever(cloud, monkeypatch):
    monkeypatch.setattr(turn, "LONGEST_WAIT", 0.5)

    async def main():
        async with tgbot.heavy():
            pass
    started = time.monotonic()
    asyncio.run(main())
    assert 0.4 < time.monotonic() - started < 5
    assert not free(cloud[0]), "and it did not free a lock that is not its own"


def test_a_failed_job_gives_the_turn_back(tmp_path, monkeypatch):
    path = str(tmp_path / "heavy.lock")
    monkeypatch.setenv("HEAVY_LOCK", path)

    async def main():
        async with tgbot.heavy():
            raise ValueError
    with pytest.raises(ValueError):
        asyncio.run(main())
    assert free(path) and not tgbot.BUSY.locked()


@pytest.mark.parametrize("path", ["", "no/such/folder/heavy.lock"])
def test_without_the_setting_or_with_a_wrong_one_the_bot_just_works(path, monkeypatch):
    monkeypatch.setenv("HEAVY_LOCK", path)
    done = []

    async def main():
        async with tgbot.heavy():
            done.append(tgbot.BUSY.locked())
    asyncio.run(main())
    assert done == [True]


def test_every_heavy_place_takes_its_turn():
    code = Path(tgbot.__file__).read_text(encoding="utf-8")
    assert code.count("async with heavy():") == 3 and code.count("async with BUSY") == 1
