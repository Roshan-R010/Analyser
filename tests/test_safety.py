"""Files that are no statement (a letter, a scan, a bill) and files that mean harm: refused before they cost anything."""
from __future__ import annotations

import time

import pytest
from conftest import REAL_LOOK_APART
from made_pdf import LETTER, bill_rows, lines, pdf, stream, table

from analyser import safety, service

LAUNCH = b"/OpenAction<</S/Launch/F(calc.exe)>>"
SCRIPT = b"/OpenAction<</S/JavaScript/JS(app.alert\\(1\\))>>"


class Claude:
    """Says whether the page is a statement, and counts what it is asked."""

    def __init__(self, no=False):
        self.no, self.calls = no, 0

    def read(self, text):
        self.calls += 1

    def repair(self, text):
        self.calls += 1

    def said_no(self, text):
        return self.no and self.calls > 0


class NoPurse:
    calls, inr, by_model = 0, 0.0, {}

    def ask(self, *_):
        raise AssertionError("Claude was asked to write a fix")
    bigger = ask


def test_a_letter_is_not_a_statement_and_claude_is_not_asked(tmp_path):
    claude = Claude()
    got = service.read_file(pdf(tmp_path / "a.pdf", [LETTER]), layout_reader=claude)
    assert (got.status, got.ok, claude.calls) == (service.NOT_STATEMENT, False, 0)
    assert "bank statement" in got.message


@pytest.mark.parametrize("words", [[], lines("Scanned by CamScanner")])
def test_a_scan_is_told_apart_and_claude_is_not_asked(tmp_path, words):
    claude = Claude()
    got = service.read_file(pdf(tmp_path / "a.pdf", [words] * 3, image=True), layout_reader=claude)
    assert (got.status, claude.calls) == (service.SCAN, 0)
    assert "scan" in got.message.lower() and "photo" in got.message.lower()


def test_a_statement_with_a_picture_for_a_cover_is_no_scan(tmp_path):
    made = pdf(tmp_path / "a.pdf", [[], table("Some Bank", bill_rows(True))], image=True)
    assert safety.look(made) == ""


def test_a_short_statement_that_never_says_balance_goes_on_to_claude(tmp_path):
    claude = Claude()
    made = pdf(tmp_path / "a.pdf", [table("The account of Asha, page 1 of 1", bill_rows(True)[:4], ("Day", "Story", "Taken", "Given", "Left"))])
    service.read_file(made, layout_reader=claude)
    assert claude.calls


def test_text_in_a_font_we_cannot_read_is_not_called_anything(tmp_path):
    made = pdf(tmp_path / "a.pdf", [lines(*["Gsv xli jwpq zzkk vvrt qwpp bnmk lkjh"] * 9)])
    assert safety.look(made) == ""


def test_claude_says_it_is_no_statement(tmp_path):
    made = pdf(tmp_path / "a.pdf", [table("TAX INVOICE ABC Traders", bill_rows(False))])
    claude = Claude(no=True)
    got = service.read_file(made, layout_reader=claude)
    assert got.status == service.NOT_STATEMENT and claude.calls == 1
    assert not service.wants_self_fix(made, got, claude)


def test_a_shops_account_that_adds_up_is_refused_when_claude_says_no(tmp_path):
    made = pdf(tmp_path / "a.pdf", [table("ABC Traders, your account with us", bill_rows(True))])
    assert service.read_file(made, layout_reader=Claude(no=True)).status == service.NOT_STATEMENT


def test_a_statement_that_adds_up_with_its_banks_code_counts_more_than_claudes_no(tmp_path):
    made = pdf(tmp_path / "a.pdf", [table("Karnataka Bank Ltd, IFSC KARB0000123", bill_rows(True))])
    assert service.read_file(made, layout_reader=Claude(no=True)).status == service.OK


def test_a_bill_never_gets_a_suspicious_report_when_claude_gives_no_answer(tmp_path):
    made = pdf(tmp_path / "a.pdf", [table("TAX INVOICE ABC Traders", bill_rows(False))])
    claude = Claude()
    first = service.read_file(made, layout_reader=claude)
    assert first.status == service.REJECTED
    assert not service.self_fix(made, None, first, claude, NoPurse()).ok


# ---------------------------------------------------------------- files that mean harm

def test_a_pdf_that_starts_a_program_is_refused(tmp_path):
    made = pdf(tmp_path / "a.pdf", [table("Some Bank", bill_rows(True))], catalog=LAUNCH)
    got = service.read_file(made, layout_reader=Claude())
    assert got.status == service.UNSAFE and not got.ok


def test_a_program_behind_a_link_on_a_page_is_found_too(tmp_path):
    made = pdf(tmp_path / "a.pdf", [table("Some Bank", bill_rows(True))],
               extra=[b"<</Type/Annot/Subtype/Link/Rect[0 0 9 9]/A<</S/Launch/F(x.exe)>>>>"])
    assert safety.look(made) == service.UNSAFE


def test_a_small_file_that_opens_to_something_huge_is_refused_quickly(tmp_path):
    bomb = stream(b"\x00" * (safety.MAX_STREAM + 1000))
    made = pdf(tmp_path / "a.pdf", [table("Some Bank", bill_rows(True))], extra=[bomb])
    assert made.stat().st_size < 2_000_000
    start = time.monotonic()
    assert safety.look(made) == service.UNSAFE
    assert time.monotonic() - start < 10


