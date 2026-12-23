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
            "holder_line": 0, "holder_cells": [], "period_from": "", "period_to": "", "description_join": "space",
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
    sent = claude.requests[0]["messages"][0]["content"]
    assert "<page>" in sent and "Running Total" in sent and "1,500.00" not in sent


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


def test_claude_points_at_the_name_and_we_read_it_from_our_own_copy():
    page = "[x=40] RAMESH TRADERS  [x=348] Account No. 1234567890\n" + ODD_PAGE
    claude = FakeClaude(answer(holder_line=1, holder_cells=[40]))
    hint = LayoutReader(claude).read(page)
    assert hint.holder == "RAMESH TRADERS"
    sent = claude.requests[0]["messages"][0]["content"]
    assert "RAMESH" not in sent and "TRADERS" not in sent


def test_a_label_or_title_in_the_pointed_cell_is_not_part_of_the_name():
    page = "[x=40] Customer Name: M/S. RAMESH TRADERS\n" + ODD_PAGE
    assert LayoutReader(FakeClaude(answer(holder_line=1, holder_cells=[40]))).read(page).holder == "RAMESH TRADERS"


def test_a_pointer_to_nothing_or_to_a_number_gives_no_name():
    page = "[x=40] RAMESH TRADERS  [x=348] Account No. 1234567890\n" + ODD_PAGE
    for line, cells in [(0, []), (999, [40]), (1, [348]), (1, [77]), (-3, [40])]:
        assert LayoutReader(FakeClaude(answer(holder_line=line, holder_cells=cells))).read(page).holder == "", (line, cells)


def test_two_customers_on_one_layout_each_get_their_own_name():
    # their pages hide to the same text, so the second is answered from memory: the name must not be
    one = "[x=40] RAMESH TRADERS\n" + ODD_PAGE
    two = "[x=40] SURESH TEXTILE\n" + ODD_PAGE
    claude = FakeClaude(answer(holder_line=1, holder_cells=[40]))
    reader = LayoutReader(claude)
    assert reader.read(one).holder == "RAMESH TRADERS"
    assert reader.read(two).holder == "SURESH TEXTILE" and len(claude.requests) == 1


def test_sri_in_a_business_name_is_kept():
    page = "[x=40] SRI VELAN METALS\n" + ODD_PAGE
    assert LayoutReader(FakeClaude(answer(holder_line=1, holder_cells=[40]))).read(page).holder == "SRI VELAN METALS"


def test_lines_are_numbered_for_claude_to_point_at():
    claude = FakeClaude(answer())
    LayoutReader(claude).read(ODD_PAGE)
    sent = claude.requests[0]["messages"][0]["content"].split("\n")
    assert sent[1].startswith("1| [x=40] Tran Dt") and sent[2].startswith("2| ")


# ---------------------------------------------------------------- what Claude is sent is hidden first

from analyser.layout_ai import SCHEMA, hide_private

PRIVATE_PAGE = """[x=40] KARNATAKA BANK LTD  [x=300] IFSC: KARB0000123
[x=40] Customer Name: RAMESH KUMAR  [x=300] A/c No: 1234 5678 9012
[x=40] M/S SURESH TRADERS  [x=300] Account Number 004512300098765
[x=40] #12, 4th Cross 560001  [x=300] Ph 9845012345  [x=400] ramesh.k@gmail.com
[x=40] Statement from 01/04/2024 to 31-Mar-2025
[x=40] Txn Date  [x=100] Particulars  [x=300] Withdrawal (Dr)  [x=380] Deposit (Cr)  [x=460] Balance
[x=40] 01-04-2024  [x=100] UPI/412345678/suresh@okaxis/Rent  [x=300] 12,500.00  [x=460] 87,654.32 Cr
[x=40] 02 Apr 2024  [x=100] NEFT-ANIL KUMAR  [x=380] 5,000.00  [x=460] 92,654.32
[x=100] SALARY APR"""


def test_amounts_account_numbers_and_names_are_hidden():
    hidden = hide_private(PRIVATE_PAGE)
    for private in ("1234", "5678", "9012", "004512300098765", "0000123", "9845012345", "560001",
                    "12,500.00", "87,654.32", "5,000.00", "412345678", "RAMESH", "SURESH", "ANIL", "KUMAR",
                    "ramesh.k", "gmail", "okaxis", "SALARY", "Rent"):
        assert private not in hidden, private
    assert "9,999.99" in hidden and "99,999.99 Cr" in hidden  # still reads as amounts


