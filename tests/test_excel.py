"""Excel statements (.xlsx, .xls): cells named by their headings, checked by the balances, Claude only for
headings we don't know."""
from __future__ import annotations

import io
import zipfile
from datetime import date, datetime
from decimal import Decimal as D

import msoffcrypto
import openpyxl
import pytest
from conftest import STATEMENTS
from test_billing_bot import OWNER, PayChat
from test_new_bank import FakeClaude, answer
from test_privacy import doc_for

from analyser import service
from analyser.excel import is_excel, load_excel, sheet_text
from analyser.frontends import tgbot
from analyser.layout_ai import LayoutReader, hide_private
from analyser.unlock import PasswordRequired, StatementError, WrongPassword, save_unlocked

AXIS_TOP = [["Name :- RAMESH TRADERS"], ["12 GANDHI STREET"], ["IFSC Code :- UTIB0000842"],
            ["Statement of Axis Account No - 917000000001234 for the period (From : 01-06-2026  To : 30-06-2026)"], []]
HEAD = ["SRL NO ", "Tran Date ", "CHQNO", "PARTICULARS ", "DR ", "CR ", "BAL ", "SOL "]
ROWS = [
    [1, "02-06-2026", None, "ATM-CASH/CHENNAI", "   4000.00", None, "  12345.25", "842"],
    [2, "03-06-2026", "123456", "CLG/123456/Canara Bank/SHOP", None, "  100000.00", "  112345.25", "842"],
    [3, "04-06-2026", None, "UPI/P2M/600000000001/PhonePe", "  224.10", None, "  112121.15", "842"],
    [4, "05-06-2026", None, "NEFT/SOMEONE", None, "  50.00", "  112171.15", "842"],
]
FOOT = [[5, None, None, "-"], [], ["The closing balance as shown includes the credit balance"], ["AXIS BANK LTD, TRISHUL"]]


def book(tmp_path, *sheets, name="s.xlsx"):
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for i, rows in enumerate(sheets):
        ws = wb.create_sheet(f"S{i}")
        for r, row in enumerate(rows, 1):
            for c, v in enumerate(row, 1):
                if v is not None:
                    ws.cell(r, c, v)
    path = tmp_path / name
    wb.save(path)
    return path


def figures(st):
    return [(t.debit, t.credit, t.balance) for t in st.transactions]


def swapped(rows):
    return [[*r[:4], r[5], r[4], *r[6:]] for r in rows]


def test_a_known_banks_excel_file_reads(tmp_path):
    ls = load_excel(book(tmp_path, AXIS_TOP + [HEAD] + ROWS + FOOT))
    st = ls.statement
    assert ls.check.ok and st.bank == "axis" and not ls.new_layout and not st.columns_swapped
    assert (st.account_holder, st.account_no) == ("RAMESH TRADERS", "917000000001234")
    assert (st.period_from, st.period_to) == (date(2026, 6, 1), date(2026, 6, 30))
    assert st.opening_balance == D("16345.25") and len(st.transactions) == 4
    assert st.transactions[1].cheque_no == "123456" and st.transactions[1].page_no == 8  # the sheet's row
    assert st.transactions[-1].description == "NEFT/SOMEONE"  # the "-" filler rows are not part of it


def test_number_and_date_cells_are_exact(tmp_path):
    rows = [["Date", "Narration", "Chq No", "Withdrawal Amt", "Deposit Amt", "Closing Balance"],
            [datetime(2026, 6, 1), "A", 1234.0, None, 0.1, 0.1],
            [46175, "B", None, None, 0.2, 0.30000000000000004],  # a date kept as Excel's own day number
            [date(2026, 6, 3), "C", None, 0.05, None, 0.25]]
    st = load_excel(book(tmp_path, AXIS_TOP + rows)).statement
    assert figures(st) == [(D(0), D("0.10"), D("0.10")), (D(0), D("0.20"), D("0.30")), (D("0.05"), D(0), D("0.25"))]
    assert st.transactions[0].cheque_no == "1234" and st.transactions[1].date == date(2026, 6, 2)


