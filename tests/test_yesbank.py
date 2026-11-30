"""Yes Bank's layout, checked without private files (all names and numbers here are made up)."""
from datetime import date
from decimal import Decimal as D

import pytest

from analyser.enrich.cheques import assign_cheques
from analyser.enrich.modes import assign_modes
from analyser.enrich.parties import assign_parties
from analyser.model import Statement, Transaction
from analyser.readers.generic import ReaderOptions, read_statement
from analyser.readers.layout import PageGeometry, Word, find_table, group_lines
from analyser.sections.returns import build_returns
from analyser.verify import verify

# Column left edges, as on the real page
DATE, VALUE, REF, DESC, DEBIT, CREDIT, BALANCE = 25, 120, 220, 402, 586, 637, 678


def _words(x, top, text):
    out = []
    for part in text.split():
        out.append(Word(part, x, x + 4.0 * len(part), top, top + 8))
        x += 4.0 * len(part) + 2
    return out


def _heading():
    return (_words(684, 125, "Running")
            + _words(DATE, 130, "Transaction Date") + _words(VALUE, 130, "Value Date")
            + _words(REF, 130, "Reference No") + _words(DESC, 130, "Description")
            + _words(DEBIT, 130, "Withdrawals") + _words(CREDIT, 130, "Deposits")
            + _words(684, 135, "Balance"))


def _row(top, day, debit="", credit="", balance=""):
    words = _words(DATE, top, day) + _words(VALUE, top, day) + _words(BALANCE, top, balance)
    return words + _words(DEBIT, top, debit) + _words(CREDIT, top, credit)


def _geo(words, rules):
    columns = [(x, 121, 829) for x in (21, 117, 215, 400, 582, 633, 675, 723)]  # ruled, as on the real page
    return PageGeometry(words=words, lines=group_lines(words), h_rules=rules, v_rules=columns, width=737)


class _Page:
    def extract_text(self):
        return ""


class _Pdf:
    def __init__(self, pages):
        self.pages = [_Page() for _ in range(pages)]


def _read(geos, **options):
    return read_statement(_Pdf(len(geos)), "yesbank", ReaderOptions(**options), geometries=geos)


def test_first_entry_under_the_heading_is_not_taken_into_the_heading():
    # Its description starts with a line that has no digits, close below the second heading line
    words = _heading() + _words(DESC, 149, "CTS CLG NUN SOME TRADERS") + _row(154, "08-Jun-2026", "100.00", "", "900.00")
    words += _words(DESC, 159, "SOME BANK LTD.")
    geo = _geo(words, [121, 145, 169])
    assert find_table(geo).header_bottom < 149
    tx = _read([geo]).transactions
    assert [(t.debit, t.balance) for t in tx] == [(D("100.00"), D("900.00"))]
    assert tx[0].description == "CTS CLG NUN SOME TRADERS SOME BANK LTD."


def test_a_description_that_runs_onto_the_next_page_stays_with_its_entry():
    page1 = _geo(_heading() + _words(DESC, 149, "UPI/ 1/ From:abc-") + _row(154, "08-Jun-2026", "100.00", "", "900.00"),
                 [121, 145, 169])
    page2 = _geo(_heading() + _words(DESC, 149, "2@ybl/ To:ravi@okaxis")
                 + _words(DESC, 183, "NEXT ENTRY") + _row(188, "09-Jun-2026", "", "50.00", "950.00"),
                 [121, 145, 169, 203])
    tx = _read([page1, page2], rows_split_across_pages=True, description_join="hyphen").transactions
    assert [t.description for t in tx] == ["UPI/ 1/ From:abc-2@ybl/ To:ravi@okaxis", "NEXT ENTRY"]


def _tx(debit="0", credit="0", balance="0", day=1):
    return Transaction(date=date(2026, 1, day), description="x", debit=D(debit), credit=D(credit), balance=D(balance))


def _statement(opening, *tx, grouped=True):
    return Statement(bank="yesbank", opening_balance=D(opening), transactions=list(tx), grouped_balance=grouped)


def test_entries_posted_together_share_one_balance():
    # A charge and its GST both print the balance after the two of them
    assert verify(_statement("1000", _tx(debit="46", balance="945.72"), _tx(debit="8.28", balance="945.72"))).ok
    # A returned cheque and its rejection leave the balance where it was, on both rows
    st = _statement("500", _tx(credit="100", balance="500"), _tx(debit="100", balance="500"),
                    _tx(debit="20", balance="480"))
    result = verify(st)
    assert result.ok and result.rows_checked == 3