def test_headings_bank_name_and_dates_stay():
    hidden = hide_private(PRIVATE_PAGE)
    for kept in ("KARNATAKA BANK", "IFSC: KARB", "Customer Name:", "01/04/2024", "31-Mar-2025",
                 "Txn Date  [x=100] Particulars  [x=300] Withdrawal (Dr)  [x=380] Deposit (Cr)  [x=460] Balance",
                 "01-04-2024", "02 Apr 2024", "[x=460]"):
        assert kept in hidden, kept


# laid out like real statements that leaked a name and an address before (made-up details)
KOTAK_LIKE = """[x=36] Account Statement
[x=36] 01 Jan 2026 - 07 Dec 2026
[x=348] Account No. 1234567890
[x=38] SRI VELAN METALS AND ALLOYS
[x=348] Account Type Current
[x=38] CRN 123456
[x=348] Branch Coimbatore - Kamaraj Road
[x=38] Sf 123 4 Vk Village Site
[x=348] Account Status Active
[x=38] 18 2nd Cross Maheswari
[x=348] Nominee Registered Yes
[x=38] Nagar Peelamedu Coimbatore
[x=38] Coimbatore - 641004  [x=348] Currency INDIAN RUPEE
[x=38] Tamilnadu - India
[x=38] MICR 641485002 IFSC Code KKBK0000123
[x=223] Current Account Transactions
[x=44] #  [x=75] Date  [x=124] Description  [x=280] Chq/Ref. No.  [x=355] Withdrawal (Dr.)  [x=429] Deposit (Cr.)  [x=498] Balance
[x=39] -  [x=70] -  [x=119] Opening Balance  [x=275] -  [x=416] -  [x=485] -  [x=520] 1,23,456.00
[x=39] 1  [x=73] 01 Jan 2026 UPI/RAMESH/okaxis  [x=401] 50.00  [x=520] 1,23,406.00"""

INDIAN_LIKE = """[x=218] ACCOUNT STATEMENT
[x=220] For period: 24 Sep 2026 - 23 Nov 2026
[x=50] ACCOUNT DETAILS  [x=347] ACCOUNT SUMMARY
[x=50] Account Holder SURE  [x=150] K.M.SELVAM AND SONS
[x=50] Account Number  [x=197] 6123456789  [x=347] Total Credits  [x=467] + INR 1,234,567.00
[x=50] Customer's Address  [x=164] 12, JEEVA NAGAR
[x=163] 1ST STREET V.O.C.
[x=209] STREET,
[x=180] JAIHINDPURAM
[x=167] MADURAI - 625011
[x=50] Branch Name  [x=190] T V S NAGAR
[x=50] IFSC  [x=194] IDIB000T123
[x=50] ACCOUNT ACTIVITY
[x=87] Date  [x=156] Transaction Details  [x=291] Debits  [x=384] Credits  [x=478] Balance
[x=72] 24 Sep 2026  [x=145] TRANSFER TO  [x=275] INR 10,000.00  [x=401] -  [x=465] INR 90,000.00"""


def test_a_name_or_address_without_a_label_is_hidden_too():
    for page, private in [
        (KOTAK_LIKE, ("SRI", "VELAN", "METALS", "ALLOYS", "Coimbatore", "Kamaraj", "Village", "Maheswari",
                      "Peelamedu", "Tamilnadu", "India")),
        (INDIAN_LIKE, ("SURE", "SELVAM", "SONS", "JEEVA", "NAGAR", "JAIHINDPURAM", "MADURAI", "T V S", "STREET")),
    ]:
        hidden = hide_private(page)
        for word in private:
            assert word not in hidden, word


def test_labels_headings_ifsc_bank_code_and_dates_stay_for_claude():
    hidden = hide_private(KOTAK_LIKE)
    for kept in ("Account Statement", "01 Jan 2026 - 07 Dec 2026", "Account No.", "Account Type Current", "Branch",
                 "IFSC Code KKBK", "Date  [x=124] Description  [x=280] Chq/Ref. No.  [x=355] Withdrawal (Dr.)  "
                 "[x=429] Deposit (Cr.)  [x=498] Balance"):
        assert kept in hidden, kept
    hidden = hide_private(INDIAN_LIKE)
    for kept in ("For period: 24 Sep 2026 - 23 Nov 2026", "Account Holder", "Customer's Address", "IFSC  [x=194] IDIB",
                 "Date  [x=156] Transaction Details  [x=291] Debits  [x=384] Credits  [x=478] Balance"):
        assert kept in hidden, kept