def test_reversed_debit_and_credit_headings_are_read_by_the_balance(tmp_path):
    right = load_excel(book(tmp_path, AXIS_TOP + [HEAD] + ROWS))
    wrong = load_excel(book(tmp_path, AXIS_TOP + [HEAD] + swapped(ROWS), name="w.xlsx"))
    assert wrong.check.ok and wrong.statement.columns_swapped
    assert figures(wrong.statement) == figures(right.statement)


def test_newest_first_reads_with_and_without_reversed_headings(tmp_path):
    for k, rows in enumerate((ROWS[::-1], swapped(ROWS)[::-1])):
        ls = load_excel(book(tmp_path, AXIS_TOP + [HEAD] + rows, name=f"{k}.xlsx"))
        assert ls.check.ok and [t.date.day for t in ls.statement.transactions] == [2, 3, 4, 5]
        assert ls.statement.columns_swapped == bool(k)


def long_rows(n=30):
    out, bal = [], D(1000)
    for i in range(n):
        bal += D(100 + i)
        out.append([i + 1, f"{i % 28 + 1:02d}-06-2026", None, f"NEFT/{i}", None, str(D(100 + i)), str(bal), "1"])
    return out


def test_an_edited_figure_is_suspicious_with_its_row_never_swapped(tmp_path):
    rows = long_rows()
    rows[10][5] = "99999.00"
    out = service.read_file(book(tmp_path, AXIS_TOP + [HEAD] + rows))
    assert out.status == service.SUSPICIOUS and not out.loaded.statement.columns_swapped
    assert "Rows to check by hand: 17" in out.message and "page" not in out.message.lower()


def test_an_unreadable_amount_is_our_gap_not_suspicious(tmp_path):
    rows = long_rows()
    rows[10][5] = "1 1O.00"
    out = service.read_file(book(tmp_path, AXIS_TOP + [HEAD] + rows))
    assert out.status == service.CHECK and "row" in out.message


def test_repeated_headings_wrapped_text_and_an_undated_opening_row(tmp_path):
    rows = [HEAD, [None, None, None, "OPENING BALANCE", None, None, "16345.25"], *ROWS[:2],
            [None, None, None, "SECOND LINE"], [], HEAD, *ROWS[2:]]
    st = load_excel(book(tmp_path, AXIS_TOP + rows)).statement
    assert len(st.transactions) == 4 and st.opening_balance == D("16345.25")
    assert st.transactions[1].description == "CLG/123456/Canara Bank/SHOP SECOND LINE"


def test_one_amount_column_with_dr_cr_marks(tmp_path):
    rows = [["Date", "Description", "Amount", "Dr / Cr", "Balance", "Dr / Cr"],
            ["01-06-2026", "A", "500.00", "CR", "300.00", "CR"], ["02-06-2026", "B", "400.00", "DR", "100.00", "DR"],
            ["03-06-2026", "C", "50.00", "DR", "150.00", "DR"], ["04-06-2026", "D", "250.00", "CR", "100.00", "CR"]]
    ls = load_excel(book(tmp_path, AXIS_TOP + rows))
    assert ls.check.ok and [t.balance for t in ls.statement.transactions] == [300, -100, -150, 100]


def test_a_statement_carried_over_two_sheets(tmp_path):
    ls = load_excel(book(tmp_path, AXIS_TOP + [HEAD] + ROWS[:2], [HEAD] + ROWS[2:]))
    assert ls.check.ok and len(ls.statement.transactions) == 4


def test_two_accounts_in_one_file_are_not_called_suspicious(tmp_path):
    other = [[*r[:6], str(D(r[6].strip()) + 5000), r[7]] for r in long_rows()]
    out = service.read_file(book(tmp_path, AXIS_TOP + [HEAD] + long_rows(), [HEAD] + other))
    assert out.status == service.UNREADABLE and "sheet" in out.message


# ---------------------------------------------------------------- opening files

