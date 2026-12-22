"""The shaker (tools/shake.py) bends what it says it bends, on a made-up page: no private statement needed."""
import copy
import random
import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import shake

from analyser.readers.generic import ReaderOptions
from analyser.readers.layout import PageGeometry, Word, group_lines

COLS = [("Date", 30), ("Description", 110), ("Debit", 330), ("Credit", 400), ("Balance", 470)]


def page(rows, top=100.0, pitch=12.0, rules=True) -> PageGeometry:
    """A heading and one-line entries: (date, description, debit, credit, balance)."""
    words = [Word(t, x, x + 6 * len(t), top - 15, top - 8) for t, x in COLS]
    h = [top - 2]
    for i, (d, desc, dr, cr, bal) in enumerate(rows):
        y = top + i * pitch
        words.append(Word(d, 30, 80, y, y + 7))
        x = 110
        for part in desc.split():
            words.append(Word(part, x, x + 5 * len(part), y, y + 7))
            x += 5 * len(part) + 4
        for text, right in ((dr, 390), (cr, 460), (bal, 540)):
            if text:
                words.append(Word(text, right - 5 * len(text), right, y, y + 7))
        h.append(y + pitch - 2.5)
    return PageGeometry(words=words, lines=group_lines(words), h_rules=h if rules else [], v_rules=[],
                        width=600, height=800)


ROWS = [("01/07/2026", "UPI PAYMENT", "100.00", "", "900.00"),
        ("02/07/2026", "SALARY", "", "1,00,000.00", "1,00,900.00"),
        ("03/07/2026", "ATM CASH", "500.00", "", "1,00,400.00")]


def views(*pages):
    return shake._views([copy.deepcopy(p) for p in pages], ReaderOptions())


def words_of(v, text):
    return [w for w in v.geo.words if w.text == text]


def test_the_page_is_seen_as_the_reader_sees_it():
    (v,) = views(page(ROWS))
    assert v.table is not None and len(v.rows) == 3
    assert [v.field(w) for w in v.rows[0].anchor.words][:1] == ["date"]
    assert v.pitch == pytest.approx(12.0)


def test_amounts_lower_moves_only_the_amounts():
    (v,) = views(page(ROWS))
    before = {(w.text, w.top) for w in v.geo.words}
    shake.SHAKES["amounts_lower"].fn([v], 0.5, random.Random(1))
    moved = {w.text for w in v.geo.words if (w.text, w.top) not in before}
    assert moved == {"100.00", "1,00,000.00", "500.00"}, "the date, description and balance stay put"
    assert words_of(v, "100.00")[0].top == pytest.approx(100 + 6)


def test_page_cut_moves_the_last_entrys_balance_to_the_top_of_the_next_page():
    first, second = page(ROWS), page(ROWS, rules=False)
    vs = views(first, second)
    n = shake.SHAKES["page_cut"].fn(vs, "balance", random.Random(1))
    assert n == 1
    assert "1,00,400.00" not in [w.text for w in vs[0].geo.words if w.top >= 124]
    moved = [w for w in vs[1].geo.words if w.text == "1,00,400.00"]
    assert len(moved) == 2 and min(w.top for w in moved) < 100, "on top of the next page's own entries"


def test_a_date_split_by_the_page_break_keeps_both_halves():
    vs = views(page(ROWS), page(ROWS))
    shake.SHAKES["page_cut"].fn(vs, "date_split", random.Random(3))
    head = next(w.text for w in vs[0].geo.words if w.top == 124 and w.x0 < 90)
    tail = next(w.text for w in vs[1].geo.words if 90 < w.top < 100 and w.x0 < 90)  # below the heading
    assert head + tail == "03/07/2026"


def test_commas_and_dates_are_rewritten_faithfully():
    assert shake._group("10000000", "indian") == "1,00,00,000"
    assert shake._group("10000000", "western") == "10,000,000"
    assert shake._group("10000000", "none") == "10000000"
    assert shake._format_date(date(2026, 7, 1), "dd Mon yyyy") == ["01", "Jul", "2026"]
    assert shake._format_date(date(2026, 7, 1), "d/m/yyyy") == ["1/7/2026"]
    (v,) = views(page(ROWS))
    shake.SHAKES["commas"].fn([v], "western", random.Random(1))
    assert words_of(v, "100,000.00") and words_of(v, "100,900.00")


def test_balance_side_word_keeps_the_value():
    (v,) = views(page(ROWS))
    shake.SHAKES["balance_side"].fn([v], "word", random.Random(1))
    assert len(words_of(v, "Cr")) == 3 and words_of(v, "900.00")
    (v,) = views(page(ROWS))
    shake.SHAKES["balance_side"].fn([v], "glued", random.Random(1))
    assert words_of(v, "900.00Cr")


def test_a_shake_with_nothing_to_bend_says_so():
    (v,) = views(page(ROWS))
    assert shake.SHAKES["negatives"].fn([v], "paren", random.Random(1)) == 0, "no balance below zero"


def test_junk_line_lands_between_entries_and_pushes_the_rest_down():
    (v,) = views(page(ROWS))
    shake.SHAKES["junk_line"].fn([v], "continued", random.Random(1))
    junk = words_of(v, "continued")[0]
    assert words_of(v, "01/07/2026")[0].top < junk.top < words_of(v, "02/07/2026")[0].top
    assert words_of(v, "02/07/2026")[0].top == pytest.approx(112 + 12 * 1.2), "the rest moved down by a line"


def test_the_same_seed_bends_the_same_entries():
    a, b = views(page(ROWS)), views(page(ROWS))
    shake.SHAKES["some_amounts_lower"].fn(a, 0.5, random.Random("1:x"))
    shake.SHAKES["some_amounts_lower"].fn(b, 0.5, random.Random("1:x"))
    assert [(w.text, w.top) for w in a[0].geo.words] == [(w.text, w.top) for w in b[0].geo.words]


def test_every_shake_runs_on_a_plain_page_without_error():
    for sh in shake.SHAKES.values():
        for strength in sh.strengths:
            vs = views(page(ROWS), page(ROWS))
            sh.fn(vs, strength, random.Random(1))
            for v in vs:
                shake._rebuild(v)


def test_words_are_cut_only_where_a_cell_can_wrap():
    assert shake._wrap_points("01-NOV-2026") == [3, 7]
    assert shake._wrap_points("9,99,999.99CR") == [2, 5, 11]
    assert shake._wrap_points("12345") == []
