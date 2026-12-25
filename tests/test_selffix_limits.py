"""The self-fix's limits (rupees, minutes) and the closed box Claude's code runs in. Nothing here costs money."""
from __future__ import annotations

import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from test_selffix import fixes_off  # noqa: F401 - a fixture

from analyser import selffix
from analyser.selffix_ask import BIGGER, HAIKU, HAIKU_INR, TOTAL_INR, Purse, price


class Api:
    """Stands in for the API: every call uses all the tokens it may, or `out`."""

    def __init__(self, tokens_in=30_000, fail=False, seconds=0, out=None):
        self.out = out
        self.asked, self.timeouts, self.now, self.seconds, self.fail, self.tokens_in = [], [], 0.0, seconds, fail, tokens_in
        self.messages = self

    def create(self, model, max_tokens, timeout, **_):
        self.asked.append(model)
        self.timeouts.append(timeout)
        self.now += self.seconds
        if self.fail:
            raise ConnectionError("no network")
        return SimpleNamespace(stop_reason="end_turn", usage=SimpleNamespace(input_tokens=self.tokens_in, output_tokens=self.out or max_tokens),
                               content=[SimpleNamespace(type="text", text="{}")])


def until_the_limit(ask, text="x" * 60_000):
    for n in range(200):
        try:
            ask("s", {}, [{"role": "user", "content": text}])
        except selffix.LimitReached:
            return n
    raise AssertionError("never stopped")


def test_haiku_gets_a_little_and_sonnet_the_rest_and_never_more_than_the_limit():
    api = Api()
    purse = Purse(api)
    assert until_the_limit(purse.ask) >= 3
    haiku = purse.inr
    assert haiku <= HAIKU_INR == 5.0
    assert until_the_limit(purse.bigger) >= 1
    assert haiku < purse.inr <= TOTAL_INR == 35.0
    assert set(api.asked) == {HAIKU, BIGGER}
    assert purse.by_model[HAIKU][1] + purse.by_model[BIGGER][1] == pytest.approx(purse.inr)


def test_sonnet_has_about_four_tries_at_what_it_really_uses():
    """Measured on 18 questions, 24 Dec 2026: 7,500 tokens in, 4,400 out, at the middle."""
    purse = Purse(Api(tokens_in=7500, out=4400))
    until_the_limit(purse.ask, "x" * 15_000)
    assert until_the_limit(purse.bigger, "x" * 15_000) >= 4 and purse.inr <= TOTAL_INR


def test_a_call_that_fails_counts_at_its_worst_price():
    purse = Purse(Api(fail=True))
    assert purse.ask("s", {}, [{"role": "user", "content": "x"}]) is None and purse.inr >= price(HAIKU, 0, 16000)
    until_the_limit(purse.bigger)
    assert purse.inr <= TOTAL_INR


def test_a_long_question_to_haiku_is_counted_at_its_higher_price():
    assert price(HAIKU, 100_001, 0) > 4.9 * price(HAIKU, 100_000, 0)


def test_the_customer_never_waits_past_the_time_limit():
    api = Api(seconds=60)
    purse = Purse(api, clock=lambda: api.now)
    until_the_limit(purse.ask, "x")
    assert api.now <= 180, "Haiku leaves time for Sonnet"
    assert until_the_limit(purse.bigger, "x") >= 1
    assert api.now <= 300 and all(at + t <= 300 for at, t in zip(range(0, 600, 60), api.timeouts, strict=False))


def test_when_haikus_money_is_used_up_sonnet_is_asked(tmp_path, fixes_off):
    from test_selffix import EXACT, Made
    made = Made(tmp_path)
    asked = []

    def haiku(*a):
        asked.append("haiku")
        raise selffix.LimitReached("money")

    def sonnet(*a):
        asked.append("sonnet")
        return json.dumps({"problem": "p", "code": EXACT})

    got = selffix.solve(made.geos, made.opt, made.read, haiku, bigger=sonnet)
    assert "sonnet" in asked and asked.count("haiku") <= 2
    assert got.tries[0]["outcome"].startswith(selffix.LIMIT)


# ---------------------------------------------------------------- the closed box

@pytest.mark.parametrize("body", [
    "match 'a':\n        case str(__class__=c):\n            return str(c)",
    "try:\n        x = 1\n    except* ValueError:\n        pass",
    "import os", "return open('/etc/passwd')", "return ().__class__", "return '{0.__class__}'.format(1)",
    "return f'{pages.__class__}'", "return __builtins__", "global x", "return getattr(pages, 'x')", "return eval('1')",
    "with pages as p:\n        pass", "yield 1", "del pages",
])
def test_code_that_reaches_for_anything_else_is_refused(body):
    with pytest.raises(selffix.BadCode):
        selffix.run_code(f"def fix(pages):\n    {body}\n", "fix", [[]])


def test_ordinary_code_still_runs():
    code = """
def fix(pages):
    out = {}
    try:
        for i, p in enumerate(sorted(pages, key=lambda x: -x)):
            out[str(i)] = [q * 1.5 for q in range(p) if q % 2 == 0]
    except (ValueError, KeyError) as e:
        return None
    return {"n": len(out), "text": f"{sum(pages):.2f}", "out": out}
"""
    assert selffix.run_code(code, "fix", [[1, 3]]) == {"n": 2, "text": "4.00", "out": {"0": [0.0, 3.0], "1": [0.0]}}


ESCAPES = {
    "read a file": "open('/etc/hostname').read()", "write a file": "open('x', 'w')", "start a program": "os.system('true')",
    "fork": "os.fork()", "list a folder": "os.listdir('/')", "the network": "__import__('_socket').socket()",
    "another process": "os.kill(os.getppid(), 0)",
}


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the server is Linux")
@pytest.mark.parametrize("what", [*ESCAPES, "nothing"])
def test_linux_stops_it_even_if_our_own_check_is_passed(what, tmp_path):
    """As if the code had got hold of everything Python has: names["os"] and all the builtins."""
    runner = "import _socket" + selffix._RUNNER.replace('names = {"__builtins__"', 'names = {"os": os, "__builtins__"', 1)  # loaded before the box closes
    runner = runner.replace('for n in job["builtins"]', "for n in dir(builtins)", 1)  # its own list: ours has extras (copyright, exit) that -S leaves out
    body = ESCAPES.get(what, "len('nothing')")
    job = {"code": f"def fix():\n    {body}\n    return 'got out'", "name": "fix", "args": [], "builtins": []}
    done = subprocess.run([sys.executable, "-I", "-S", "-c", runner], input=json.dumps(job).encode(), capture_output=True,
                          cwd=tmp_path, env={}, timeout=30, check=False)
    if what == "nothing":  # so the others are stopped for what they do, not by this test's own set-up
        assert json.loads(done.stdout) == {"answer": "got out"}, done.stderr
        return
    assert done.returncode == -31 and not done.stdout, ("stopped by Linux (SIGSYS), not by an error", done.returncode, done.stdout, done.stderr)