def lock(path, password="Pw1"):
    out = path.with_name("locked.xlsx")
    with path.open("rb") as src, out.open("wb") as dst:
        msoffcrypto.OfficeFile(src).encrypt(password, dst)
    return out


def test_a_locked_file_needs_its_password_and_can_be_saved_unlocked(tmp_path):
    locked = lock(book(tmp_path, AXIS_TOP + [HEAD] + ROWS))
    assert is_excel(locked)
    with pytest.raises(PasswordRequired):
        load_excel(locked)
    with pytest.raises(WrongPassword):
        load_excel(locked, "nope")
    assert load_excel(locked, "Pw1").check.ok
    assert service.read_file(locked).status == service.NEEDS_PASSWORD
    save_unlocked(locked, "Pw1", tmp_path / "open.xlsx")
    assert load_excel(tmp_path / "open.xlsx").check.ok


def test_files_that_are_not_excel_are_refused_politely(tmp_path):
    web = tmp_path / "web.xls"
    web.write_bytes(b"\x00\x01\x02 not a sheet")
    assert not is_excel(web)
    out = service.read_file(web)
    assert out.status == service.UNREADABLE and "save it as .xlsx" in out.message
    z = tmp_path / "z.xlsx"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("hello.txt", "hi")
    with pytest.raises(StatementError):
        load_excel(z)


def test_a_cell_at_the_far_end_of_the_sheet_does_not_eat_the_memory(tmp_path):
    path = book(tmp_path, AXIS_TOP + [HEAD] + ROWS)
    wb = openpyxl.load_workbook(path)
    wb.active["XFD1048576"] = "x"
    wb.save(path)
    with pytest.raises(StatementError, match="too large"):
        load_excel(path)


# ---------------------------------------------------------------- banks we don't know, and Claude

NEW_TOP = [["Customer Name", "SIVAKUMAR ARUMUGAM"], ["14 KAMARAJ NAGAR", "SALEM"], ["Odd Bank", "PRIVATEPERSON"],
           ["Account Number", "112233445566"], []]
ODD_HEAD = ["Txn Date", "Remarks", "Value Out", "Value In", "Running Total"]
ODD_COLUMNS = [{"heading": h, "field": f} for h, f in zip(
    ODD_HEAD, ("date", "description", "debit", "credit", "balance"))]


def odd_rows(rows=ROWS):
    return [[r[1], r[3], r[4], r[5], r[6]] for r in rows]


def test_an_unknown_bank_with_usual_headings_needs_no_claude(tmp_path):
    top = [["Customer Name", "RAMESH TRADERS"], ["IFSC", "KARB0000123"], []]
    claude = FakeClaude(answer())
    out = service.read_file(book(tmp_path, top + [HEAD] + ROWS), layout_reader=LayoutReader(claude))
    assert out.status == service.OK and not claude.requests
    assert out.loaded.new_layout.startswith("pool") and out.loaded.statement.bank == "Karnataka Bank"
    assert out.loaded.statement.account_holder == "RAMESH TRADERS" and out.loaded.suggested_profile["name"]


def test_claude_names_headings_we_do_not_know(tmp_path):
    path = book(tmp_path, NEW_TOP + [ODD_HEAD] + odd_rows())
    assert service.read_file(path).status == service.REJECTED
    claude = FakeClaude(answer(columns=ODD_COLUMNS))
    out = service.read_file(path, layout_reader=LayoutReader(claude))
    assert out.status == service.OK and out.loaded.new_layout == "claude" and len(claude.requests) == 1
    assert figures(out.loaded.statement)[0] == (D("4000.00"), D(0), D("12345.25"))
    assert out.loaded.suggested_profile["reader"]["columns"]


def test_claudes_wrong_columns_are_never_used(tmp_path):
    bad = [dict(c) for c in ODD_COLUMNS]
    bad[1]["field"], bad[4]["field"] = "balance", "description"
    out = service.read_file(book(tmp_path, NEW_TOP + [ODD_HEAD] + odd_rows()),
                            layout_reader=LayoutReader(FakeClaude(answer(columns=bad))))
    assert out.status == service.REJECTED


