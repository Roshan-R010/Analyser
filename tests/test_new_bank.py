"""Reading a bank we have no profile for: the free pool of our banks' settings first (step 2a), then
Claude naming the columns from page 1 (step 2b). Every figure still comes from the PDF, and the
balance check decides."""
from __future__ import annotations

from decimal import Decimal as D
from types import SimpleNamespace

from analyser.readers.generic import ReaderOptions, read_statement
from analyser.readers.layout import (
    PageGeometry,
    Word,
    find_table,
    group_lines,
    heading_rules,
)

# A made-up bank whose headings our generic list doesn't know
ODD_HEADINGS = [(40, "Tran"), (62, "Dt"), (120, "Narrative"), (300, "Paid"), (322, "Out"),
                (380, "Paid"), (402, "In"), (460, "Running"), (500, "Total")]


def page(lines: list[list[tuple[float, str]]], top: float = 100.0) -> PageGeometry:
    """A page from lines of (x, word); each word 6 points wide a letter, lines 14 points apart."""
    words = [Word(text, x, x + 6 * len(text), top + 14 * i, top + 14 * i + 8)
             for i, line in enumerate(lines) for x, text in line]
    return PageGeometry(words=words, lines=group_lines(words), h_rules=[], v_rules=[], width=600, height=800)


def fake_pdf(geos: list[PageGeometry]):
    """Enough of a pdfplumber PDF for read_statement when the page layouts are given."""
    pages = [SimpleNamespace(extract_text=lambda g=g: "\n".join(ln.text for ln in g.lines)) for g in geos]
    return SimpleNamespace(pages=pages)


def odd_statement() -> list[PageGeometry]:
    return [page([
        ODD_HEADINGS,
        [(40, "01/02/2026"), (120, "OPENING"), (170, "BALANCE"), (460, "1,000.00")],
        [(40, "02/02/2026"), (120, "CASH"), (380, "500.00"), (460, "1,500.00")],
        [(40, "03/02/2026"), (120, "RENT"), (300, "200.00"), (460, "1,300.00")],
    ])]


ODD_NAMES = {"Tran Dt": "date", "Narrative": "description", "Paid Out": "debit", "Paid In": "credit",
             "Running Total": "balance"}


def test_unknown_headings_are_not_a_table_without_help():
    assert find_table(odd_statement()[0]) is None


def test_heading_names_given_for_a_new_bank_find_its_table():
    names, rules = heading_rules(ODD_NAMES)
    table = find_table(odd_statement()[0], rules, names)
    assert table is not None
    assert {c.field for c in table.columns} >= {"date", "description", "debit", "credit", "balance"}


def test_a_statement_with_new_headings_reads_and_adds_up():
    names, rules = heading_rules(ODD_NAMES)
    geos = odd_statement()
    st = read_statement(fake_pdf(geos), "new", ReaderOptions(extra_columns=rules, heading_names=names),
                        geometries=geos)
    assert [(t.debit, t.credit, t.balance) for t in st.transactions[-2:]] == [
        (D(0), D("500.00"), D("1500.00")), (D("200.00"), D(0), D("1300.00"))]


def test_a_named_heading_does_not_take_over_a_longer_one():
    # "Date" named for the date column must not turn "Value Date" into a second date column
    _, rules = heading_rules({"Date": "date", "Value Date": "value_date"})
    from analyser.readers.layout import field_for
    assert field_for("Value Date", rules) == "value_date" and field_for("Date", rules) == "date"


# ---------------------------------------------------------------- Claude names the columns (step 2b)

import json

from analyser.layout_ai import LayoutReader, page_text, to_hint

ODD_PAGE = page_text(odd_statement()[0])


def answer(**over) -> dict:
    data = {"is_bank_statement": True, "bank_name": "Odd Bank",
            "columns": [{"heading": h, "field": f} for h, f in ODD_NAMES.items()],
            "holder": "", "account_no": "", "period_from": "", "period_to": "", "description_join": "space",
            "rows_split_across_pages": False, "grouped_balance": False, "description_spills": False}
    data.update(over)
    return data


class FakeClaude:
    """Stands in for anthropic.Anthropic(): records each request, answers with `reply`."""

    def __init__(self, reply=None, stop="end_turn", error: Exception | None = None):
        self.requests, self.reply, self.stop, self.error = [], reply, stop, error
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.requests.append(kw)
        if self.error:
            raise self.error
        text = self.reply if isinstance(self.reply, str) else json.dumps(self.reply)
        return SimpleNamespace(stop_reason=self.stop, usage=SimpleNamespace(input_tokens=1200, output_tokens=300),
                               content=[SimpleNamespace(type="thinking", thinking=""),
                                        SimpleNamespace(type="text", text=text)])


