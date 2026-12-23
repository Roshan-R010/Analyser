"""Problems real banks gave us, together: each alone was fixed, but two at once still stopped the reader."""
from __future__ import annotations

from decimal import Decimal as D
from itertools import product

import pytest
from hard_statement import build, entries
from test_opening import pointing_at

from analyser import service
from analyser.layout_ai import LayoutReader


def read(path, **how):
    out = service.read_file(build(path / "s.pdf", **how))
    assert out.loaded is not None, out.message
    return out, out.loaded.statement.transactions


def right(tx, decimals=2) -> bool:
    """Every entry as made. The first amount has no balance before it to get its paise back from."""
    want = entries()
    slack = {2: D(0), 1: D("0.05"), 0: D("0.50")}[decimals]
    return (len(tx) == len(want) and all(t.date == w[0] and t.balance == w[3] for t, w in zip(tx, want))
            and all(t.credit - t.debit == w[2] for t, w in list(zip(tx, want))[1:])
            and abs(tx[0].credit - tx[0].debit - want[0][2]) <= slack)


@pytest.mark.parametrize(("sign", "decimals", "cut", "carried"),
                         list(product(("(Cr)", "-"), (2, 1, 0), (True, False), (True, False))))
def test_cut_entries_with_every_way_of_printing_amounts(tmp_path, sign, decimals, cut, carried):
    out, tx = read(tmp_path, sign=sign, decimals=decimals, cut=cut, carried=carried)
    assert out.status == service.OK and right(tx, decimals), out.message
    assert not any("forward" in t.description.lower() for t in tx)


def test_everything_at_once(tmp_path):
    how = {"decimals": 1, "carried": True, "box": True, "other_opening": True, "shifts": (5, -5, 7, -7)}
    out, tx = read(tmp_path, **how)
    assert out.status == service.CHECK and right(tx, 1)  # the opening balance only
    path = tmp_path / "s.pdf"
    out = service.read_file(path, layout_reader=LayoutReader(pointing_at(path, "73,050.28")))
    assert out.status == service.OK


def test_one_entry_that_is_off_does_not_switch_the_rounding_off():
    from datetime import date

    from analyser.model import Statement, Transaction
    from analyser.readers.generic import ReaderOptions, fill_rounded
    from analyser.verify import verify
    bal, tx = D("1000.00"), []
    for i, amount in enumerate(("10.24", "20.48", "30.33", "40.51", "50.07", "60.62", "70.18", "80.96")):
        bal += D(amount)
        tx.append(Transaction(date(2026, 1, i + 1), "x", credit=D(amount).quantize(D("0.1")), balance=bal))
    tx[4].balance += 500  # one balance that is really wrong
    st = Statement(bank="x", opening_balance=D("1000.00"), transactions=tx)
    fill_rounded(st, ReaderOptions())
    assert [b.index for b in verify(st).breaks] == [4, 5], "the wrong one shows, the paise do not"


def test_claude_names_a_bank_we_do_not_know_even_when_we_found_the_customers_name(tmp_path):
    from test_new_bank import FakeClaude, answer
    path = build(tmp_path / "s.pdf")
    claude = FakeClaude(answer(bank_name="Nilgiri Peoples Bank Ltd", columns=[
        {"heading": h, "field": f} for h, f in (("Txn Date", "date"), ("Narration", "description"),
                                                ("Amount(Rs.)", "amount"), ("Balance(Rs.)", "balance"))]))
    out = service.read_file(path, layout_reader=LayoutReader(claude))
    st = out.loaded.statement
    assert out.status == service.OK and st.bank == "Nilgiri Peoples Bank Ltd" and "NEW BANK" not in out.message
    assert st.account_holder == "PONNUSAMY TEXTILES" and {t.bank for t in st.transactions} == {st.bank}
    assert out.loaded.suggested_profile["name"] == st.bank and len(claude.requests) == 1


def test_the_label_beside_the_name_is_no_part_of_it():
    from analyser.details import read_details
    for label in ("Statement Period : 01-02-2026 to 28-02-2026", "Account No : 510210099887766", "Product : CA",
                  "Nominee Name : X", "Opening Balance : 5.00"):
        assert read_details(f"Customer Name : PONNUSAMY TEXTILES {label}").holder == "PONNUSAMY TEXTILES", label


def test_a_bounce_whose_reason_runs_into_the_next_column(tmp_path):
    from analyser.analysis import analyse
    from analyser.sections.returns import FUNDS
    out, _ = read(tmp_path)
    assert [b.kind for b in analyse([out.loaded]).returns.bounces] == [FUNDS]


@pytest.mark.parametrize("off", [14, -14, 18, -18])
@pytest.mark.parametrize(("sign", "decimals"), [("(Cr)", 2), ("(Cr)", 1), ("-", 2)])
def test_an_amount_printed_in_its_neighbours_row_goes_back(tmp_path, monkeypatch, sign, decimals, off):
    import hard_statement
    raw = [(d, w, a, off if i in (5, 14, 19) else 0) for i, (d, w, a, _) in enumerate(hard_statement.RAW)]
    monkeypatch.setattr(hard_statement, "RAW", raw)
    out, tx = read(tmp_path, sign=sign, decimals=decimals, shifts=(off,), carried=True)
    assert out.status == service.OK and right(tx, decimals), out.message


def test_the_whole_hard_statement(tmp_path):
    out, tx = read(tmp_path, decimals=1, carried=True, box=True, other_opening=True, shifts=(5, -5, 7, -7, 14))
    assert out.status == service.CHECK and right(tx, 1)  # only the opening balance is left, for Claude


def test_a_wrong_amount_in_the_neighbours_row_is_not_moved(tmp_path, monkeypatch):
    """The figures must follow for both entries: an edited balance stays where it is, and shows."""
    import hard_statement
    good = hard_statement.entries()
    raw = [(d, w, a, 14 if i == 5 else 0) for i, (d, w, a, _) in enumerate(hard_statement.RAW)]
    monkeypatch.setattr(hard_statement, "RAW", raw)
    edited = [(*e[:3], e[3] + (1000 if i == 5 else 0), 14 if i == 5 else 0) for i, e in enumerate(good)]
    monkeypatch.setattr(hard_statement, "entries", lambda: edited)
    out = service.read_file(build(tmp_path / "s.pdf", shifts=(14,)))
    assert out.status != service.OK