def test_claude_is_not_asked_about_a_statement_that_is_only_suspicious(tmp_path):
    rows = long_rows()
    rows[10][5] = "99999.00"
    claude = FakeClaude(answer())
    assert service.read_file(book(tmp_path, AXIS_TOP + [HEAD] + rows),
                             layout_reader=LayoutReader(claude)).status == service.SUSPICIOUS
    assert not claude.requests


def test_no_name_address_or_number_reaches_claude(tmp_path):
    claude = FakeClaude(answer(columns=ODD_COLUMNS))
    rows = odd_rows()
    rows[0][2], rows[0][4] = 4000, 12345.25  # number cells
    service.read_file(book(tmp_path, NEW_TOP + [ODD_HEAD] + rows), layout_reader=LayoutReader(claude))
    sent = claude.requests[0]["messages"][0]["content"]
    for secret in ("SIVAKUMAR", "ARUMUGAM", "KAMARAJ", "SALEM", "PRIVATEPERSON", "112233445566", "4000", "12345",
                   "SOMEONE", "CHENNAI", "PhonePe", "600000000001"):
        assert secret.lower() not in sent.lower(), secret
    assert "Txn Date" in sent and "Running" in sent and "02-06-2026" in sent


def test_the_name_claude_points_at_is_read_from_our_copy(tmp_path):
    path = book(tmp_path, [["Odd Bank"], ["SIVAKUMAR ARUMUGAM"], []] + [ODD_HEAD] + odd_rows())
    text = sheet_text(path)
    line = next(i for i, ln in enumerate(text.splitlines(), 1) if "SIVAKUMAR" in ln)
    assert "SIVAKUMAR" not in hide_private(text)
    claude = FakeClaude(answer(columns=ODD_COLUMNS, holder_line=line, holder_cells=[0]))
    out = service.read_file(path, layout_reader=LayoutReader(claude))
    assert out.loaded.statement.account_holder == "SIVAKUMAR ARUMUGAM"


# ---------------------------------------------------------------- report and bot

def html_of(*paths):
    from analyser.analysis import analyse
    from analyser.report.render import render_html
    return render_html(analyse([service.read_file(p).loaded for p in paths]))


def test_the_report_says_an_excel_file_can_be_edited(tmp_path):
    html = html_of(book(tmp_path, AXIS_TOP + [HEAD] + ROWS))
    assert "Excel file, which can be edited" in html and "reversed" not in html
    html = html_of(book(tmp_path, AXIS_TOP + [HEAD] + swapped(ROWS), name="w.xlsx"))
    assert "debit and credit headings reversed" in html


def test_the_report_points_at_rows(tmp_path):
    rows = long_rows()
    rows[10][5] = "99999.00"
    html = html_of(book(tmp_path, AXIS_TOP + [HEAD] + rows))
    assert "Rows to check by hand: 17" in html and "first at row 17" in html and "First entry on page" not in html


def test_the_bot_takes_excel_and_explains_csv(tmp_path):
    c = PayChat(tmp_path, user_id=OWNER)
    doc = doc_for(book(tmp_path, AXIS_TOP + [HEAD] + ROWS).read_bytes(), "april.xlsx")
    doc.mime_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    c.run(tgbot.on_document, document=doc)
    assert c.said[-1].startswith("✓ april.xlsx") and "can be edited" in c.said[-1]
    doc = doc_for(b"a,b", "x.csv")
    doc.mime_type = "text/csv"
    c.run(tgbot.on_document, document=doc)
    assert "CSV" in c.said[-1] and len(c.user_data["session"].files) == 1
    tgbot.end_session(c.context)


