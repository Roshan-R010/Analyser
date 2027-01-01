"""An entry whose date cannot be read (a misprint, 31/02/2026) is never left out in silence. Invented text only."""
from __future__ import annotations

import pytest
from made_pdf import pdf, table

from analyser import service
from analyser.analysis import analyse

MOVES = [(0, 2500), (4000, 0), (0, 1500), (1000, 0), (0, 750), (300, 0)]
DAYS = (3, 5, 9, 14, 20, 26)
KARNATAKA = "Karnataka Bank Ltd, IFSC KARB0000123"  # no profile of ours
KOTAK = "Kotak Mahindra Bank, IFSC KKBK0001234"


def rows():
    balance, out = 10000, []
    for d, (dr, cr) in zip(DAYS, MOVES, strict=True):
        balance += cr - dr
        out.append((f"{d:02}/02/2026", "UPI/RAMESH" if dr else "NEFT SALARY", f"{dr:,}.00" if dr else "",
                    f"{cr:,}.00" if cr else "", f"{balance:,}.00"))
    return out


def read(tmp_path, bank, entries):
    return service.read_file(pdf(tmp_path / "a.pdf", [table(bank, entries)]))


@pytest.mark.parametrize("bank", [KARNATAKA, KOTAK], ids=["new bank", "known bank"])
def test_the_same_statement_with_good_dates_adds_up(tmp_path, bank):
    got = read(tmp_path, bank, rows())
    assert got.status == service.OK and len(got.loaded.statement.transactions) == 6


@pytest.mark.parametrize("bank", [KARNATAKA, KOTAK], ids=["new bank", "known bank"])
@pytest.mark.parametrize("bad", ["31/02/2026", "26/13/2026", "2O/02/2026", "30-Fbe-2026"])
@pytest.mark.parametrize("at", [[5], [3, 4, 5], [0], [2]], ids=["last", "last three", "first", "middle"])
def test_it_is_never_left_out_in_silence(tmp_path, bank, bad, at):
    entries = rows()
    for i in at:
        entries[i] = (bad, *entries[i][1:])
    got = read(tmp_path, bank, entries)
    assert got.status in (service.CHECK, service.REJECTED) and "every balance adds up" not in got.message
    if got.ok:
        analyse([got.loaded])


@pytest.mark.parametrize("at", [0, 15, 29], ids=["first", "middle", "last"])
def test_in_a_long_statement_the_message_says_which_page_to_check(tmp_path, at):
    balance, entries = 90000, []
    for i in range(30):
        balance -= 100 + i
        entries.append((f"{i % 28 + 1:02}/{i // 28 + 1:02}/2026", "UPI/RAMESH", f"{100 + i}.00", "", f"{balance:,}.00"))
    entries[at] = ("31/02/2026", *entries[at][1:])
    got = read(tmp_path, KOTAK, entries)
    assert got.status == service.CHECK and "Check page 1 by hand" in got.message
    assert len(got.loaded.statement.transactions) == 29
    analyse([got.loaded])


@pytest.mark.parametrize("bank", [KARNATAKA, KOTAK], ids=["new bank", "known bank"])
@pytest.mark.parametrize("at", [0, 2, 5])
def test_between_ruled_lines_too(tmp_path, bank, at):
    pytest.importorskip("playwright")
    from test_new_bank_files import make_pdf
    entries = rows()
    entries[at] = ("31/02/2026", *entries[at][1:])
    line = "<tr>{}</tr>".format
    cells = "".join(line("".join(f"<td>{c}</td>" for c in r)) for r in entries)
    head = "".join(f"<th>{h}</th>" for h in ("Date", "Particulars", "Debit", "Credit", "Balance"))
    got = service.read_file(make_pdf(tmp_path / "r.pdf", f"<style>table{{width:100%;border-collapse:collapse}}td,th{{border:1px solid}}</style>"
                                                         f"<p>{bank}</p><table>{line(head)}{cells}</table>"))
    assert got.status in (service.CHECK, service.REJECTED) and "every balance adds up" not in got.message


@pytest.mark.parametrize("at", [9, 10, 19], ids=["foot of page 1", "top of page 2", "last of all"])
def test_at_a_page_break_too(tmp_path, at):
    balance, entries = 90000, []
    for i in range(20):
        balance -= 100 + i
        entries.append((f"{i + 1:02}/01/2026", "UPI/RAMESH", f"{100 + i}.00", "", f"{balance:,}.00"))
    entries[at] = ("32/01/2026", *entries[at][1:])
    got = service.read_file(pdf(tmp_path / "a.pdf", [table(KOTAK, entries[:10]), table(KOTAK, entries[10:])]))
    assert got.status in (service.CHECK, service.REJECTED) and "every balance adds up" not in got.message


@pytest.mark.parametrize("at", [0, 2, 5])
def test_in_an_excel_file_too(tmp_path, at):
    from test_excel import book
    entries = rows()
    entries[at] = ("31/02/2026", *entries[at][1:])
    got = service.read_file(book(tmp_path, [[KOTAK], ["Date", "Particulars", "Debit", "Credit", "Balance"], *map(list, entries)]))
    assert got.status in (service.CHECK, service.REJECTED) and "every balance adds up" not in got.message
