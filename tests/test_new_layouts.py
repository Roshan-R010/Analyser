"""The layouts and quirks found in the second batch of real statements, checked without private files."""
from datetime import date
from decimal import Decimal as D

from analyser.details import read_details
from analyser.detect import detect_bank_from_text
from analyser.model import Statement, Transaction
from analyser.profiles import load_profiles
from analyser.readers.generic import _is_newest_first
from analyser.readers.parse import find_dates
from analyser.unlock import read_password_file
from analyser.verify import verify


def _tx(debit="0", credit="0", balance=None):
    return Transaction(date=date(2026, 1, 1), description="x", debit=D(debit), credit=D(credit),
                       balance=D(balance) if balance is not None else None)


def _raw(bank):
    return next(p.raw for p in load_profiles() if p.id == bank)


def test_a_list_running_newest_first_is_recognised_from_its_balances():
    oldest_first = [_tx(credit="100", balance="150"), _tx(debit="30", balance="120"), _tx(debit="20", balance="100")]
    assert not _is_newest_first(oldest_first)
    assert _is_newest_first(oldest_first[::-1])


def test_an_overdrawn_balance_printed_without_its_minus_sign_still_adds_up():
    st = Statement(bank="indian_bank", opening_balance=D("205.46"),
                   transactions=[_tx(debit="1000", balance="794.54"),    # really -794.54
                                 _tx(credit="5000", balance="4205.46")])
    assert verify(st).ok
    assert st.transactions[0].balance == D("-794.54")


def test_a_wrong_balance_is_still_a_break():
    st = Statement(bank="x", opening_balance=D("100"), transactions=[_tx(debit="30", balance="50")])
    assert not verify(st).ok


def test_month_first_dates():
    assert find_dates("for the period May 1, 2026 - October 29, 2026") == [date(2026, 5, 1), date(2026, 10, 29)]


def test_dbs_is_recognised_by_its_account_summary():
    page = ("Account Details\nAccount Number : 0104360000001560 - INR Account Name : X -\n"
            "Product Type : CALSA CA Supreme\nOpening Balance : 1.00 01-May-2026 Earmark Amount : 0.00\n"
            "Ledger Balance : 2.00 31-Oct-2026 Overdraft Limit : 0.00\n"
            "Date Value Date Transaction Details Debit Credit Running Balance\n")
    assert detect_bank_from_text(page, "").bank == "dbs"


def test_icici_savings_download_is_recognised_and_its_holder_read():
    page = ("1\nStatement of Transactions in Saving Account no. 190901500546 in INR for the period May 1, 2026\n"
            "KUMARAVEL P Your Base Branch: ICICI BANK LIMITED,\n77,1ST MAIN ROAD\n"
            "Transaction Withdrawal Deposit Balance\n")
    assert detect_bank_from_text(page, "").bank == "icici"
    assert read_details(page, _raw("icici")).holder == "KUMARAVEL P"


def test_iob_newer_layout_holder_and_account_number():
    header = ("Customer ID : 1\n: 275001000009807\nAccount No : THIRUMALAIKUMAR T , SURVEY AREA NO.34/1\n"
              "IFS Code : IOBA0002750\n")
    d = read_details(header, _raw("iob"))
    assert (d.holder, d.account_no) == ("THIRUMALAIKUMAR T", "275001000009807")


def test_federal_holder_when_the_branch_name_follows_it():
    header = "Branch Name\nName : DHEERAN TRADERS : Mammudi ( Thalaivasal)\nIFSC : FDRL0002601\n"
    assert read_details(header, _raw("federal")).holder == "DHEERAN TRADERS"


def test_saved_password_matches_a_browser_style_file_name(tmp_path):
    f = tmp_path / "passwords.txt"
    f.write_text("# note\nAcct%20Statement_2042.pdf = secret\n", encoding="utf-8")
    book = read_password_file(f)
    assert book.get("Acct Statement_2042.pdf") == "secret"
    assert book.get("acct statement_2042.PDF") == "secret"
    assert book.get("other.pdf") is None


# ---------------------------------------------------------------- suspicious statements

