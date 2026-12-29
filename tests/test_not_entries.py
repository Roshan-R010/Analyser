"""Lines inside the table that are not entries: "Carried forward" / "Brought forward" repeating the balance
at a page break, and the column heading printed again. Read as part of the entry above, they give that
entry two balances, and a genuine statement looked SUSPICIOUS (found by tools/shake.py on HDFC, Axis
and SBI). They are left out in the second reading only, so a statement that already reads is untouched.
"""
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_shaker import ROWS, page

from analyser import engine
from analyser.readers.generic import ReaderOptions, read_statement
from analyser.readers.layout import Word, group_lines
from analyser.verify import verify

MORE = [("04/07/2026", "NEFT IN", "", "2,000.00", "1,02,400.00"),
        ("05/07/2026", "RENT", "10,000.00", "", "92,400.00"),
        ("06/07/2026", "UPI SHOP", "400.00", "", "92,000.00")]


def pdf_of(n):
    blank = SimpleNamespace(extract_text=lambda *a, **k: "")
    return SimpleNamespace(pages=[blank] * n)


def add_line(geo, top, text, balance=None, shift=12.0):
    """A line at `top`, everything below pushed down to make room."""
    for w in geo.words:
        if w.top >= top:
            w.top += shift
            w.bottom += shift
    geo.h_rules = sorted(r + shift if r >= top else r for r in geo.h_rules)
    x = 110
    for part in text.split():
        geo.words.append(Word(part, x, x + 5 * len(part), top, top + 7))
        x += 5 * len(part) + 4
    if balance:
        geo.words.append(Word(balance, 540 - 5 * len(balance), 540, top, top + 7))
    geo.lines = group_lines(geo.words)


def read(geos, **opt):
    st = read_statement(pdf_of(len(geos)), "x", ReaderOptions(**opt), geometries=geos)
    return st, verify(st)


def two_pages(rules=True):
    first, second = page(ROWS, rules=rules), page(MORE, rules=rules)
    st, check = read([first, second])
    assert check.ok and len(st.transactions) == 6, "the plain pages read"
    return first, second


def test_carried_and_brought_forward_at_the_page_break_are_left_out():
    for rules in (True, False):
        first, second = two_pages(rules)
        add_line(first, 136.5, "Carried forward", "1,00,400.00")
        add_line(second, 97.5, "Brought forward", "1,00,400.00")
        st, check = read([first, second], skip_marker_lines=True)
        assert check.ok and len(st.transactions) == 6, rules


def test_at_the_foot_of_a_page_the_first_reading_leaves_it_out_too():
    first, second = two_pages(rules=False)  # no grid: the line joins the entry above it
    add_line(first, 136.5, "Carried forward", "1,00,400.00")
    st, check = read([first, second])  # generic._leave_out_box
    assert check.ok and len(st.transactions) == 6
    assert not any("forward" in t.description.lower() for t in st.transactions)


def test_without_the_method_a_line_mid_page_does_not_add_up():
    first, second = two_pages(rules=False)
    add_line(first, 108.5, "Balance c/f", "900.00")
    _st, check = read([first, second])
    assert not check.ok, "so the second reading is what fixes it, and the first stays as it was"
    _st, check = read([first, second], skip_marker_lines=True)
    assert check.ok


def test_a_forward_line_in_the_middle_of_a_page_is_left_out():
    first, second = two_pages()
    add_line(first, 108.5, "Balance c/f", "900.00")  # between entries 1 and 2
    st, check = read([first, second], skip_marker_lines=True)
    assert check.ok and len(st.transactions) == 6


def test_the_heading_printed_again_mid_page_is_left_out():
    first, second = two_pages(rules=False)
    for w in second.words:
        if w.top >= 108.5:
            w.top += 14
            w.bottom += 14
    second.words += [Word(t, x, x + 6 * len(t), 108.5, 115.5) for t, x in
                     (("Date", 30), ("Description", 110), ("Debit", 330), ("Credit", 400), ("Balance", 470))]
    second.lines = group_lines(second.words)
    st, check = read([first, second], skip_marker_lines=True)
    assert check.ok and len(st.transactions) == 6


def test_an_entry_that_mentions_forward_is_kept():
    first, second = two_pages()
    for w in first.words:
        if w.text == "SALARY":
            w.text = "BROUGHT"
    st, check = read([first, second], skip_marker_lines=True)
    assert check.ok and len(st.transactions) == 6, "a dated line is an entry, whatever it says"


def test_the_second_reading_knows_the_method():
    names = [n for methods, _ in engine.second_options(ReaderOptions()) for n, _, _ in methods]
    assert "lines that are not entries left out" in names


def test_a_heading_mid_page_on_a_page_without_one_at_the_top_keeps_the_entries_above_it():
    first = page(ROWS, rules=False)
    second = page(MORE, rules=False)
    second.words = [w for w in second.words if w.top >= 90]  # page 2 starts straight with entries
    for w in second.words:
        if w.top >= 108.5:
            w.top += 14
            w.bottom += 14
    second.words += [Word(t, x, x + 6 * len(t), 108.5, 115.5) for t, x in
                     (("Date", 30), ("Description", 110), ("Debit", 330), ("Credit", 400), ("Balance", 470))]
    second.lines = group_lines(second.words)
    st, check = read([first, second])
    assert not check.ok, "the first reading drops the entry above the heading"
    st, check = read([first, second], skip_marker_lines=True)
    assert check.ok and len(st.transactions) == 6