def test_an_unsupported_locked_excel_goes_to_the_developer_unlocked(tmp_path):
    from unittest.mock import AsyncMock

    from test_billing_bot import ME
    c = PayChat(tmp_path)
    c.accounts.extend(ME, 30, tgbot.now())
    c.app.bot_data["admin"] = OWNER
    sent = []

    async def send_document(chat_id, document, filename=None, caption=None, **k):
        sent.append((document.read(), filename, caption))
    c.app.bot.send_document = AsyncMock(side_effect=send_document)
    locked = lock(book(tmp_path, NEW_TOP + [ODD_HEAD] + odd_rows()))
    c.run(tgbot.on_document, document=doc_for(locked.read_bytes(), "odd.xlsx"))
    assert "locked" in c.said[-1]
    c.run(tgbot.on_text, text="Pw1")
    content, filename, caption = sent[0]
    assert filename == "odd.xlsx" and "Pw1" not in caption
    assert not msoffcrypto.OfficeFile(io.BytesIO(content)).is_encrypted()
    assert not any(c.user_data["session"].folder.iterdir())
    tgbot.end_session(c.context)


# ---------------------------------------------------------------- the real one (private)

def test_the_real_axis_xls():
    found = list(STATEMENTS.rglob("AcctStatement_XXX9629_23122026.xls")) if STATEMENTS.is_dir() else []
    if not found:
        pytest.skip("private statement not present")
    out = service.read_file(found[0])
    st = out.loaded.statement
    assert out.status == service.OK and st.bank == "axis" and len(st.transactions) == 489
    assert not st.columns_swapped and st.account_no.endswith("9629") and st.account_holder


# ---------------------------------------------------------------- other names, zeros, details elsewhere

@pytest.mark.parametrize(("dr", "cr"), [
    ("WITHDRAW", "CREDIT"), ("Withdrawal Amt.", "Deposit Amt."), ("Withdrawn", "Deposited"), ("WDL", "DEP"),
    ("Money Out", "Money In"), ("Payments", "Receipts"), ("Outflow (INR)", "Inflow (INR)"), ("Sent", "Received"),
    ("Debit(₹)", "Credit(₹)"), ("Amount Debited", "Amount Credited"), ("Paid Out", "Paid In")])
def test_other_names_for_debit_and_credit(tmp_path, dr, cr):
    head = [*HEAD[:4], dr, cr, *HEAD[6:]]
    ls = load_excel(book(tmp_path, AXIS_TOP + [head] + ROWS))
    assert ls.check.ok and not ls.statement.columns_swapped
    assert figures(ls.statement)[:2] == [(D(4000), D(0), D("12345.25")), (D(0), D(100000), D("112345.25"))]


@pytest.mark.parametrize("empty", [
    0, 0.0, "0", "0.00", "0.00 Cr", "₹0.00", "Rs. 0", "-", "--", "---", ".", "*", "NIL", "Nill", "N/A", "na", "Zero",
    "blank", "not applicable", "x"])
def test_the_side_without_money_may_hold_a_zero_or_a_word(tmp_path, empty):
    rows = [[*r[:4], r[4] or empty, r[5] or empty, *r[6:]] for r in ROWS]
    ls = load_excel(book(tmp_path, AXIS_TOP + [HEAD] + rows))
    assert ls.check.ok and len(ls.statement.transactions) == 4 and not ls.statement.warnings


def test_a_nil_balance_is_zero(tmp_path):
    rows = [[1, "01-06-2026", None, "A", None, "500.00", "500.00", "1"], [2, "02-06-2026", None, "B", "500.00", "NIL", "NIL", "1"],
            [3, "03-06-2026", None, "C", "NIL", "70.00", "70.00", "1"]]
    ls = load_excel(book(tmp_path, AXIS_TOP + [HEAD] + rows))
    assert ls.check.ok and [t.balance for t in ls.statement.transactions] == [500, 0, 70]


def test_words_on_both_sides_are_reported_not_guessed(tmp_path):
    rows = long_rows()
    rows[10][4:6] = ["see note", "see note"]
    assert service.read_file(book(tmp_path, AXIS_TOP + [HEAD] + rows)).status == service.CHECK