def test_a_shared_balance_that_does_not_add_up_is_still_a_break():
    assert not verify(_statement("1000", _tx(debit="46", balance="900"), _tx(debit="8.28", balance="900"))).ok
    # Different days are not one posting
    assert not verify(_statement("1000", _tx(debit="46", balance="945.72", day=1),
                                 _tx(debit="8.28", balance="945.72", day=2))).ok


def test_other_banks_must_still_add_up_row_by_row():
    st = _statement("1000", _tx(debit="46", balance="945.72"), _tx(debit="8.28", balance="945.72"), grouped=False)
    assert not verify(st).ok


# ---------------------------------------------------------------- what the entries say

OWN = "9000012345-ab1c-2@ybl"


def _entry(description, debit="0", credit="0", ref="", day=1, bank="yesbank"):
    return Transaction(date=date(2026, 10, day), description=description, debit=D(debit), credit=D(credit),
                       balance=D("0"), ref_no=ref, bank=bank)


def _enriched(*tx, holder="SAMPLE TRADER K"):
    tx = list(tx)
    assign_modes(tx)
    assign_cheques(tx)
    assign_parties(tx, [holder])
    return tx


def _paid(other, remark="Payment from PhonePe", own=OWN):
    return _entry(f"UPI/ 100/ From:{own}/ To:{other}/ {remark}", debit="10")


@pytest.mark.parametrize("description, mode", [
    ("FTX/ A2A/ 0M0001/ YESAP1/ PhonePe Limited/ F09 M2", "Transfer"),
    ("ATW:1003:SOME BR:+YBL SOME BR CHENNAI TNIN 20:50:49", "Cash"),
    ("ATD:1003:S1T01:+1 SOME NAGAR CHENNAI TNIN 11:14:05", "Cash"),
    ("CHQ PAID_SELF-SOMEWHERE", "Cash"),
    ("PCA:1032:47000:POWERBOARD 406 SOMEWHERE IN11-JUN-26 14:17:06", "Card"),
    ("DIFF TTUM DT:11/ 06/ 26:POWERBOARD 406 SOM", "Card"),
    ("APIFunds Trf to XX0719/ DC Upgrade Fee/ UPGRADE DEBIT CARD NOV 2026", "Charges"),
    ("CHQ RETURN TECHNICAL REASONS 12-Oct-2026", "Charges"),
    ("Inward CHQ Return Chrgs for 08-Oct-2026", "Charges"),
    ("CHQ RETN - FUNDS INSUFFICIENT", "Return"),
    ("I/ W Chq Ret-SIGNATURE MISMATCH", "Return"),
    ("By Clg(Rej)FUNDS INSUFFICIENT", "Return"),
    ("CTS CLG NUN CASH AND CARRY STORES UCO BANK", "Cheque"),
    ("UPI/ 100/ From:a@ybl/ To:b@ybl/ electricity charges", "UPI"),
])
def test_payment_mode(description, mode):
    assert _enriched(_entry(description, debit="10"))[0].mode == mode


@pytest.mark.parametrize("description, party", [
    # The other side of a UPI payment, never the borrower's own id
    (f"UPI/ 1/ From:{OWN}/ To:ravi.kumar-4@okhdfcbank/ Payment from PhonePe", "RAVI.KUMAR"),
    (f"UPI/ 1/ From:{OWN}/ To:somestores9884511959@tmb/ Payment from PhonePe", "SOMESTORES"),
    (f"UPI/ 1/ From:{OWN}/ To:somestoresxxxxxx1959@tmb/ Payment from PhonePe", "SOMESTORES"),
    # Ids a payment app hands to merchants: the number is what tells them apart
    (f"UPI/ 1/ From:{OWN}/ To:Vyapar.169500000001@hdfcbank/ Payment from PhonePe", "VYAPAR.169500000001"),
    (f"UPI/ 1/ From:{OWN}/ To:paytm.s16abc@pty/ Payment from PhonePe", "PAYTM.S16ABC"),
    (f"UPI/ 1/ From:{OWN}/ To:9342000000@ptyes/ Payment from PhonePe", "9342000000"),
    (f"UPI/ 1/ From:{OWN}/ To:bharatpe.0100@indus/ Pay To SOME CINEMA", "SOME CINEMA"),
    # Cheques paid in clearing: the payee, without their bank's name
    ("CTS CLG NUN SOME AGENCIES PUNJAB NATIONAL BANK", "SOME AGENCIES"),
    ("CTS CLG NUN S S TRADERS UNION BANK OF INDIA", "S S TRADERS"),
    ("CTS CLG NUN A B TRADERS TAMILNAD MERCANTILE BANK LTD.", "A B TRADERS"),
    ("CHQ PAID-SOMEBODY-SOMEBRANCH", "SOMEBODY"),
    ("FTX/ A2A/ 0M0001/ YESAP1/ PhonePe Limited/ F09 M2", "PHONEPE LIMITED"),
    ("IMPS/ NA/ XXXX7044/ RRN:1/ 33/ HDFC BANK/ SOMEBODY TRADERS/ MOBTXN", "SOMEBODY TRADERS"),
    ("IMPS/ ANIL/ XXX0708/ RRN:2/ KARUR VYSYA BANK", "ANIL"),
    ("PCA:1032:47000:POWERBOARD 406 SOMEWHERE IN11-JUN-26 14:17:06", "POWERBOARD"),
    ("DIFF TTUM DT:11/ 06/ 26:POWERBOARD 406 SOM", "POWERBOARD"),
    # The bank names nobody
    ("To Clg", "Unknown"),
    ("Funds Trf to XX0810/ RRN:1/ To : IMPS/ Select remark", "Unknown"),
    ("CHQ DEPOSIT MUM-KVB - 27-MAY-26 - NARIMA", "Unknown"),
    ("Chq Paid-INWARD HIGH VALUE-INDIAN BANK-INDIAN BANK", "Unknown"),
])
def test_party(description, party):
    assert _enriched(_entry(description, debit="10"))[0].party_clean == party