def test_page_one_is_sent_as_cells_with_their_positions():
    assert ODD_PAGE.splitlines()[0].startswith("[x=40] Tran Dt  [x=120] Narrative  [x=300] Paid Out")
    assert "[x=460] 1,500.00" in ODD_PAGE


def test_claudes_column_names_read_the_new_bank():
    claude = FakeClaude(answer())
    hint = LayoutReader(claude).read(ODD_PAGE)
    geos = odd_statement()
    st = read_statement(fake_pdf(geos), "new", hint.options(), geometries=geos)
    assert len(st.transactions) == 2 and st.transactions[-1].balance == D("1300.00")
    assert "<page>" in claude.requests[0]["messages"][0]["content"]


def test_the_same_page_is_not_paid_for_twice():
    claude = FakeClaude(answer())
    reader = LayoutReader(claude)
    reader.read(ODD_PAGE)
    reader.read(ODD_PAGE)
    assert len(claude.requests) == 1 and reader.calls == 1
    assert (reader.tokens_in, reader.tokens_out) == (1200, 300)  # what it cost, for the log


def test_a_heading_that_is_not_on_the_page_is_dropped():
    made_up = answer(columns=[*answer()["columns"], {"heading": "Ghost Column", "field": "cheque_no"}])
    assert "Ghost Column" not in to_hint(made_up, ODD_PAGE).columns


def test_no_usable_table_is_no_answer():
    no_balance = answer(columns=[c for c in answer()["columns"] if c["field"] != "balance"])
    assert to_hint(no_balance, ODD_PAGE) is None
    assert to_hint(answer(is_bank_statement=False), ODD_PAGE) is None


def test_a_holder_or_account_number_not_printed_on_the_page_is_dropped():
    page = ODD_PAGE + "\n[x=40] Name: RAMESH TRADERS  [x=300] A/c No 1234 5678 9012"
    hint = to_hint(answer(holder="RAMESH TRADERS", account_no="123456789012"), page)
    assert (hint.holder, hint.account_no) == ("RAMESH TRADERS", "123456789012")
    hint = to_hint(answer(holder="SURESH KUMAR", account_no="999"), page)
    assert (hint.holder, hint.account_no) == ("", "")


def test_any_failure_means_no_answer_and_never_an_error():
    assert LayoutReader(FakeClaude(error=RuntimeError("no credit"))).read(ODD_PAGE) is None
    assert LayoutReader(FakeClaude(answer(), stop="refusal")).read(ODD_PAGE) is None
    assert LayoutReader(FakeClaude(answer(), stop="max_tokens")).read(ODD_PAGE) is None
    assert LayoutReader(FakeClaude("not json")).read(ODD_PAGE) is None


def test_the_suggested_profile_names_the_bank_and_its_columns():
    profile = to_hint(answer(description_join="none"), ODD_PAGE).profile()
    assert profile["id"] == "odd_bank" and profile["reader"]["columns"]["^paid out$"] == "debit"
    assert profile["reader"]["description_join"] == ""


# ---------------------------------------------------------------- the report says how it was read

def test_the_report_says_once_that_a_new_layout_was_read_automatically():
    from test_synthetic import D1, run
    from test_synthetic import build as build_loaded

    loaded = build_loaded([(D1, "500", "CASH DEPOSIT")])
    loaded.new_layout = "claude"
    _, html = run(loaded)
    assert html.count("New bank layout") == 1 and "check the name and a few entries" in html
    _, plain = run(build_loaded([(D1, "500", "CASH DEPOSIT")]))
    assert "New bank layout" not in plain


def test_a_heading_printed_over_two_lines_is_kept():
    # Bank of Baroda prints "Transaction" above "Date", "Cheque" above "Number"
    two_lines = "[x=99] Serial  [x=150] Transaction  [x=220] Description  [x=400] Debit  [x=450] Credit  [x=500] Balance\n" \
                "[x=99] No  [x=150] Date"
    hint = to_hint(answer(columns=[{"heading": "Transaction Date", "field": "date"},
                                   {"heading": "Description", "field": "description"},
                                   {"heading": "Debit", "field": "debit"}, {"heading": "Credit", "field": "credit"},
                                   {"heading": "Balance", "field": "balance"}]), two_lines)
    assert hint is not None and hint.columns["Transaction Date"] == "date"


# ---------------------------------------------------------------- the profile the developer gets

def test_a_profile_can_hold_a_new_banks_heading_names():
    from analyser.readers.generic import ReaderOptions
    names, rules = heading_rules(ODD_NAMES)
    opt = ReaderOptions.from_profile({"reader": {"columns": dict(rules), "headings": list(names)}})
    geos = odd_statement()
    st = read_statement(fake_pdf(geos), "odd_bank", opt, geometries=geos)
    assert len(st.transactions) == 2
