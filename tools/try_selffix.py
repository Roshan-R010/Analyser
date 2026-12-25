"""The exam: problems we once fixed by hand, with our fixes switched off. Can Claude fix them alone (selffix.py)?

    .venv\\Scripts\\python.exe tools\\try_selffix.py                 free: what each case looks like without our fixes
    .venv\\Scripts\\python.exe tools\\try_selffix.py --show higher   free: exactly what Claude would be shown
    .venv\\Scripts\\python.exe tools\\try_selffix.py --live          with Claude (stops at the cap)

Each answer is compared with our own reading of the same statement (fixes on): every date, debit, credit and balance.
Spend: out/selffix/ledger.json, one ledger for every run. A call is refused before it is made when the ledger plus
that call's worst cost would pass CAP_INR. Everything in out/ is private and not in git.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import pickle
import random
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests"), str(ROOT / "tools")]

OUT = ROOT / "out" / "selffix"
LEDGER = OUT / "ledger.json"
CAP_INR = 82.47  # the owner's, 25 Dec 2026: 5 rupees more than was spent before
USD_INR = 95.0  # on the high side, so the cap holds
PRICES = {"claude-haiku-5-5": (0.10, 0.50), "claude-sonnet-5-6": (2.0, 10.0)}  # USD a million tokens, in and out
MAX_OUT = {"claude-haiku-5-5": 16000, "claude-sonnet-5-6": 12000}
HAIKU, BIGGER = "claude-haiku-5-5", "claude-sonnet-5-6"


# ====================================================================== the money

class BudgetHit(RuntimeError):
    pass


def spent() -> dict:
    return json.loads(LEDGER.read_text("utf-8")) if LEDGER.exists() else {"inr": 0.0, "calls": 0, "log": []}


@contextmanager
def book_open():
    """The ledger, held by one process at a time and written back at the end."""
    lock = OUT / "ledger.lock"
    for _ in range(600):
        try:
            lock.mkdir()
            break
        except OSError:  # another process has it (Windows can answer "denied" while it is being removed)
            time.sleep(0.05)
    else:
        raise BudgetHit("the ledger is locked: remove out/selffix/ledger.lock if no run is going")
    try:
        book = spent()
        yield book
        LEDGER.write_text(json.dumps(book, indent=1), "utf-8")
    finally:
        lock.rmdir()


def cost(model: str, tokens_in: int, tokens_out: int) -> float:
    a, b = PRICES[model]
    return (tokens_in * a + tokens_out * b) / 1e6 * USD_INR


class Asker:
    """ask() for selffix.solve, behind the ledger."""

    def __init__(self, case: str, model: str, effort: str = "medium"):
        import anthropic
        self.client = anthropic.Anthropic(max_retries=0, timeout=240.0)
        self.case, self.model, self.effort = case, model, effort

    def __call__(self, system: str, schema: dict, messages: list) -> str | None:
        size = len(system) + sum(len(m["content"]) for m in messages)
        worst = cost(self.model, size // 2, MAX_OUT[self.model])  # two characters a token: more than it ever is
        with book_open() as book:  # the worst cost is set aside first, so runs side by side cannot pass the cap
            held = book["inr"] + sum(book.setdefault("held", {}).values())
            if held + worst > CAP_INR:
                raise BudgetHit(f"₹{held:.2f} spent or set aside of ₹{CAP_INR:.0f}; a {self.model} call could cost ₹{worst:.2f}")
            ticket = f"{self.case}:{time.time()}"
            book["held"][ticket] = worst
        t = time.perf_counter()
        # If the call fails, what was set aside stays set aside: a timed-out call may still have been charged
        response = self.client.messages.create(
            model=self.model, max_tokens=MAX_OUT[self.model], system=system, messages=messages,
            output_config={"effort": self.effort, "format": {"type": "json_schema", "schema": schema}})
        u = response.usage
        inr = cost(self.model, u.input_tokens or 0, u.output_tokens or 0)
        text = next((b.text for b in response.content if b.type == "text"), "")
        with book_open() as book:
            book["held"].pop(ticket, None)
            book["inr"] += inr
            book["calls"] += 1
            book["log"].append({"case": self.case, "model": self.model, "effort": self.effort, "in": u.input_tokens, "out": u.output_tokens,
                                "inr": round(inr, 4), "seconds": round(time.perf_counter() - t, 1), "stop": response.stop_reason})
        with (OUT / "answers.jsonl").open("a", encoding="utf-8") as f:  # hidden text only
            f.write(json.dumps({"case": self.case, "model": self.model, "asked": messages[-1]["content"], "answer": text}) + "\n")
        return text if response.stop_reason == "end_turn" else None


class PlanAsker:
    """The same question to a new Claude Code each time (the owner's own plan, no API money). For our tests on this
    laptop only: the bot must use the API key. It starts in an empty folder with nothing of ours loaded, so it cannot
    know this project, its notes or the answers."""

    def __init__(self, case: str, model: str, effort: str = "medium"):
        self.case, self.model, self.effort = case, model, effort
        self.exe = shutil.which("claude") or "claude"

    def __call__(self, system: str, schema: dict, messages: list) -> str | None:
        said = messages[0]["content"] if len(messages) == 1 else "\n\n".join(
            f"<{'your_last_answer' if m['role'] == 'assistant' else 'message'}>\n{m['content']}\n</{'your_last_answer' if m['role'] == 'assistant' else 'message'}>"
            for m in messages)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("ANTHROPIC_", "CLAUDE"))}  # never the paid key
        t = time.perf_counter()
        with tempfile.TemporaryDirectory() as empty:
            (Path(empty) / "system.txt").write_text(system, "utf-8")
            done = subprocess.run(
                [self.exe, "-p", "--model", self.model, "--effort", self.effort, "--safe-mode", "--tools", "", "--strict-mcp-config",
                 "--no-session-persistence", "--system-prompt-file", str(Path(empty) / "system.txt"),
                 "--json-schema", json.dumps(schema), "--output-format", "json"],
                input=said, capture_output=True, text=True, encoding="utf-8", cwd=empty, env=env, timeout=400, check=False)
        try:
            got = json.loads(done.stdout)
        except ValueError:
            raise BudgetHit(f"Claude Code gave no answer: {(done.stderr or done.stdout)[:200]}") from None
        if got.get("is_error"):  # the plan's limit, no sign-in
            raise BudgetHit(f"Claude Code: {str(got.get('result'))[:200]}")
        used = list(got.get("modelUsage", {}))
        if used != [self.model]:
            raise BudgetHit(f"asked for {self.model}, answered by {used}")
        answer = got.get("structured_output")
        text = json.dumps(answer) if answer else ""
        u = got["usage"]
        row = {"case": self.case, "model": self.model, "effort": self.effort, "out": u["output_tokens"],
               "in": u["input_tokens"] + u.get("cache_creation_input_tokens", 0) + u.get("cache_read_input_tokens", 0),
               "seconds": round(time.perf_counter() - t, 1)}
        with (OUT / "plan_calls.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
        with (OUT / "answers.jsonl").open("a", encoding="utf-8") as f:  # hidden text only
            f.write(json.dumps({"case": self.case, "model": self.model, "via": "plan", "asked": messages[-1]["content"], "answer": text}) + "\n")
        return text or None


# ====================================================================== our fixes, off

def our_fixes_off() -> ExitStack:
    from analyser import verify
    from analyser.readers import generic
    stack = ExitStack()
    stack.enter_context(mock.patch.dict(generic.FIXES, dict.fromkeys(generic.FIXES, False)))
    for name in ("_give_back_amounts", "_leave_out_box", "_split_stacked", "fill_rounded"):
        stack.enter_context(mock.patch.object(generic, name, lambda *a, **k: None))
    stack.enter_context(mock.patch.object(verify, "_opening_after_first_rows", lambda st: False))
    return stack  # shift_amounts and repair are not called here: read_statement is used directly


# ====================================================================== the cases

def mixed(views, _strength, rng: random.Random) -> int:
    """Some entries' amounts a little higher, some a little lower, some level, as a bank printed them for us."""
    import shake
    n = 0
    for v in views:
        for row in v.rows:
            dy = rng.choice((-0.4, 0.0, 0.4)) * v.pitch
            for w in shake._money_words(v, row):
                w.top += dy
                w.bottom += dy
                n += 1
    return n


def _amounts_as(change):
    def bend(views, fields, _rng) -> int:
        import re

        import shake
        n = 0
        for v in views:
            for row in v.rows:
                for w in shake._money_words(v, row, shake.MONEY) + (shake._balance_words(v, row) if fields == "all" else []):
                    m = re.match(r"^(\D*)([\d,]+\.\d\d)(\D*)$", w.text)
                    if m:
                        shake._retext(v, w, m.group(1) + change(m.group(2)) + m.group(3))
                        n += 1
        return n
    return bend


def _whole(text: str) -> str:
    from decimal import ROUND_HALF_UP, Decimal
    return f"{Decimal(text.replace(',', '')).quantize(Decimal(1), ROUND_HALF_UP):,}"


def _dates_as(mode_of):
    def bend(views, _strength, _rng) -> int:
        import shake

        from analyser.readers.parse import parse_date
        n, last = 0, None
        for v in views:
            gone = []
            for row in v.rows:
                words = [w for w in row.anchor.words if v.field(w) == "date"]
                day = parse_date(" ".join(w.text for w in words)) if words else None
                if day is None:
                    continue
                text = mode_of(day, last)
                last = day
                if text is not None:
                    shake._retext(v, words[0], text, keep="left")
                gone += words[1:] if text is not None else words
                n += 1
            v.geo.words[:] = [w for w in v.geo.words if not any(w is g for g in gone)]
        return n
    return bend


OWN_BENDS = {  # beside tools/shake.py's: rounding and dates in other forms than the ones banks gave us
    "amounts_cut_to_one_decimal": (_amounts_as(lambda t: t[:-1]), ["amounts"]),
    "amounts_in_whole_rupees": (_amounts_as(_whole), ["amounts"]),
    "date_without_year": (_dates_as(lambda day, last: day.strftime("%d %b")), [0]),
    "date_once_a_day": (_dates_as(lambda day, last: None if day == last else day.strftime("%d/%m/%Y")), [0]),
}


CASES = {  # name -> (statement, how it is bent or None, what it is)
    "higher": ("hdfc1.pdf", ("amounts_higher", 0.6), "amounts printed higher than their row (HDFC, bent)"),
    "lower": ("bob_0813_2025-12-01_2026-12-03.pdf", None, "amounts printed lower, real BOB statement (one entry really is off)"),
    "mixed": ("hdfc1.pdf", ("mixed", 0), "some higher, some lower, some level (HDFC, bent)"),
    "pagebreak": ("federal_5502_2026-11-01_2026-12-22.pdf", None, "entry cut by the page break, real Federal statement"),
    "tmb": ("tmb_2073_2026-09-01_2026-12-11.pdf", None, "opening balance printed after the first entries, real TMB statement"),
    "rounded": ("union_0117_2026-05-01_2026-12-15.pdf", None, "amounts printed to one decimal, real Union Bank statement"),
    # Never used while selffix.py was written: does it find problems nobody prepared it for?
    "new_date_below": ("hdfc1.pdf", ("date_on_second_line", 1.0), "the date on an entry's second line (HDFC, bent)"),
    "new_balance_low": ("hdfc1.pdf", ("balance_lower", 0.9), "the balance printed lower than its row (HDFC, bent)"),
    "new_jitter": ("hdfc1.pdf", ("jitter", 0.2), "every word a little up or down (HDFC, bent)"),
    "fresh_cut_figure": ("sbi_7951_2026-07-01_2026-09-30.pdf", ("page_cut", "amount_split"), "a figure cut in two by the page break (SBI, bent)"),
    "fresh_heading": ("sbi_7951_2026-07-01_2026-09-30.pdf", ("heading_repeated", "every_8"), "the heading printed again inside the table (SBI, bent)"),
    "fresh_half_lower": ("cub1.pdf", ("some_amounts_lower", 0.5), "half the entries' amounts printed lower (City Union, bent)"),
    "fresh_balance_high": ("cub1.pdf", ("balance_higher", 0.9), "the balance printed higher than its row (City Union, bent)"),
    # The bank's settings hidden too, as for a bank never seen: only the reader's general heading names are left
    "newbank_lower": ("bob_0813_2025-12-01_2026-12-03.pdf", None, "amounts printed lower, bank's settings hidden too"),
    "newbank_pagebreak": ("federal_5502_2026-11-01_2026-12-22.pdf", None, "entry cut by the page break, bank's settings hidden too"),
}


class Case:
    def __init__(self, name: str):
        from conftest import find_statement, load_passwords
        self.name = name
        file, self.bend, self.what = CASES[name]
        self.path = find_statement(file)
        self.password = load_passwords().get(file)
        self._load()

    def _load(self) -> None:
        """Our own reading (fixes on) and the pages' layouts, kept on disk: reading a PDF is the slow part."""
        cache = OUT / "cache" / f"{self.path.stem}.pickle"
        if not cache.exists():
            from analyser.engine import load_statement
            from analyser.readers.layout import page_geometry_sets
            from analyser.readers.parallel import page_layouts
            from analyser.unlock import open_statement
            good = load_statement(self.path, self.password)
            opt = good.reader_options
            key = (opt.y_tolerance, opt.use_text_flow)
            with open_statement(self.path, self.password) as pdf:
                texts = [p.extract_text() or "" for p in pdf.pages]
                n = len(pdf.pages)
            found = page_layouts(self.path, self.password, n, [key])
            if found:
                geos = found[key]
            else:
                with open_statement(self.path, self.password) as pdf:
                    geos = [page_geometry_sets(p, [key])[0] for p in pdf.pages]
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_bytes(pickle.dumps((good, opt, geos, texts)))
        self.good, self.opt, self.geos, self.texts = pickle.loads(cache.read_bytes())
        if name_hidden := self.name.startswith("newbank"):
            from analyser.readers.generic import ReaderOptions
            plain = ReaderOptions()
            if (plain.y_tolerance, plain.use_text_flow) != (self.opt.y_tolerance, self.opt.use_text_flow):
                raise SystemExit("this bank needs its own page settings")
            self.opt = plain
        self.bank = "New bank" if name_hidden else self.good.statement.bank
        if self.bend:
            import shake
            views = shake._views(self.geos, self.opt)
            kind, strength = self.bend
            fn = mixed if kind == "mixed" else OWN_BENDS[kind][0] if kind in OWN_BENDS else shake.SHAKES[kind].fn
            fn(views, strength, random.Random(f"7:{kind}"))
            for v in views:
                shake._rebuild(v)

    def read(self, geos):
        from analyser.readers.generic import read_statement
        return read_statement(_Texts(self.texts), self.bank, self.opt, statement_no=1, geometries=geos)

    def compare(self, st) -> str:
        """Against our own reading: figures, then descriptions."""
        want = [(t.date, t.debit, t.credit, t.balance) for t in self.good.statement.transactions]
        got = [(t.date, t.debit, t.credit, t.balance) for t in st.transactions]
        if got == want:
            texts = sum(a.description != b.description for a, b in
                        zip(st.transactions, self.good.statement.transactions, strict=True))
            return f"SAME as our own reading, all {len(want)} entries" + (f" ({texts} descriptions differ)" if texts else "")
        left = list(want)
        wrong = 0
        for g in got:
            if g in left:
                left.remove(g)
            else:
                wrong += 1
        return f"DIFFERS: {len(got)} entries read, {len(want)} real; {wrong} wrong, {len(left)} missing"


class _Page:
    def __init__(self, text):
        self.text = text

    def extract_text(self, *a, **k):
        return self.text


class _Texts:
    """Stands in for the open PDF: read_statement needs only its pages' plain text once it has the layouts."""

    def __init__(self, texts):
        self.pages = [_Page(t) for t in texts]


def off_text(check) -> str:
    n = len({b.index for b in check.breaks})
    return "adds up" if check.ok else f"{n} entries off" + (f", {'; '.join(check.problems)[:90]}" if check.problems else "")


def possible(file: str) -> list[list]:
    """Every layout problem that breaks this statement with our fixes off. Free."""
    import shake

    from analyser.verify import verify
    out = []
    kinds = {k: list(s.strengths) for k, s in shake.SHAKES.items()} | {k: v[1] for k, v in OWN_BENDS.items()}
    for kind, strengths in kinds.items():
        strength = random.Random(f"{file}:{kind}").choice(strengths)
        CASES["scan"] = (file, (kind, strength), "")
        try:
            case = Case("scan")
            with our_fixes_off():
                st = case.read(copy.deepcopy(case.geos))
                if st.transactions and not verify(st).ok:
                    out.append([file, [kind, strength]])
        except Exception:  # noqa: BLE001, S112 - a problem this statement cannot have
            continue
    return out


def draw(files: list[str], n: int, seed: str) -> list[list]:
    """The blind test: n different problems, picked by the seed, spread over the statements. Kept so it can be repeated."""
    from concurrent.futures import ProcessPoolExecutor
    with ProcessPoolExecutor(4) as pool:
        pots = dict(zip(files, pool.map(possible, files), strict=True))
    rng = random.Random(seed)
    used = {c[1][0] + c[0] for c in CASES.values() if c[1]}
    picked, kinds, by_file = [], set(), dict.fromkeys(files, 0)
    everything = [c for pot in pots.values() for c in pot if c[1][0] + c[0] not in used]
    rng.shuffle(everything)
    for limit in (1, 2, 3):
        for file, bend in everything:
            if len(picked) < n and bend[0] not in kinds and by_file[file] < limit:
                picked.append([file, bend])
                kinds.add(bend[0])
                by_file[file] += 1
    print({f[:12]: len(p) for f, p in pots.items()}, "problems that break it")
    return picked


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--plan", action="store_true", help="ask a new Claude Code each time instead of the paid API")
    ap.add_argument("--show")
    ap.add_argument("--only", nargs="*", default=list(CASES))
    ap.add_argument("--tries", type=int, default=3)
    ap.add_argument("--bigger", action="store_true", help="the bigger model instead of Haiku (dear)")
    ap.add_argument("--then-bigger", action="store_true", help="Haiku first, and the bigger model only when Haiku does not solve it")
    ap.add_argument("--effort", choices=["low", "medium", "high"], default="medium")
    ap.add_argument("--draw", help="pick a blind test with this seed from the statements in --files and save it")
    ap.add_argument("--files", nargs="*", default=[])
    ap.add_argument("--blind", help="use the test drawn with this seed: cases blind1, blind2, ...")
    args = ap.parse_args()
    if args.draw:
        OUT.mkdir(parents=True, exist_ok=True)
        (OUT / f"blind_{args.draw}.json").write_text(json.dumps(draw(args.files, 10, args.draw)), "utf-8")
        return 0
    if args.blind:
        for k, (file, bend) in enumerate(json.loads((OUT / f"blind_{args.blind}.json").read_text("utf-8")), 1):
            bend[1] = tuple(bend[1]) if isinstance(bend[1], list) else bend[1]
            CASES[f"blind{k}"] = (file, tuple(bend), f"{bend[0]} {bend[1]} ({file[:9]})")
    sys.stdout.reconfigure(encoding="utf-8")
    OUT.mkdir(parents=True, exist_ok=True)
    from analyser import selffix
    from analyser.verify import verify

    if args.show:
        case = Case(args.show)
        with our_fixes_off():
            def show(_system, _schema, messages):
                print(messages[-1]["content"])
            selffix.solve(case.geos, case.opt, case.read, show, tries=1)
        return 0

    ask_of = None
    if args.live and not args.plan:
        from analyser.frontends.tgbot import load_env_file
        load_env_file(ROOT / ".env")
    if args.live or args.plan:
        model = BIGGER if args.bigger else HAIKU

        def ask_of(name):
            return (PlanAsker if args.plan else Asker)(name, model, args.effort)

        def bigger_of(name):
            return (PlanAsker if args.plan else Asker)(name, BIGGER, args.effort) if args.then_bigger else None

    for name in args.only:
        case = Case(name)
        print(f"\n== {name}: {case.what}", flush=True)
        t = time.perf_counter()
        with our_fixes_off():
            before = case.read(copy.deepcopy(case.geos))
            check = verify(before)
            print(f"   our fixes off: {off_text(check)} of {len(before.transactions)} · {case.compare(before)} "
                  f"· {time.perf_counter() - t:.0f}s", flush=True)
            if ask_of is None:
                continue
            t = time.perf_counter()
            calls = len([x for x in spent()["log"] if x["case"] == name])
            try:
                got = selffix.solve(case.geos, case.opt, case.read, ask_of(name), tries=args.tries, bigger=bigger_of(name))
            except BudgetHit as e:
                print(f"   STOPPED: {e}")
                return 1
            for k, step in enumerate(got.tries, 1):
                print(f"   try {k}: {step['problem']}\n          -> {step['outcome']}")
            print(f"   RESULT: {'USABLE' if got.usable else f'CHECK, {got.doubt} in doubt' if got.to_check else 'NOT USED'} · {off_text(got.check)} · {case.compare(got.statement)} · {time.perf_counter() - t:.0f}s "
                  f"· ₹{sum([x['inr'] for x in spent()['log'] if x['case'] == name][calls:]):.2f}", flush=True)
            if got.code:
                (OUT / f"{name}{'_bigger' if args.bigger else ''}.py").write_text(
                    f"# {got.problem}\n{got.code}\n", "utf-8")
    if args.live and not args.plan:
        print(f"\nSpent so far: ₹{spent()['inr']:.2f} of ₹{CAP_INR:.0f} in {spent()['calls']} calls")
    return 0


if __name__ == "__main__":
    sys.exit(main())