@pytest.mark.parametrize("where", ["middle", "bottom"])
def test_details_below_or_between_the_entries_are_found(tmp_path, where):
    notes = [["This is a computer generated statement"], [None, None, None, "Name : WRONG PERSON"]]
    rows = ([HEAD] + ROWS[:2] + [[]] + notes + AXIS_TOP + ROWS[2:] if where == "middle"
            else [HEAD] + ROWS + [[]] + notes + AXIS_TOP + FOOT[1:])
    ls = load_excel(book(tmp_path, rows))
    st = ls.statement
    assert ls.check.ok and len(st.transactions) == 4 and st.bank == "axis" and not ls.new_layout
    assert (st.account_holder, st.account_no) == ("RAMESH TRADERS", "917000000001234")
    assert st.period_to == date(2026, 6, 30)


def test_footer_notes_never_replace_the_details_on_top(tmp_path):
    foot = [[], ["Name : SOMEONE ELSE"], ["Account No : 999988887777"], ["IFSC Code : HDFC0001234"]]
    st = load_excel(book(tmp_path, AXIS_TOP + [HEAD] + ROWS + foot)).statement
    assert (st.bank, st.account_holder, st.account_no) == ("axis", "RAMESH TRADERS", "917000000001234")


# ---------------------------------------------------------------- every bank's file: records first

ICICI_TOP = [["DETAILED STATEMENT"], ["Account Number", None, "155001000999 ( INR ) - KAVITHA R"],
             ["Transaction Date from", None, "23/09/2026", "to", "23/12/2026"],
             ["Transactions List - KAVITHA R - 155001000999"]]
ICICI_HEAD = ["S No.", "Value Date", "Transaction Date", "Cheque Number", "Transaction Remarks",
              "Withdrawal Amount(INR)", "Deposit Amount(INR)", "Balance(INR)"]


def test_icicis_download_finds_the_name_bank_and_joins_cut_words(tmp_path):
    rows = [["1", "25/09/2026", "25/09/2026", None, "CLG/A/TMB", "0.00", "700.00", "900.00"],
            ["2", "25/09/2026", "25/09/2026", None, "UPI/SHOP/Axis Bank Coim", "200.00", "0.00", "700.00"],
            [None, None, None, None, "bra/UTIB0000842"],
            ["3", "26/09/2026", "26/09/2026", None, "CASH", "100.00", "0.00", "600.00"]]
    legend = [["Legends Used in Account Statement"], ["1. INFT - Internal Fund Transfer (Within ICICI Bank)"]]
    out = service.read_file(book(tmp_path, [*ICICI_TOP, ICICI_HEAD, *rows, *legend]))
    st = out.loaded.statement
    assert out.status == service.OK and st.bank == "icici" and not out.loaded.new_layout
    assert (st.account_holder, st.account_no) == ("KAVITHA R", "155001000999")
    assert st.period_from == date(2026, 9, 23) and st.transactions[1].description == "UPI/SHOP/Axis Bank Coimbra/UTIB0000842"


def test_two_banks_named_in_the_notes_are_not_guessed_between(tmp_path):
    foot = [["Transfers within ICICI Bank"], ["Cheques drawn on Axis Bank"]]
    top = [["Account Name", "RAMESH TRADERS"], ["Account No", "11223344556677"]]
    out = service.read_file(book(tmp_path, top + [HEAD] + ROWS + foot))
    assert out.status == service.OK and out.loaded.statement.bank == "New bank"


@pytest.mark.parametrize("line", [
    ["Account Name", "RAMESH TRADERS"], ["Name of Account Holder : RAMESH TRADERS"], ["Account Holder", ":", "RAMESH TRADERS"],
    ["Customer Name :", "RAMESH TRADERS", "Branch :", "SALEM"], ["Account Title : M/S RAMESH TRADERS"],
    ["Account Number", "112233445566 (INR) - RAMESH TRADERS"], ["Mr. RAMESH TRADERS"]])