def test_a_file_packed_twice_cannot_hide_its_size(tmp_path):
    import zlib
    inner = zlib.compress(b"\x00" * (safety.MAX_STREAM + 1000))
    twice = stream(inner).replace(b"/Filter/FlateDecode", b"/Filter[/FlateDecode/FlateDecode]")
    assert safety.look(pdf(tmp_path / "a.pdf", [table("Some Bank", bill_rows(True))], extra=[twice])) == service.UNSAFE


def test_a_statement_with_a_script_is_read_because_real_banks_send_them(tmp_path):
    made = pdf(tmp_path / "a.pdf", [table("Karnataka Bank Ltd, IFSC KARB0000123", bill_rows(True))], catalog=SCRIPT)
    assert service.read_file(made).status == service.OK


def test_the_owners_copy_has_no_script_and_no_attachment(tmp_path):
    made = pdf(tmp_path / "a.pdf", [table("Some Bank", bill_rows(True))], catalog=SCRIPT + b"/Names<</EmbeddedFiles<</Names[(x)101 0 R]>>>>",
               extra=[b"<</Type/Annot/Subtype/Link/Rect[0 0 9 9]/A<</S/JavaScript/JS(1)>>>>", b"<</Type/Filespec/F(x.exe)/EF<</F 102 0 R>>>>",
                      stream(b"MZ", b"/Type/EmbeddedFile")])
    assert safety.extras(made)
    assert safety.clean_copy(made, None, tmp_path / "clean.pdf")
    assert not safety.extras(tmp_path / "clean.pdf")
    import pdfplumber
    with pdfplumber.open(tmp_path / "clean.pdf") as doc:
        assert "Steel rods" in doc.pages[0].extract_text()


# ---------------------------------------------------------------- in a process of its own

def test_the_look_from_a_process_of_its_own_says_the_same(tmp_path):
    good = pdf(tmp_path / "good.pdf", [table("Some Bank", bill_rows(True))])
    harm = pdf(tmp_path / "harm.pdf", [LETTER], catalog=LAUNCH)
    assert (REAL_LOOK_APART(good), REAL_LOOK_APART(harm)) == ("", service.UNSAFE)


@pytest.mark.parametrize("start", ["raise SystemExit(1)", "import time; time.sleep(30)", "import no_such_module"])
def test_a_check_that_cannot_start_on_our_server_refuses_nobody(tmp_path, monkeypatch, start):
    monkeypatch.setattr(safety, "SECONDS", 1)
    monkeypatch.setattr(safety, "_START", start)
    assert REAL_LOOK_APART(pdf(tmp_path / "a.pdf", [LETTER])) == ""


def test_a_file_that_breaks_the_process_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(safety, "_START", "import os; print('ready', flush=True); os._exit(9)")
    assert REAL_LOOK_APART(pdf(tmp_path / "a.pdf", [LETTER])) == service.UNSAFE


def test_a_look_that_never_ends_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(safety, "SECONDS", 1)
    monkeypatch.setattr(safety, "_START", "import time; print('ready', flush=True); time.sleep(30)")
    start = time.monotonic()
    assert REAL_LOOK_APART(pdf(tmp_path / "a.pdf", [LETTER])) == service.UNSAFE
    assert time.monotonic() - start < 10


def test_that_process_gets_none_of_our_keys(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "secret")
    seen = {}
    real = safety.subprocess.run

    def run(*a, **k):
        seen.update(k["env"])
        return real(*a, **k)
    monkeypatch.setattr(safety.subprocess, "run", run)
    REAL_LOOK_APART(pdf(tmp_path / "a.pdf", [LETTER]), "Pw#1")
    assert not set(seen) - {"SYSTEMROOT"}


def test_a_locked_or_broken_file_is_left_to_the_reader(tmp_path):
    broken = tmp_path / "a.pdf"
    broken.write_bytes(b"%PDF-1.4 nothing here")
    assert safety.look(broken) == ""
    assert service.read_file(broken).status == service.UNREADABLE


# ---------------------------------------------------------------- Claude's answer

def test_claudes_no_is_remembered_for_that_page_only():
    from test_new_bank import ODD_PAGE, FakeClaude, answer

    from analyser.layout_ai import LayoutReader
    reader = LayoutReader(FakeClaude(answer(is_bank_statement=False)))
    assert not reader.said_no(ODD_PAGE)
    assert reader.read(ODD_PAGE) is None and reader.said_no(ODD_PAGE) and not reader.said_no("another page")
    yes = LayoutReader(FakeClaude(answer()))
    yes.read(ODD_PAGE)
    assert not yes.said_no(ODD_PAGE)


def test_an_excel_file_that_is_no_statement(tmp_path):
    import openpyxl
    book = openpyxl.Workbook()
    for row in [("Item", "Size", "Price"), *[(f"Rod {i}", i, 100 + i) for i in range(20)]]:
        book.active.append(row)
    book.save(tmp_path / "prices.xlsx")
    claude = Claude()
    got = service.read_file(tmp_path / "prices.xlsx", layout_reader=claude)
    assert (got.status, claude.calls) == (service.NOT_STATEMENT, 0)
