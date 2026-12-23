"""The real Claude on made-up statements that print their opening balance in odd places (tests/opening_cases.py).

    .venv\\Scripts\\python.exe tools\\try_opening.py ["part of a case's name"]

Spend: one ledger file (out/opening/ledger.json) for every run. A call's worst cost is set aside before it is
made, and it is refused when that would pass CAP_INR. Prices: Haiku 5.5, as in try_2c.py."""
from __future__ import annotations

import json
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests"), str(ROOT / "tools")]

LEDGER = ROOT / "out" / "opening" / "ledger.json"
CAP_INR = 5.0


class MeteredClient:
    """anthropic.Anthropic() behind the ledger. No retries: a retry would not be counted."""

    lock = threading.Lock()
    held = 0.0

    def __init__(self):
        import anthropic
        self._real = anthropic.Anthropic(max_retries=0, timeout=90.0)
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        from try_2c import IN_USD, OUT_USD, USD_INR, WORST_CALL_INR
        with self.lock:
            book = spent()
            if book["inr"] + MeteredClient.held + WORST_CALL_INR > CAP_INR:
                raise RuntimeError(f"cap: Rs {book['inr']:.2f} spent of {CAP_INR:.0f}")
            MeteredClient.held += WORST_CALL_INR
        cost = WORST_CALL_INR  # a call that fails half way may still be billed: counted at its worst
        try:
            response = self._real.beta.messages.create(**kw)
            u = response.usage
            cost = ((u.input_tokens or 0) * IN_USD + (u.output_tokens or 0) * OUT_USD) * USD_INR
            return response
        finally:
            with self.lock:
                MeteredClient.held -= WORST_CALL_INR
                book = spent()
                book["inr"] += cost
                book["calls"] += 1
                LEDGER.write_text(json.dumps(book, indent=1), "utf-8")


def spent() -> dict:
    return json.loads(LEDGER.read_text("utf-8")) if LEDGER.exists() else {"inr": 0.0, "calls": 0}


def main() -> None:
    from opening_cases import CASES, KNOWN, NEW, html, make_excel

    from analyser import service
    from analyser.frontends.tgbot import load_env_file
    from analyser.layout_ai import LayoutReader
    from analyser.report.render import print_pdf

    load_env_file(ROOT / ".env")
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    want = {"ok": "ok", "claude": "ok", "check": "check", "suspicious": "suspicious"}
    with tempfile.TemporaryDirectory() as tmp:
        jobs = []
        only = " ".join(sys.argv[1:])  # part of a case's name: just those
        for i, case in enumerate(CASES):
            if only not in case.name:
                continue
            for bank, label in ((KNOWN, "known"), (NEW, "new")):
                if label == "new" and case.want == "suspicious":
                    continue  # refused or passed on: step 2b's business, not this one's
                path = Path(tmp) / f"{i}_{label}.pdf"
                print_pdf(html(case, bank), path)
                jobs.append((case.name, label, want[case.want], path))
        if not only:
            jobs.append(("Excel, Balance B/F", "known", "ok", make_excel(Path(tmp) / "x.xlsx")))

        def run(job):
            name, label, expected, path = job
            reader = LayoutReader(MeteredClient())
            got = service.read_file(path, layout_reader=reader)
            return name, label, expected, got.status, reader.calls

        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(run, jobs))
    for name, label, expected, got, calls in results:
        print(f"{'PASS' if got == expected else 'FAIL'}  {label:5}  {got:10}  Claude calls {calls}  {name}")
    book = spent()
    print(f"{sum(r[2] == r[3] for r in results)} of {len(results)} right. "
          f"Rs {book['inr']:.2f} spent in {book['calls']} calls (cap Rs {CAP_INR:.0f})")


if __name__ == "__main__":
    main()