def _loaded(bank, rows, opening="1000", pages=None):
    """A LoadedStatement from (debit, credit, balance) rows."""
    from analyser.engine import LoadedStatement
    st = Statement(bank=bank, opening_balance=D(opening), statement_no=1)
    for i, (d, c, b) in enumerate(rows):
        t = _tx(d, c, b)
        t.page_no = (pages or [1] * len(rows))[i]
        st.transactions.append(t)
    return LoadedStatement(statement=st, check=verify(st), file_name="x.pdf")


def test_a_known_bank_that_does_not_add_up_is_reportable_but_suspicious():
    ls = _loaded("hdfc", [("0", "500", "1500"), ("200", "0", "1400"), ("100", "0", "1200")])  # row 2 is off by 100
    assert not ls.supported and ls.reportable and ls.suspicious


def test_an_unknown_bank_or_a_mostly_broken_read_is_refused_not_suspicious():
    unknown = _loaded("unknown", [("0", "500", "1")])
    assert not unknown.reportable
    broken = _loaded("hdfc", [("0", "10", str(i * 7)) for i in range(40)])  # nearly every row breaks: a misread
    assert not broken.reportable


def test_suspicion_names_the_page_and_the_entry_and_the_gap():
    from analyser.sections.suspicion import build_suspicion, suspicion_flag
    ls = _loaded("hdfc", [("0", "500", "1500"), ("200", "0", "1400"), ("100", "0", "1300")], pages=[1, 3, 3])
    [s] = build_suspicion([ls])
    [f] = s.findings
    assert (f.page_no, f.previous, f.expected, f.printed, f.difference) == (3, D("1500"), D("1300"), D("1400"), D("100"))
    assert "page 3" in suspicion_flag(s) and "First entry on page 3" in f.hint
    assert s.level == "watch" and s.what_might_be_wrong


def test_a_suspicious_statement_gets_a_report_with_the_notice_on_the_first_page():
    from analyser.analysis import analyse
    from analyser.report.render import render_html
    ls = _loaded("hdfc", [("0", "500", "1500"), ("200", "0", "1400"), ("100", "0", "1300")])
    ls.statement.account_holder = "T"
    html = render_html(analyse([ls]))
    assert "Suspicious statement" in html and "Where it does not add up" in html and "SUSPICIOUS: statement 1" in html
    box = html.split('<div class="verdict bad">')[1].split("</div>\n</div>")[0]
    assert "They had ₹1,500 and paid ₹200." in box and "₹100 is extra." in box, "the box itself says what and how much"


def test_every_page_to_check_by_hand_is_listed_including_skipped_rows():
    from analyser.analysis import analyse
    from analyser.report.render import render_html
    from analyser.sections.suspicion import check_pages, page_list
    # 12 broken rows on pages 1-12 (more than the report's table lists), and a row skipped on page 20
    rows = [("0", "10", str(1000 + 25 * (i + 1))) for i in range(12)]  # each is 15 out
    rows += [("0", "10", str(1300 + 10 * i)) for i in range(1, 60)]  # these add up
    ls = _loaded("hdfc", rows, pages=list(range(1, 13)) + [13] * 59)
    ls.statement.warnings.append("page 20: unreadable amount on 2026-01-01: debit 'IA' credit '1.00'")
    assert ls.suspicious
    assert check_pages(ls) == [*range(1, 13), 20]
    assert page_list(check_pages(ls)) == "1-12, 20"
    ls.statement.account_holder = "T"
    html = render_html(analyse([ls]))
    assert "Page 1: line 1 · Page 2: line 1" in html and "Page 12: line 1" in html
    assert "Pages to check by hand: 20" in html, "no entry is off there, but a row could not be read"


def test_the_chat_message_says_which_pages_to_check(monkeypatch, tmp_path):
    from analyser import service
    ls = _loaded("hdfc", [("0", "500", "1500"), ("200", "0", "1400"), ("100", "0", "1300")], pages=[1, 3, 3])
    monkeypatch.setattr(service, "load_statement", lambda *a, **k: ls)
    out = service.read_file(tmp_path / "x.pdf")
    assert out.status == service.SUSPICIOUS and "Pages to check by hand: 3" in out.message