def test_names_as_banks_label_them(tmp_path, line):
    st = load_excel(book(tmp_path, [["ACCOUNT STATEMENT"], line, ["IFSC", "KARB0000123"], HEAD, *ROWS])).statement
    assert st.account_holder == "RAMESH TRADERS" and st.bank == "Karnataka Bank"


def test_a_title_line_is_never_the_name(tmp_path):
    top = [["AXIS BANK LTD"], ["IFSC Code : UTIB0000842"], ["A/C Number", "XXXXXXXX1234"]]
    st = load_excel(book(tmp_path, top + [HEAD] + ROWS)).statement
    assert st.bank == "axis" and st.account_holder == "" and st.account_no.endswith("1234")


def as_text(rows, sep="\t"):
    return "\n".join(sep.join("" if c is None else str(c) for c in r) for r in rows)


def as_html(rows):
    return "<html><body><table>" + "".join(
        "<tr>" + "".join(f"<td>{'&nbsp;' if c is None else c}</td>" for c in r) + "</tr>" for r in rows) + "</table></body></html>"


def as_xml(rows):  # Excel 2003's XML: empty cells are left out, the next one says its column
    out = []
    for r in rows:
        out.append("<Row>" + "".join(f'<Cell ss:Index="{i}"><Data ss:Type="String">{c}</Data></Cell>'
                                     for i, c in enumerate(r, 1) if c is not None) + "</Row>")
    return '<?xml version="1.0"?><Workbook><Worksheet><Table>' + "".join(out) + "</Table></Worksheet></Workbook>"


@pytest.mark.parametrize("make", [as_text, as_html, as_xml])
@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
def test_an_xls_that_is_really_text_or_a_web_page(tmp_path, make, encoding):
    path = tmp_path / "s.xls"
    path.write_bytes(make(AXIS_TOP + [HEAD] + ROWS + FOOT).encode(encoding))
    out = service.read_file(path)
    st = out.loaded.statement
    assert out.status == service.OK and st.bank == "axis" and st.account_holder == "RAMESH TRADERS"
    assert figures(st) == figures(load_excel(book(tmp_path, AXIS_TOP + [HEAD] + ROWS)).statement)


def test_a_heading_over_two_rows(tmp_path):
    heads = [["Sl", "Tran", "Chq", None, "Withdrawal", "Deposit", "Closing", None],
             ["No", "Date", "No", "Particulars", "Amount", "Amount", "Balance", "SOL"]]
    ls = load_excel(book(tmp_path, AXIS_TOP + heads + ROWS))
    assert ls.check.ok and len(ls.statement.transactions) == 4 and ls.statement.transactions[0].debit == D(4000)


def test_blank_balances_are_filled_only_when_the_next_one_proves_them(tmp_path):
    rows = long_rows()
    rows[5][6] = rows[6][6] = None
    ls = load_excel(book(tmp_path, AXIS_TOP + [HEAD] + rows))
    assert ls.check.ok and ls.statement.transactions[5].balance == D(long_rows()[5][6])
    rows[7][6] = "1.00"
    assert not load_excel(book(tmp_path, AXIS_TOP + [HEAD] + rows)).check.ok


def test_a_date_printed_once_for_the_day(tmp_path):
    rows = long_rows()
    rows[5][1] = rows[6][1] = None
    ls = load_excel(book(tmp_path, AXIS_TOP + [HEAD] + rows))
    st = ls.statement
    assert ls.check.ok and len(st.transactions) == 30 and st.transactions[6].date == st.transactions[4].date
    assert not st.warnings


def test_a_sum_row_without_the_word_total_is_not_an_entry(tmp_path):
    ls = load_excel(book(tmp_path, AXIS_TOP + [HEAD] + long_rows() + [[None, None, None, None, "0.00", "3435.00", None]]))
    assert len(ls.statement.transactions) == 30


def test_an_unknown_bank_with_a_few_rows_off_still_gets_a_report(tmp_path):
    rows = long_rows()
    rows[10][5] = "99999.00"
    claude = FakeClaude(answer())
    top = [["Account Name", "RAMESH TRADERS"], ["IFSC", "KARB0000123"]]
    out = service.read_file(book(tmp_path, top + [HEAD] + rows), layout_reader=LayoutReader(claude))
    assert out.status == service.CHECK and "row" in out.message and not claude.requests
    assert out.loaded.statement.bank == "Karnataka Bank" and not out.loaded.suspicious


