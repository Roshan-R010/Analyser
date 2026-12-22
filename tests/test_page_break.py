"""An entry cut by a page break: its pieces at the foot of one page and the top of the next go back
together, whatever the cut (a date, a number, even one digit). The balances around it decide."""
from datetime import date
from decimal import Decimal

from analyser.model import Statement
from analyser.readers.generic import ReaderOptions, _add_row, _join_at_page_break, _row_of
from analyser.readers.layout import Column, Line, Table, Word

D = Decimal
TABLE = Table(columns=[Column("Date", "date", 0, 60), Column("Value Date", "value_date", 60, 120),
                       Column("Narration", "description", 120, 300), Column("Withdrawal", "debit", 300, 400),
                       Column("Deposit", "credit", 400, 500), Column("Balance", "balance", 500, 600)],
              header_bottom=0)
X = {"date": 5, "value_date": 65, "description": 125, "debit": 305, "credit": 405, "balance": 505}
OPT = ReaderOptions()


def line(top, **cells):
    return Line([Word(text, X[f], X[f] + 40, top, top + 8) for f, text in cells.items()])


def row(page, *lines):
    return _row_of(list(lines), TABLE, page)


def read(rows):
    st = Statement(bank="x")
    for r in rows:
        _add_row(st, r, OPT)
    return [(t.date, t.debit, t.credit, t.balance) for t in st.transactions]


BEFORE = line(700, date="01-11-2026", value_date="01-11-2026", description="NEFT", credit="1,000.00",
              balance="4,000.00")
AFTER = line(80, date="02-11-2026", value_date="02-11-2026", description="UPI", debit="100.00", balance="3,400.00")
CUT = (date(2026, 11, 1), D("500"), D("0"), D("3500"))


def join(last_lines, head=(), next_first=(), tail=()):
    rows = [row(1, BEFORE), row(1, *last_lines)]
    nxt = ([row(2, *next_first)] if next_first else []) + [row(2, AFTER)]
    _join_at_page_break(rows, list(tail), list(head), nxt, TABLE, OPT)
    return read(rows + nxt)


def test_the_year_of_the_date_on_the_next_page():
    got = join([line(790, date="01-11-", value_date="01-11-2026", description="UPIOUT", debit="500.00",
                      balance="3,500.00")], head=[line(40, date="2026")])
    assert got[1] == CUT and len(got) == 3


def test_one_digit_of_the_date_on_this_page_the_rest_on_the_next():
    # "0" at the foot of page 1; "1-11-2026" opens page 2 and looks like an entry of its own
    got = join([line(790, date="0", value_date="01-11-2026", description="UPIOUT", debit="500.00",
                      balance="3,500.00")], next_first=[line(40, date="1-11-2026")])
    assert got[1] == CUT and len(got) == 3


def test_an_amount_cut_in_two():
    got = join([line(790, date="01-11-2026", value_date="01-11-2026", description="UPIOUT", debit="50",
                      balance="3,500.00")], head=[line(40, debit="0.00")])
    assert got[1] == CUT, "50 alone reads as an amount, but the balances say 500"


def test_a_balance_cut_in_two():
    got = join([line(790, date="01-11-2026", value_date="01-11-2026", description="UPIOUT", debit="500.00",
                      balance="3,5")], head=[line(40, balance="00.00")])
    assert got[1] == CUT


def test_the_next_entrys_start_at_the_foot_of_the_page():
    # This page's last entry is whole; under it, the next entry's first digit; the rest on page 2
    whole = line(780, date="01-11-2026", value_date="01-11-2026", description="UPIOUT", debit="500.00",
                 balance="3,500.00")
    rows = [row(1, BEFORE), row(1, whole, line(792, date="0"))]
    nxt = [row(2, line(40, date="2-11-2026", value_date="02-11-2026", description="UPI", debit="100.00",
                       balance="3,400.00")),
           row(2, line(80, date="03-11-2026", value_date="03-11-2026", description="IMPS", credit="50.00",
                       balance="3,450.00"))]
    _join_at_page_break(rows, [], [], nxt, TABLE, OPT)
    got = read(rows + nxt)
    assert got[1] == CUT and got[2] == (date(2026, 11, 2), D("100"), D("0"), D("3400")) and len(got) == 4