def test_an_unknown_bank_is_refused_even_when_it_adds_up(tmp_path, monkeypatch):
    from analyser import service
    ls = _loaded("unknown", [("0", "500", "1500"), ("200", "0", "1300")])
    assert ls.check.ok
    monkeypatch.setattr(service, "load_statement", lambda *a, **k: ls)
    out = service.read_file(tmp_path / "x.pdf")
    assert out.status == service.REJECTED and "format" in out.message.lower()


def test_a_statement_over_the_page_limit_is_refused_at_once(tmp_path, monkeypatch):
    """A huge file is refused before any reading, with words saying what to do, not a crashed bot."""
    import pypdfium2 as pdfium

    from analyser import engine, service
    doc = pdfium.PdfDocument.new()
    for _ in range(3):
        doc.new_page(595, 842)
    doc.save(tmp_path / "long.pdf")
    monkeypatch.setattr(engine, "MAX_PAGES", 2)
    out = service.read_file(tmp_path / "long.pdf")
    assert out.status == service.UNREADABLE and "3 pages" in out.message and "2" in out.message


# ---------------------------------------------------------------- Union Bank

def test_union_bank_netbanking_download_is_detected_without_its_name():
    # The bank's name is only in the logo picture
    head = ("CAA\nYour Details Account Details\nName M/S SHOP Customer/CIF ID 123456789\n"
            "Date Transaction Id Remarks Amount( ) Balance( )\n")
    assert detect_bank_from_text(head, "Page 1 of 1").bank == "union"


def test_amounts_printed_to_one_decimal_take_their_paise_from_the_balance():
    from analyser.readers.generic import _fill_rounded_amounts
    tx = [_tx(credit="1000", balance="40790.85"),
          _tx(debit="96.8", balance="40694.09"),      # really 96.76: the bank prints one decimal
          _tx(credit="10000", balance="50694.09"),
          _tx(credit="35.4", balance="50729.45")]     # really 35.36
    _fill_rounded_amounts(tx)
    assert [t.debit for t in tx] == [D("0"), D("96.76"), D("0"), D("0")]
    assert tx[3].credit == D("35.36")


def test_a_real_mismatch_is_not_hidden_as_rounding():
    from analyser.readers.generic import _fill_rounded_amounts
    tx = [_tx(credit="1000", balance="1000.00"), _tx(debit="96.8", balance="902.00")]  # 1.20 off: not rounding
    _fill_rounded_amounts(tx)
    assert tx[1].debit == D("96.8")


def test_union_profile_turns_on_rounded_amounts():
    from analyser.readers.generic import ReaderOptions
    assert ReaderOptions.from_profile(_raw("union")).amounts_rounded
    assert not ReaderOptions.from_profile(_raw("axis")).amounts_rounded


def test_union_bank_upi_and_imps_entries_get_their_mode_and_party():
    from analyser.enrich.modes import IMPS, UPI, classify
    from analyser.enrich.parties import extract_name
    cases = [("UPIAB/123456789012/CR/JAGADEES/UJVN/jagadesh.manic", UPI, "JAGADEES"),
             ("UPIAR/123456789012/DR/RAJ KUMA/KVBL/rajkumarms0123", UPI, "RAJ KUMA"),
             ("IMPSAR/631234567890/BV AGRO FOODS/123456789012", IMPS, "BV AGRO FOODS"),
             ("IMPSAB/631234567890/SRI BHARATHI AGENCI/9312345678", IMPS, "SRI BHARATHI AGENCI")]
    for text, mode, name in cases:
        t = Transaction(date=date(2026, 1, 1), description=text, credit=D(100))
        assert classify(t) == mode, text
        assert extract_name(text) == name, text


def test_union_bank_other_entries_get_their_mode():
    from analyser.enrich.modes import CASH, ECS, RETURN, TRANSFER, classify
    cases = [("CARDLESS DEPOSIT/3483/123456789012", CASH),
             ("MOBFT/V K S FOODS PRIVATE /123456789012", TRANSFER),
             ("EMANCH/123456789012/Rs118/ADITYA BIRLA CAPITAL LI", ECS),
             ("Loan Recovery For290012345678901", ECS),
             ("REJECT:72003926:INSUFFICIENT FUNDS IN THE ACCO", RETURN)]
    for text, mode in cases:
        assert classify(Transaction(date=date(2026, 1, 1), description=text, debit=D(100))) == mode, text


