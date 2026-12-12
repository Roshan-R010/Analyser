"""Tamilnad Mercantile Bank: its "Opening Balance" is the balance after the first few entries of the
first day. Checked without private files (all numbers are made up)."""
from datetime import date
from decimal import Decimal as D

from analyser.model import Statement, Transaction
from analyser.verify import verify


def _st(printed_opening, quirk=True):
    d1, d2 = date(2026, 9, 1), date(2026, 9, 2)
    tx = [Transaction(d1, "a", debit=D("1000"), balance=D("9000")),
          Transaction(d1, "b", credit=D("500"), balance=D("9500")),   # printed opening is this one
          Transaction(d1, "c", debit=D("200"), balance=D("9300")),
          Transaction(d2, "d", credit=D("700"), balance=D("10000"))]
    return Statement(bank="tmb", transactions=tx, opening_balance=D("10000"),  # worked out from row 1
                     printed_opening=printed_opening, printed_closing=D("10000"),
                     opening_after_first_rows=quirk)


def test_opening_printed_after_first_day_entries_is_accepted():
    assert verify(_st(D("9500"))).ok


def test_without_the_bank_rule_the_same_statement_fails():
    assert not verify(_st(D("9500"), quirk=False)).ok


def test_opening_that_is_no_first_day_balance_still_fails():
    assert not verify(_st(D("9400"))).ok


def test_opening_matching_a_later_day_balance_still_fails():
    assert not verify(_st(D("10000") + D("0.01"))).ok
    st = _st(D("10000"))
    st.opening_balance = D("10000.50")  # rows chain wrong on purpose: first row breaks
    assert not verify(st).ok


def test_profile_reads_the_rule():
    from analyser.profiles import load_profiles
    from analyser.readers.generic import ReaderOptions
    tmb = next(p for p in load_profiles() if p.id == "tmb")
    assert ReaderOptions.from_profile(tmb.raw).opening_after_first_rows


# ---------------------------------------------------------------- wording (made-up names)
import pytest  # noqa: E402

from analyser.enrich.modes import assign_modes  # noqa: E402
from analyser.enrich.parties import assign_parties  # noqa: E402


@pytest.mark.parametrize("desc, debit, cheque, mode, party", [
    ("IWCLG-RAVI KUMAR", "100", "1234567", "Cheque", "RAVI KUMAR"),
    ("MBank/626411984723/Tr by ARUL MANI", "", "", "Transfer", "ARUL MANI"),
    ("MBank/629408382008/Tr To ARUL MA/Transfer", "100", "", "Transfer", "ARUL MA"),
    ("200/TR/IBO/GLOBAL TRADERS", "100", "1644840", "Cheque", "GLOBAL TRADERS"),
    ("TR/NAGAM/ARUL MANI", "", "", "Transfer", "ARUL MANI"),
    ("Std Ins to 015201650100001", "100", "", "Transfer", "A/C 015201650100001"),
    ("MNDTREGCHRG20261013SOME FINANCE", "59", "", "Charges", "Charges"),
    ("MNDTCANCLCHRG20261210SOME FINANCE", "59", "", "Charges", "Charges"),
    ("TO/CHQ BOOK ISSUE", "295", "", "Charges", "Charges"),
    ("DUPLICATE STATEMENT", "118", "", "Charges", "Charges"),
    ("UPI/661094252092/RAVI K/CNRB/UPI", "100", "", "UPI", "RAVI K"),  # general rules still apply
])
def test_tmb_wording(desc, debit, cheque, mode, party):
    t = Transaction(date(2026, 9, 1), desc, debit=D(debit or "0"), credit=D("0" if debit else "100"),
                    cheque_no=cheque, bank="tmb")
    assign_modes([t])
    assign_parties([t], ["SOMEONE ELSE"])
    assert (t.mode, t.party_clean) == (mode, party)


def test_tmb_wording_is_only_used_for_tmb():
    t = Transaction(date(2026, 9, 1), "IWCLG-RAVI KUMAR", debit=D("100"), bank="kvb")
    assign_modes([t])
    assign_parties([t], [])
    assert t.party_clean == "IWCLG"


def test_account_number_and_holder_from_the_header():
    from analyser.details import read_details
    from analyser.profiles import load_profiles
    tmb = next(p for p in load_profiles() if p.id == "tmb")
    header = ("Statement for A/c 012300045600078 Between 01-09-2026 and 11-12-2026\n"
              "Customer ID: 1234567 Branch Code : 012\n"
              "Name : RAVI KUMAR Branch Name : SOME TOWN\n")
    d = read_details(header, tmb.raw)
    assert (d.account_no, d.holder) == ("012300045600078", "RAVI KUMAR")
    assert (str(d.period_from), str(d.period_to)) == ("2026-09-01", "2026-12-11")