def test_a_broken_up_heading_above_the_real_one(tmp_path):
    above = [["Transaction", "Withdrawal", "Deposit", "Balance"], ["S No.", "Cheque Number", "Transaction Remarks"],
             ["Date", "Amount (INR)", "Amount (INR)", "(INR)"]]
    ls = load_excel(book(tmp_path, AXIS_TOP + above + [HEAD] + ROWS))
    assert ls.check.ok and len(ls.statement.transactions) == 4


def test_a_summary_with_its_labels_above_its_amounts(tmp_path):
    summary = [["Opening Balance", "Total Debit", "Total Credit", "Closing Balance"],
               ["16,345.25", "4,224.10", "1,00,050.00", "1,12,171.15"]]
    out = service.read_file(book(tmp_path, AXIS_TOP + summary + [HEAD] + ROWS))
    assert out.status == service.OK


def test_a_name_under_its_label(tmp_path):
    top = [["Account Details"], ["Account Name", None, "Branch Name"], ["RAMESH TRADERS", None, "BIG STREET SALEM"],
           ["Account Number", None, "IFSC Code"], ["74990000001234", None, "BARB0ABCDEF"], ["Customer", "Details"]]
    st = load_excel(book(tmp_path, top + [HEAD] + ROWS)).statement
    assert (st.bank, st.account_holder, st.account_no) == ("bob", "RAMESH TRADERS", "74990000001234")


def test_a_label_under_a_label_is_never_the_name(tmp_path):
    top = [["Customer Name"], ["Mobile"], ["IFSC", "KARB0000123"]]
    assert load_excel(book(tmp_path, top + [HEAD] + ROWS)).statement.account_holder == ""


def test_a_banks_own_name_rule_works_across_cells(tmp_path):
    top = [["MURUGAN K", "Your Base Branch: ICICI BANK LIMITED,"], ["GANDHI NAGAR SALEM"]]
    st = load_excel(book(tmp_path, top + [HEAD] + ROWS)).statement
    assert (st.bank, st.account_holder) == ("icici", "MURUGAN K")


def test_a_name_we_found_beats_the_cell_claude_points_at(tmp_path):
    """Live, 23 Dec 2026: Claude pointed at ICICI's "Search" line (it only sees x's there)."""
    path = book(tmp_path, [["Search"], *ICICI_TOP, ODD_HEAD, *odd_rows()])
    claude = FakeClaude(answer(columns=ODD_COLUMNS, holder_line=1, holder_cells=[0]))
    out = service.read_file(path, layout_reader=LayoutReader(claude))
    assert out.loaded.new_layout == "claude" and out.loaded.statement.account_holder == "KAVITHA R"


def test_columns_with_any_names_reach_claude(tmp_path):
    head = ["Day", "Story", "Taken", "Given", "Left"]
    columns = [{"heading": h, "field": c["field"]} for h, c in zip(head, ODD_COLUMNS)]
    claude = FakeClaude(answer(columns=columns))
    out = service.read_file(book(tmp_path, NEW_TOP + [head] + odd_rows()), layout_reader=LayoutReader(claude))
    sent = claude.requests[0]["messages"][0]["content"]
    assert all(h in sent for h in head) and "SIVAKUMAR" not in sent and "SOMEONE" not in sent
    assert out.status == service.OK and figures(out.loaded.statement)[0][0] == D(4000)


def test_the_real_icici_xls():
    path = STATEMENTS / "icici" / "icici_0621_2026-09-23_2026-12-23.xls"
    if not path.is_file():
        pytest.skip("private statement not present")
    out = service.read_file(path)
    st = out.loaded.statement
    assert out.status == service.OK and st.bank == "icici" and len(st.transactions) == 140 and st.account_holder