def test_union_bank_rejected_payment_is_one_bounce_of_the_borrowers_own_payment():
    from analyser.enrich.modes import assign_modes
    from analyser.sections.returns import FUNDS, ISSUED, build_returns
    day = date(2026, 5, 26)
    tx = [Transaction(date=day, description="REJECT:72003926:INSUFFICIENT FUNDS IN THE ACCO", debit=D(50000)),
          Transaction(date=day, description="REJECT:72003926:INSUFFICIENT FUNDS IN THE ACCO", credit=D(50000))]
    assign_modes(tx)
    r = build_returns(tx)
    assert len(r.bounces) == 1
    assert r.bounces[0].kind == FUNDS
    assert r.bounces[0].direction == ISSUED


def test_rounded_amounts_are_found_without_being_told():
    from analyser.readers.generic import _looks_rounded
    rounded = [_tx(credit="1000", balance="40790.85"), _tx(debit="96.8", balance="40694.09"),
               _tx(credit="35.4", balance="40729.45")]
    assert _looks_rounded(rounded)


def test_normal_paise_amounts_are_not_taken_for_rounded():
    from analyser.readers.generic import _looks_rounded
    exact = [_tx(credit="1000", balance="1000.00"), _tx(debit="96.76", balance="903.24")]
    assert not _looks_rounded(exact)
    # whole-rupee amounts that add up exactly: nothing to fill
    whole = [_tx(credit="1000", balance="1000.07"), _tx(debit="500", balance="500.07")]
    assert not _looks_rounded(whole)
    # a gap bigger than rounding can explain is a real mismatch, never rounding
    wrong = [_tx(credit="1000", balance="1000.00"), _tx(debit="96.8", balance="902.00")]
    assert not _looks_rounded(wrong)


def _whole_rupees(n=12, wrong=None):
    """Amounts printed to the rupee, balances exact: 96.76 out is printed "97"."""
    balance, tx = D("5000.00"), []
    for i in range(n):
        exact = D("96.76") if i % 3 else D("250.31")
        balance += exact if i % 3 == 0 else -exact
        shown = str(exact.quantize(D(1)))
        if i == wrong:
            balance += D("40")
        tx.append(_tx(**{"credit" if i % 3 == 0 else "debit": shown}, balance=str(balance)))
    return tx


def _filled(tx, **known):
    from analyser.model import Statement
    from analyser.readers.generic import ReaderOptions, fill_rounded
    st = Statement(bank="x", transactions=tx, **known)
    fill_rounded(st, ReaderOptions())
    return st


def test_amounts_rounded_to_whole_rupees_take_their_paise_from_the_balance():
    st = _filled(_whole_rupees(), opening_balance=D("5000.00"))
    assert [t.debit or t.credit for t in st.transactions[:3]] == [D("250.31"), D("96.76"), D("96.76")]


def test_a_wrong_amount_among_whole_rupees_still_shows():
    from analyser.verify import verify
    st = _filled(_whole_rupees(wrong=6), opening_balance=D("5000.00"))
    assert [b.index for b in verify(st).breaks] == [6]


def test_one_small_mismatch_among_whole_amounts_is_not_called_rounding():
    tx = [_tx(credit="100", balance=str(D(1000) + 100 * i + (D("0.40") if i > 5 else 0))) for i in range(12)]
    assert all(t.credit == 100 for t in _filled(tx).transactions)


def test_printed_totals_of_rounded_amounts_are_matched():
    from analyser.verify import verify
    tx = _whole_rupees()
    totals = {"printed_total_debit": sum(t.debit for t in tx), "printed_total_credit": sum(t.credit for t in tx)}
    assert verify(_filled(tx, opening_balance=D("5000.00"), **totals)).ok
    totals["printed_total_debit"] += 100
    assert not verify(_filled(_whole_rupees(), opening_balance=D("5000.00"), **totals)).ok