ENTRY = "[x=40] 02/02/2026  [x=120] SOMEONE  [x=300] 500.00  [x=460] 1,500.00"


def test_the_line_above_the_first_entry_stays_whatever_its_names():
    for between in ("", "[x=120] BROUGHT FORWARD  [x=460] 1,000.00\n"):
        page = f"[x=40] SRI VELAN\n[x=40] Day  [x=120] Story  [x=300] Taken  [x=380] Given  [x=460] Left\n{between}{ENTRY}"
        hidden = hide_private(page)
        assert "Day  [x=120] Story  [x=300] Taken  [x=380] Given  [x=460] Left" in hidden
        assert "VELAN" not in hidden and "SOMEONE" not in hidden and "FORWARD" not in hidden


def test_customer_details_right_above_the_first_entry_are_still_hidden():
    for line in ("[x=40] SIVAKUMAR ARUMUGAM", "[x=40] SIVAKUMAR  [x=300] SALEM",
                 "[x=40] Name  [x=120] SIVAKUMAR  [x=300] Branch  [x=380] SALEM  [x=460] X",
                 "[x=40] SIVAKUMAR  [x=120] 14 KAMARAJ NAGAR  [x=300] SALEM  [x=380] TN  [x=460] X",
                 "[x=40] SIVAKUMAR ARUMUGAM AND SONS TRADERS  [x=300] SALEM  [x=380] TN  [x=460] X",
                 "[x=40] SIVAKUMAR  [x=120] a@b.in  [x=300] SALEM  [x=380] TN  [x=460] X"):
        hidden = hide_private(f"{line}\n{ENTRY}")
        assert "SIVAKUMAR" not in hidden and "SALEM" not in hidden, line


def test_a_summary_with_dates_and_amounts_above_the_table_does_not_hide_the_headings():
    # laid out like a real DBS statement: its summary lines look like entries (a date and an amount)
    page = """[x=37] Account Number :  [x=151] 8811220000123456 - INR  [x=300] Account Name :  [x=404] MURUGAN TEXTILES
[x=37] Opening Balance :  [x=207] 4,512.00 01-May-2026
[x=37] Closing Balance :  [x=207] 12,345.67 31-Oct-2026
[x=37] Date  [x=116] Value Date  [x=195] Transaction Details  [x=385] Debit  [x=445] Credit  [x=495] Running Balance
[x=37] 02-May-2026  [x=116] 02-May-2026  [x=195] NEFT MURUGAN  [x=430] 10,000.00  [x=519] 14,512.00"""
    hidden = hide_private(page)
    assert ("Date  [x=116] Value Date  [x=195] Transaction Details  [x=385] Debit  [x=445] Credit  "
            "[x=495] Running Balance") in hidden
    assert "Opening Balance :  [x=207] 9,999.99 01-May-2026" in hidden
    assert "MURUGAN" not in hidden and "TEXTILES" not in hidden


def test_a_heading_row_with_words_we_have_never_seen_reaches_claude_whole():
    page = """[x=40] SURESH METALS
[x=40] Tran Dt  [x=120] Narrative  [x=300] Paid Out  [x=380] Paid In  [x=460] Running Total
[x=40] 01/02/2026  [x=120] NEFT SURESH  [x=300] 1,000.00  [x=460] 9,000.00"""
    hidden = hide_private(page)
    assert "Tran Dt  [x=120] Narrative  [x=300] Paid Out  [x=380] Paid In  [x=460] Running Total" in hidden
    assert "SURESH" not in hidden


def test_claude_is_sent_only_the_hidden_page_and_never_asked_for_the_account_number():
    claude = FakeClaude(answer())
    LayoutReader(claude).read(PRIVATE_PAGE)
    sent = claude.requests[0]["messages"][0]["content"]
    assert "9012" not in sent and "87,654.32" not in sent and "RAMESH" not in sent
    assert "account_no" not in SCHEMA["properties"]


def test_a_page_that_cannot_be_hidden_is_not_sent(monkeypatch):
    import analyser.layout_ai as layout_ai
    monkeypatch.setattr(layout_ai, "_scrub", lambda text, words: text)  # hiding broken
    claude = FakeClaude(answer())
    assert LayoutReader(claude).read(PRIVATE_PAGE) is None and claude.requests == []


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
