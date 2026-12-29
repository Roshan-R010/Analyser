"""The message sent with a report, and the SUSPICIOUS note on page 1: the same few plain words, with space."""
import re
from datetime import date
from decimal import Decimal as D

from test_new_layouts import _loaded

from analyser.analysis import analyse
from analyser.report.message import LIMIT, fit, report_message
from analyser.report.render import render_html

PAID = [("0", "500", "1500"), ("200", "0", "1100"), ("100", "0", "1000")]  # 1,300 expected, 1,100 printed
RECEIVED = [("0", "500", "1500"), ("0", "200", "1900"), ("100", "0", "1800")]  # 1,700 expected, 1,900 printed


def statement(rows, holder="RAMESH TRADERS", no=1, **kw):
    ls = _loaded("hdfc", rows, **kw)
    ls.statement.account_holder, ls.statement.statement_no, ls.statement.account_no = holder, no, f"12345678{no:04}"
    ls.statement.period_from, ls.statement.period_to = date(2026, 1, 1), date(2026, 1, 31)
    return ls


def plain(*loaded):
    return re.sub(r"</?b>", "", report_message(analyse(list(loaded))))


def box(*loaded):
    html = render_html(analyse(list(loaded))).split('<div class="verdict bad">')[1].split('<div class="stats">')[0]
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


def test_a_payment_that_does_not_add_up_is_told_in_plain_words():
    text = plain(statement(PAID))
    assert text.startswith("RAMESH TRADERS\nHDFC Bank · ")
    assert ("They had ₹1,500 and paid ₹200.\nIt should leave ₹1,300, but it says ₹1,100.\n₹200 is missing." in text)
    assert "\n\nSo this statement is marked as suspicious.\nPlease get a fresh statement directly from the bank." in text


def test_money_received_and_a_balance_too_high():
    assert ("They had ₹1,500 and received ₹200.\nIt should leave ₹1,700, but it says ₹1,900.\n₹200 is extra."
            in plain(statement(RECEIVED)))


def test_nothing_else_is_in_a_suspicious_message():
    text = plain(statement(PAID))
    for word in ("Money in", "average", "Checks", "entries", "lender"):
        assert word not in text


def test_page_one_says_the_same_words():
    note = box(statement(PAID))
    for words in ("They had ₹1,500 and paid ₹200.", "It should leave ₹1,300, but it says ₹1,100.", "₹200 is missing.",
                  "So this statement is marked as suspicious."):
        assert words in note


def test_two_places_are_explained_and_the_rest_only_by_page_and_line():
    """The owner, 25 Dec 2026: with several, only the pages and lines, and one or two explained."""
    rows = [("0", "10", str(1000 + 25 * (i + 1))) for i in range(5)] + [("0", "10", str(1125 + 10 * i)) for i in range(1, 60)]
    text = plain(statement(rows))
    assert text.count("They had") == 2 and "5 entries don't add up in all:\nPage 1: lines 1-5" in text
    note = box(statement(rows))
    assert note.count("They had") == 2 and "Page 1: lines 1-5" in note


def test_a_long_list_of_pages_is_cut_in_the_message_but_not_in_the_report():
    rows = [("0", "10", str(1000 + 25 * (i + 1))) for i in range(14)]
    ls = statement(rows, pages=list(range(1, 15)))
    ls.own_numbers = True
    text = plain(ls)
    assert "Page 10: line 1\n+4 more pages, listed in the report" in text and "Page 11" not in text
    assert "Page 14: line 1" in box(ls)


def test_only_the_printed_totals_are_wrong():
    ls = statement([("0", "500", "1500"), ("200", "0", "1300")])
    ls.statement.printed_total_debit = D("900")
    from analyser.verify import verify
    ls.check = verify(ls.statement)
    assert "The payments add up to ₹200, but the statement's total says ₹900." in plain(ls)
    assert "The payments add up to ₹200" in box(ls)


def test_two_statements_say_which_one():
    text = plain(statement(PAID), statement([("0", "500", "1500")], holder="KAVITHA R", no=2))
    assert text.startswith("RAMESH TRADERS, KAVITHA R\n2 statements · ") and "HDFC Bank 0001 · Page 1 · " in text


def test_a_good_statement_is_short_too():
    text = plain(statement([("0", "500", "1500"), ("200", "0", "1300")]))
    assert "✓ Every balance adds up." in text and "Money in" not in text and "suspicious" not in text.lower()


def test_bounces_are_left_to_the_report():
    from test_report import _statement
    report = analyse([_statement()])
    assert report.returns.bounces
    assert report_message(report) == ("<b>TEST TRADERS</b>\nICICI Bank · 01 Jan 2026 to 31 Mar 2026\n\n"
                                      "✓ Every balance adds up.")


def test_names_cannot_break_the_formatting():
    assert "A &amp; B &lt;TRADERS&gt;" in report_message(analyse([statement(PAID, holder="A & B <TRADERS>")]))


def test_a_long_message_is_cut_between_paragraphs():
    cut = fit("\n\n".join(["<b>" + "x" * 300 + "</b>"] * 6))
    assert len(cut) <= LIMIT and cut.count("<b>") == cut.count("</b>") == 3