def test_a_whole_entry_is_left_alone_and_a_brought_forward_line_not_added():
    got = join([line(790, date="01-11-2026", value_date="01-11-2026", description="UPIOUT", debit="500.00",
                      balance="3,500.00")], head=[line(40, description="B/F", balance="3,500.00")])
    assert got[1] == CUT


def test_a_join_the_balances_do_not_back_is_not_made():
    got = join([line(790, date="01-11-2026", value_date="01-11-2026", description="UPIOUT", debit="50",
                      balance="3,500.00")], head=[line(40, debit="7.00")])  # 507 does not fit either
    assert got[1][1] == D("50"), "left as it was: the balance check then shows the gap"


def test_newest_first_statements_are_joined_too():
    newer = line(700, date="02-11-2026", value_date="02-11-2026", description="UPI", debit="100.00",
                 balance="3,400.00")
    older = line(80, date="31-10-2026", value_date="31-10-2026", description="NEFT", credit="1,000.00",
                 balance="4,000.00")
    rows = [row(1, newer), row(1, line(790, date="01-11-2026", value_date="01-11-2026", description="UPIOUT",
                                          debit="50", balance="3,500.00"))]
    nxt = [row(2, older)]
    _join_at_page_break(rows, [], [line(40, debit="0.00")], nxt, TABLE, OPT)
    assert read(rows)[1] == CUT


def page_header():
    """Lines a statement prints at the top of every page, above the entries (HDFC, Axis)."""
    return [Line([Word("Page", 5, 30, 10, 18), Word("No.:", 32, 50, 10, 18), Word("2", 52, 56, 10, 18)]),
            Line([Word("Account", 5, 45, 22, 30), Word("Branch", 47, 80, 22, 30), Word(":", 82, 84, 22, 30),
                  Word("MAIN", 86, 110, 22, 30), Word("ROAD", 112, 140, 22, 30), Word("CHENNAI", 320, 380, 22, 30),
                  Word("600001", 420, 460, 22, 30), Word("Ph", 505, 520, 22, 30)])]


def test_the_rest_of_a_cut_balance_below_the_next_pages_own_header_block():
    got = join([line(790, date="01-11-2026", value_date="01-11-2026", description="UPIOUT", debit="500.00",
                      balance="3,5")], head=page_header() + [line(40, balance="00.00")])
    assert got[1] == CUT and len(got) == 3


def test_the_rest_of_a_cut_date_below_the_next_pages_own_header_block():
    got = join([line(790, date="01-11-", value_date="01-11-2026", description="UPIOUT", debit="500.00",
                      balance="3,500.00")], head=page_header() + [line(40, date="2026")])
    assert got[1] == CUT and len(got) == 3


def test_amounts_alone_below_the_next_pages_header_block():
    got = join([line(790, date="01-11-2026", value_date="01-11-2026", description="UPIOUT")],
               head=page_header() + [line(40, debit="500.00", balance="3,500.00")])
    assert got[1] == CUT and len(got) == 3


def test_the_cut_off_balance_inside_the_next_pages_first_entry():
    # Ruled pages group by band: the rest of the cut entry lands in the band of the next page's first entry
    nxt_first = [line(40, balance="3,500.00"),
                 line(52, date="02-11-2026", value_date="02-11-2026", description="NEFT", credit="200.00",
                      balance="3,700.00")]
    rows = [row(1, BEFORE), row(1, line(790, date="01-11-2026", value_date="01-11-2026", description="UPIOUT",
                                         debit="500.00"))]
    nxt = [row(2, *nxt_first), row(2, line(80, date="03-11-2026", value_date="03-11-2026", description="UPI",
                                            debit="100.00", balance="3,600.00"))]
    assert _join_at_page_break(rows, [], [], nxt, TABLE, OPT)
    got = read(rows + nxt)
    assert got[1] == CUT and got[2] == (date(2026, 11, 2), D("0"), D("200"), D("3700")) and len(got) == 4
