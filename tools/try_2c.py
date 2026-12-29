"""Live trial of step 2c (repair.py) with real Claude calls, under a hard rupee cap.

    .venv\\Scripts\\python.exe tools\\try_2c.py            free dry run: which cases 2c would be tried on
    .venv\\Scripts\\python.exe tools\\try_2c.py --live     the same with Claude (stops at the cap)

Cases, in this order (the owner's priority):
  1. statements that got no report, newest first, each with the later fix that now reads it switched
     off (generic.FIXES), so it fails as it did for the customer;
  2. the shaker's refused copies (layout bent so our reader fails);
  3. statements marked CHECK or SUSPICIOUS: the shaker's, then the real BOB statement whose own balances
     don't add up (it must stay SUSPICIOUS: 2c must never hide that).
Each case is first read without Claude (free). Only one 2c could work on gets Claude.

Spend: one ledger file (out/2c/ledger.json) for every run; a call is refused before it is made when the
ledger plus a call's worst cost would pass CAP_INR. Haiku 5.5: $0.10 a million tokens in, $0.50 out
(prompts under 100k tokens), at USD_INR rupees a dollar.
Reports go to out/2c/ (private, not in git).
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests"), str(ROOT / "tools")]

OUT = ROOT / "out" / "2c"
LEDGER = OUT / "ledger.json"
CAP_INR = 10.0
USD_INR = 90.0  # on the high side, so the cap holds
IN_USD, OUT_USD = 0.10 / 1e6, 0.50 / 1e6
WORST_CALL_INR = 0.8  # 20k tokens in + 8k out, rounded up: a call is not started without this left


class BudgetHit(RuntimeError):
    pass


def spent() -> dict:
    return json.loads(LEDGER.read_text("utf-8")) if LEDGER.exists() else {"inr": 0.0, "calls": 0, "log": []}


class MeteredClient:
    """anthropic.Anthropic() behind the ledger: checks before each call, writes after it."""

    def __init__(self):
        import anthropic
        self._real = anthropic.Anthropic(max_retries=1, timeout=120.0)
        from types import SimpleNamespace
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        book = spent()
        if book["inr"] + WORST_CALL_INR > CAP_INR:
            raise BudgetHit(f"₹{book['inr']:.2f} spent of ₹{CAP_INR:.0f}")
        try:
            response = self._real.beta.messages.create(**kw)
        finally:
            pass
        u = response.usage
        inr = ((u.input_tokens or 0) * IN_USD + (u.output_tokens or 0) * OUT_USD) * USD_INR
        book = spent()
        book["inr"] += inr
        book["calls"] += 1
        book["log"].append({"at": time.strftime("%H:%M:%S"), "kind": "repair" if "<spots>" in str(kw.get("messages")) else "layout",
                            "in": u.input_tokens, "out": u.output_tokens, "inr": round(inr, 4)})
        LEDGER.write_text(json.dumps(book, indent=1), "utf-8")
        if "<spots>" in str(kw.get("messages")):  # what was asked and answered: hidden text only
            text = next((b.text for b in response.content if b.type == "text"), "")
            with open(OUT / "answers.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps({"asked": kw["messages"][0]["content"], "answer": text,
                                    "stop": response.stop_reason}) + "\n")
        return response


# ====================================================================== cases

def real_cases():
    from conftest import STATEMENTS
    return [  # (label, path, fixes switched off)
        ("federal 5502 (22 Dec), page-break join off", STATEMENTS / "federal" / "federal_5502_2026-11-01_2026-12-22.pdf",
         ["page_break_join", "date_from_value_date"]),
        ("bob 0813 (22 Dec), amounts-lower rule off", STATEMENTS / "bob" / "rejected" / "bob_0813_2025-12-01_2026-12-03.pdf",
         ["amounts_off_row"]),
        ("bob 0813 (22 Dec), lost-amounts and amounts-lower off",
         STATEMENTS / "bob" / "rejected" / "bob_0813_2025-12-01_2026-12-03.pdf", ["amounts_off_row", "lost_amounts"]),
        ("federal 5502, page-break join and lost-amounts off",
         STATEMENTS / "federal" / "federal_5502_2026-11-01_2026-12-22.pdf",
         ["page_break_join", "date_from_value_date", "lost_amounts"]),
        ("icici icic3 (24 Nov), as is", STATEMENTS / "icici" / "rejected" / "icic3.pdf", []),
    ]


MARKED_REAL = [("bob BOB.pdf (its own balances off)", "bob/BOB.pdf")]


def shaker_cases(verdicts: tuple[str, ...]):
    found = json.loads((ROOT / "out" / "shake" / "latest.json").read_text("utf-8"))
    out = []
    for r in found:
        if r["verdict"] in verdicts and "+" not in r["shake"]:  # single shakes: each one says what it is
            out.append((r["statement"], r["shake"], r["strength"], r["verdict"]))
    return out


# ====================================================================== reading

def password_for(path: Path):
    from conftest import load_passwords
    return load_passwords().get(path.name)


def switched_off(names):
    from analyser.readers import generic
    stack = ExitStack()
    for n in names:
        stack.enter_context(mock.patch.dict(generic.FIXES, {n: False}))
    return stack


def eligible(outcome) -> str:
    """Why 2c would or would not be tried (free)."""
    from analyser import service
    from analyser.repair import _spot_ranges, repairable
    if outcome is None:
        return "crash"
    if outcome.status == service.OK:
        return "reads already"
    ls = outcome.loaded
    if ls is None or not ls.statement.transactions:
        return "nothing read"
    st, c = ls.statement, ls.check
    spots = len(_spot_ranges(st, c))
    if repairable(st, c):
        return f"yes: {len({b.index for b in c.breaks})} of {len(st.transactions)} entries off, {spots} spots"
    return f"no: {len({b.index for b in c.breaks})} of {len(st.transactions)} entries off, {spots} spots"


def near_miss_eligible(path, password) -> str:
    from analyser.new_layout import load_new_layout
    try:
        near = load_new_layout(path, password, near_miss=True)
    except Exception as e:  # noqa: BLE001
        return f"crash {type(e).__name__}"
    if near is None:
        return "no near reading"
    return eligible_loaded(near)


def eligible_loaded(ls) -> str:
    from analyser.repair import _spot_ranges, repairable
    st, c = ls.statement, ls.check
    n = len({b.index for b in c.breaks})
    tag = "yes" if repairable(st, c) else ("reads" if c.ok else "no")
    return f"{tag}: {n} of {len(st.transactions)} entries off, {len(_spot_ranges(st, c)) if n else 0} spots"


def save_report(outcome, name: str) -> str:
    from analyser import service
    if outcome is None or not outcome.ok or outcome.loaded is None:
        return ""
    target = OUT / f"{name}.pdf"
    try:
        service.make_report([outcome.loaded], target)
    except Exception as e:  # noqa: BLE001
        return f"report failed: {type(e).__name__}"
    return target.name


def status_line(outcome) -> str:
    if outcome is None:
        return "CRASH"
    ls = outcome.loaded
    extra = ""
    if ls is not None:
        c = ls.check
        extra = f" ({len(c.breaks)} off" + (f", repaired p{ls.statement.repaired_pages}" if ls.statement.repaired_pages else "") + ")"
    return outcome.status.upper() + extra


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="call Claude (costs money, capped)")
    ap.add_argument("--only", choices=["real", "shaker-refused", "marked"], help="one group only")
    ap.add_argument("--match", action="append", default=[], help="only cases whose label holds this text")
    args = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    from analyser import service
    from analyser.frontends.tgbot import load_env_file
    from analyser.layout_ai import LayoutReader
    load_env_file(ROOT / ".env")
    reader = LayoutReader(MeteredClient()) if args.live else None
    lines = []

    def say(text):
        print(text, flush=True)
        lines.append(text)

    def try_case(label, read, near=None):
        if args.match and not any(m in label for m in args.match):
            return
        before = read(None)
        why = eligible(before)
        if before is not None and before.status == service.REJECTED and near is not None and not why.startswith("yes"):
            why = "new-layout reading: " + near()
        say(f"\n{label}\n   without 2c: {status_line(before)} · 2c: {why}")
        if not args.live or not ("yes" in why):
            return
        book = spent()["inr"]
        try:
            after = read(reader)
        except BudgetHit as e:
            say(f"   STOPPED: budget reached ({e})")
            raise
        cost = spent()["inr"] - book
        name = "".join(ch if ch.isalnum() else "_" for ch in label)[:60]
        rep = save_report(after, name)
        say(f"   with 2c:    {status_line(after)} · ₹{cost:.2f} · report: {rep or 'none'}")

    try:
        if args.only in (None, "real"):
            say("== 1. Statements that got no report (newest first), with the fix that reads them now off")
            for label, path, off in real_cases():
                pw = password_for(path)

                def read(r, path=path, pw=pw, off=off):
                    with switched_off(off):
                        return service.read_file(path, pw, layout_reader=r)

                def near(path=path, pw=pw, off=off):
                    with switched_off(off):
                        return near_miss_eligible(path, pw)
                try_case(label, read, near)
        if args.only in (None, "shaker-refused", "marked"):
            import shake
            libs = {}

            def lib_of(name):
                if name not in libs:
                    libs[name] = shake.load_library_statement(name)
                    shake.parse_once(libs[name])
                return libs[name]

            def strength_of(sh, s):
                return next((x for x in sh.strengths if str(x) == s), s)

            groups = []
            if args.only in (None, "shaker-refused"):
                groups.append(("== 2. The shaker's refused copies", ("UNSUPP",)))
            if args.only in (None, "marked"):
                groups.append(("== 3. Marked CHECK / SUSPICIOUS (shaker copies)", ("CHECK", "FLAGGED")))
            for title, verdicts in groups:
                say(title)
                for stmt, shname, strength, verdict in shaker_cases(verdicts):
                    lib, sh = lib_of(stmt), shake.SHAKES[shname]
                    bent, _ = shake.bend(lib, sh, strength_of(sh, strength), 1)

                    def read(r, lib=lib, bent=bent):
                        out, _, _crash = shake.read_bent(lib, bent, layout_reader=r)
                        return out
                    try_case(f"{stmt} · {shname} {strength} (shaker said {verdict})", read)
        if args.only in (None, "marked"):
            from conftest import STATEMENTS
            for label, rel in MARKED_REAL:
                path = STATEMENTS / rel
                pw = password_for(path)
                try_case(label, lambda r, path=path, pw=pw: service.read_file(path, pw, layout_reader=r))
    except BudgetHit:
        pass
    book = spent()
    say(f"\nSpent so far (all runs): ₹{book['inr']:.2f} in {book['calls']} Claude calls (cap ₹{CAP_INR:.0f})")
    name = ("results_live" if args.live else "results_dry") + ("_" + "_".join(args.match) if args.match else "")
    (OUT / f"{''.join(c if c.isalnum() or c == '_' else '-' for c in name)}.txt").write_text("\n".join(lines), "utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