def test_money_received_by_upi_is_named_after_the_payer():
    tx = _enriched(_entry(f"UPI/ 1/ From:anita55@oksbi/ To:{OWN}/ UPI", credit="10"))
    assert tx[0].party_clean == "ANITA"


def test_moving_money_to_your_own_upi_id_is_self_even_when_the_number_is_masked():
    tx = _enriched(_paid("XXXXXX2345-ab1c@ybl", own="9000012345-ab1c-2@ybl"),
                   _paid("XXXXXX2347@ybl"))  # another number is another person
    assert [t.party_clean for t in tx] == ["Self", "XXXXXX2347"]


def test_a_masked_id_joins_the_full_one_only_when_just_one_fits():
    tx = _enriched(_paid("9884200001@axl"), _paid("XXXXXX0001@axl"),
                   _paid("9111100002@axl"), _paid("9222200002@axl"), _paid("XXXXXX0002@axl"))
    assert [t.party_clean for t in tx] == ["9884200001", "9884200001", "9111100002", "9222200002", "XXXXXX0002"]


def test_cheque_numbers_come_from_the_twelve_digit_column():
    tx = _enriched(_entry("RTGS Dr-ABCD0000123-SOME ENTERPRISES-SOMEWHERE-YESBR1", debit="10", ref="000000123456"),
                   _entry("ATW:1003:SOME BR:+YBL TNIN 20:50:49", debit="10", ref="000000000222"),
                   _entry("CASH DEP-SELF-SAMPLE TRADER-SOMEWHERE", credit="10", ref="000000000000"),
                   _entry("CHQ RETN - FUNDS INSUFFICIENT", debit="10", ref="000000000321"))
    assert [t.cheque_no for t in tx] == ["123456", "", "", "321"]


def test_other_banks_are_not_read_with_these_rules():
    assert _enriched(_entry("CHQ RETURN TECHNICAL REASONS 12-Oct-2026", debit="10", bank="axis"))[0].mode == "Return"


def test_a_cheque_returned_and_the_payment_it_was_printed_before_are_linked():
    tx = _enriched(_entry("By Clg(Rej)FUNDS INSUFFICIENT", credit="500", ref="000000555111", day=7),
                   _entry("CTS CLG NUN SOMEBODY UCO BANK", debit="500", ref="000000555111", day=7),
                   _entry("By Clg(Rej)FUNDS INSUFFICIENT", credit="500", ref="000000555111", day=8),
                   _entry("CTS CLG NUN SOMEBODY UCO BANK", debit="500", ref="000000555111", day=8),
                   _entry("Inward CHQ Return Chrgs for 08-Oct-2026", debit="750", day=13),
                   _entry("Inward CHQ Return Chrgs for 07-Oct-2026", debit="750", day=13))
    first, second = build_returns(tx).bounces
    assert (first.original, second.original) == (tx[1], tx[3])
    assert (first.charges, second.charges) == ([tx[5]], [tx[4]])  # each charge to the day it names


def test_the_charge_for_a_technical_return_is_not_a_second_bounce():
    tx = _enriched(_entry("I/ W Chq Ret-SIGNATURE MISMATCH", credit="500", ref="000000555222", day=3),
                   _entry("CHQ RETURN TECHNICAL REASONS 03-Oct-2026", debit="50", day=11))
    [bounce] = build_returns(tx).bounces
    assert bounce.kind == "Technical" and bounce.charges == [tx[1]]
