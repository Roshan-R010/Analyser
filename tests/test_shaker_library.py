"""Real statements bent by the shaker (tools/shake.py): amounts and balances printed higher or lower than
their row. Each must keep reading as well as it does today, so a later change cannot quietly break it.
Needs the private statements (skipped without them)."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

# (statement, shake, strength, the worst verdict allowed)
#   READ: every balance adds up, the totals match the statement's own
#   CHECK: a report with pages to check (never refused, never wrongly suspicious)
CASES = [
    # BOB: ruled lines between entries (the layout that printed its withdrawals lower)
    ("BOB.pdf", "amounts_lower", 0.3, "READ"),
    ("BOB.pdf", "amounts_lower", 0.6, "READ"),
    ("BOB.pdf", "amounts_lower", 0.9, "CHECK"),
    ("BOB.pdf", "amounts_higher", 0.3, "READ"),
    ("BOB.pdf", "amounts_higher", 0.6, "READ"),
    ("BOB.pdf", "amounts_higher", 0.9, "READ"),
    ("BOB.pdf", "balance_lower", 0.6, "READ"),
    ("BOB.pdf", "balance_lower", 0.9, "CHECK"),  # balances read one entry off: our gap, never suspicious
    ("BOB.pdf", "balance_higher", 0.9, "READ"),
    # HDFC: no lines between entries
    ("hdfc1.pdf", "amounts_lower", 0.3, "READ"),
    ("hdfc1.pdf", "amounts_lower", 0.6, "READ"),
    ("hdfc1.pdf", "amounts_higher", 0.3, "CHECK"),  # amounts put back by the balances (amount_shift.py)
    ("hdfc1.pdf", "balance_lower", 0.6, "READ"),
    # Axis
    ("axis_sample", "amounts_higher", 0.6, "READ"),
    ("axis_sample", "balance_lower", 0.6, "CHECK"),  # was wrongly suspicious once
]
RANK = {"READ": 0, "CHECK": 1}

_libs: dict = {}


def _lib(name: str):
    import shake
    from conftest import find_statement
    if find_statement(shake.resolve(name)) is None:
        pytest.skip(f"private statement {name} not present")
    if name not in _libs:
        lib = shake.load_library_statement(name)
        shake.parse_once(lib)
        _libs[name] = lib
    return _libs[name]


@pytest.mark.parametrize(("name", "shake_name", "strength", "worst"), CASES,
                         ids=[f"{c[0].split('.')[0]}-{c[1]}-{c[2]}" for c in CASES])
def test_a_bent_statement_reads_as_well_as_today(name, shake_name, strength, worst):
    import shake
    lib = _lib(name)
    bent, changed = shake.bend(lib, shake.SHAKES[shake_name], strength, 1)
    assert changed, "the shake found nothing to bend"
    outcome, _, crash = shake.read_bent(lib, bent)
    verdict, detail, _ = shake.judge(lib, outcome, crash)
    assert verdict in RANK and RANK[verdict] <= RANK[worst], f"{verdict}: {detail}"
