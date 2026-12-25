"""The loop that lets Claude write the one fix our reader is missing (selffix.py). Claude is faked here: the
answers are functions written by hand, so these tests cost nothing."""
import copy
import json
import re
from contextlib import ExitStack
from datetime import timedelta
from decimal import ROUND_DOWN, Decimal
from types import SimpleNamespace
from unittest import mock

import pdfplumber
import pytest
from hard_statement import build, entries

from analyser import selffix, verify
from analyser.readers import generic
from analyser.readers.generic import ReaderOptions, read_statement
from analyser.readers.layout import page_geometry
from analyser.readers.parse import parse_date

NEAREST = """
def fix(pages):
    moves = []
    for page in pages:
        rows = page["rows"]
        for w in page["words"]:
            if w["column"] in ("amount", "balance") and rows:
                best = min(rows, key=lambda r: abs(r["top"] - w["top"]))
                if best["id"] != w["row"]:
                    moves.append({"words": [w["id"]], "row": best["id"]})
    return moves
"""
JOIN = """
def fix(pages):
    moves = []
    for a, b in zip(pages, pages[1:]):
        if not a["rows"]:
            continue
        first = b["rows"][0]["top"] if b["rows"] else 1e9
        for w in b["words"]:
            if w["row"] is None and w["top"] < first - 3 and w["column"] in ("date", "amount", "balance"):
                moves.append({"words": [w["id"]], "row": a["rows"][-1]["id"]})
    return moves
"""
TMB = """
def meaning(entries, printed):
    for i, e in enumerate(entries):
        if e["day"] == 0 and abs(e["balance"] - printed) < 0.005:
            return {"entry": i, "field": "balance"}
"""


@pytest.fixture
def fixes_off():
    with ExitStack() as stack:
        stack.enter_context(mock.patch.dict(generic.FIXES, dict.fromkeys(generic.FIXES, False)))
        for name in ("_give_back_amounts", "_leave_out_box", "_split_stacked", "fill_rounded"):
            stack.enter_context(mock.patch.object(generic, name, lambda *a, **k: None))
        stack.enter_context(mock.patch.object(verify, "_opening_after_first_rows", lambda st: False))
        yield


class Made:
    """A made-up statement (tests/hard_statement.py) as selffix.solve takes it."""

    def __init__(self, tmp_path, **how):
        self.pdf = pdfplumber.open(build(tmp_path / "s.pdf", **how))
        self.geos = [page_geometry(p, close=False) for p in self.pdf.pages]
        self.opt = ReaderOptions()

    def read(self, geos):
        return read_statement(self.pdf, "made up", self.opt, geometries=geos)

    def solve(self, *codes, **kw):
        self.asked = []
        answers = iter(codes)

        def ask(_system, _schema, messages):
            self.asked.append(copy.deepcopy(messages))
            code = next(answers, None)
            return None if code is None else json.dumps({"problem": "p", "code": code})
        return selffix.solve(self.geos, self.opt, self.read, ask, **kw)


def figures(st):
    return [(t.date, t.credit - t.debit, t.balance) for t in st.transactions]


REAL = [(d, a, b) for d, _, a, b, _ in entries()]


def test_the_instructions_give_no_hint_about_what_is_wrong():
    text = selffix.SYSTEM.lower()
    for hint in ("page break", "cut", "higher", "lower", "opening", "rounded", "forward", "first day", "next page"):
        assert hint not in text.replace("upper lower", "").replace(", lower,", ","), hint


def test_a_statement_that_reads_is_never_shown_to_claude(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False)
    assert made.solve(NEAREST).solved and not made.asked


def test_an_entry_cut_by_the_page_break_is_fixed_by_the_code(tmp_path, fixes_off):
    made = Made(tmp_path, cut=True)
    got = made.solve(JOIN)
    assert got.solved and figures(got.statement) == REAL and got.code == JOIN


def test_wrong_code_is_answered_with_what_is_still_off_and_tried_again(tmp_path, fixes_off):
    made = Made(tmp_path, cut=True)
    got = made.solve("def fix(pages):\n    return []", "import os", JOIN)
    assert got.solved and len(made.asked) == 3
    assert "0 moves made" in made.asked[1][-1]["content"]
    assert "none of the functions" in made.asked[2][-1]["content"]


def test_saved_code_reads_the_next_statement_without_claude(tmp_path, fixes_off):
    made = Made(tmp_path, cut=True)
    got = selffix.apply_code(JOIN, made.geos, made.opt, made.read)
    assert got.check.ok and figures(got.statement) == REAL


def test_claude_sees_no_name_number_or_figure(tmp_path, fixes_off):
    made = Made(tmp_path, cut=True)
    made.solve("def fix(pages):\n    return []", JOIN)
    for messages in made.asked:
        shown = " ".join(m["content"] for m in messages if m["role"] == "user")
        for secret in ("KANNAN", "SELVI", "VELAN", "PONNUSAMY", "NEFT", "661094252092", "1,500.24", "82,750.13", "510210099887766"):
            assert secret not in shown


def test_an_error_in_the_code_never_quotes_the_statement(tmp_path, fixes_off):
    made = Made(tmp_path, cut=True)
    made.solve("def fix(pages):\n    return {}[pages[0]['words'][1]['text']]", JOIN)
    assert "KeyError on line 2" in made.asked[1][-1]["content"]


def test_opening_balance_printed_after_the_first_entries(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False)
    real_read = made.read

    def read(geos):
        st = real_read(geos)
        st.printed_opening = st.transactions[2].balance
        return st
    made.read = read
    got = made.solve(TMB)
    assert got.solved
    # The figure must be a printed balance to the paisa: a point at any other entry explains nothing
    assert not made.solve("def meaning(entries, printed):\n    return {'entry': 5, 'field': 'balance'}", tries=1).solved


# ---------------------------------------------------------------- an edited statement stays off

def test_a_changed_figure_is_never_made_to_add_up(tmp_path, fixes_off):
    made = Made(tmp_path, cut=True)
    word = next(w for w in made.geos[0].words if w.text.startswith("12,000.33"))
    word.text = word.text.replace("12,", "11,")
    got = made.solve(JOIN, NEAREST, NEAREST, NEAREST, NEAREST)
    assert not got.solved and len(got.check.breaks) == 1


def test_moves_that_break_the_rules_are_refused(tmp_path, fixes_off):
    made = Made(tmp_path, cut=True)
    sheet = selffix.lay_out(made.geos, made.opt)
    money = next(i for i, w in sheet.info.items() if w["column"] == "amount" and w["row"] == 0)
    good, refused = selffix.check_moves(sheet, [
        {"words": [money], "row": 9}, {"words": [999999], "row": 1}, {"words": [money], "row": 999}, "x"])
    assert not good and sum(refused.values()) == 4


EXACT = """
def values(entries):
    out = []
    for i in range(1, len(entries)):
        need = entries[i]["balance"] - entries[i - 1]["balance"]
        out.append({"entry": i, "field": "credit" if need > 0 else "debit", "value": abs(need)})
    return out
"""


@pytest.mark.parametrize("decimals", [1, 0])
def test_exact_values_of_figures_printed_with_fewer_digits(tmp_path, fixes_off, decimals):
    made = Made(tmp_path, cut=False, decimals=decimals)
    got = made.solve(EXACT)
    assert got.solved and figures(got.statement)[1:] == REAL[1:]


def test_a_value_that_is_not_the_printed_figure_is_refused(tmp_path, fixes_off):
    """The way an edited statement could be "made" to add up: never, neither with whole paise nor without."""
    for decimals in (2, 1):
        made = Made(tmp_path, cut=False, decimals=decimals)
        word = next(w for w in made.geos[0].words if w.text.startswith("12,000.3"))
        word.text = word.text.replace("12,", "11,")
        got = made.solve(EXACT, tries=1)
        assert not got.solved and len(got.check.breaks) >= 1
        # Asked or not (an edited figure is mostly seen before that), the code itself is refused
        tried = selffix.apply_code(EXACT, made.geos, made.opt, made.read)
        assert not tried.check.ok and any("would not be printed" in why for why in tried.refused)


# ---------------------------------------------------------------- the locked process

@pytest.mark.parametrize("code", [
    "import os\ndef fix(pages):\n    return []",
    "def fix(pages):\n    return ().__class__",
    "def fix(pages):\n    return open('x').read()",
    "def fix(pages):\n    return __builtins__",
    "def fix(pages):\n    return eval('1')",
    "def fix(pages):\n    return '{0.x}'.format(pages)",
    "def fix(pages):\n    return (x for x in pages).gi_frame",
    "print('x')\ndef fix(pages):\n    return []",
    "def other(pages):\n    return []",
])
def test_code_that_reaches_outside_is_not_used(code):
    with pytest.raises(selffix.BadCode):
        selffix.run_code(code, "fix", [[]])


def test_code_that_never_ends_is_stopped(monkeypatch):
    monkeypatch.setattr(selffix, "RUN_SECONDS", 2)
    with pytest.raises(selffix.BadCode, match="more than 2 seconds"):
        selffix.run_code("def fix(pages):\n    while True:\n        pass", "fix", [[]])


def test_a_figure_touching_the_heading_is_shown(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False)
    first = next(w for w in made.geos[0].words if w.text.startswith("1,500.24"))
    heading = selffix.lay_out(made.geos, made.opt).pages[0].start_y
    first.top, first.bottom = heading - 2, heading + 6
    made.geos[0].lines = selffix.group_lines(made.geos[0].words)
    sheet = selffix.lay_out(made.geos, made.opt)
    assert [sheet.info[i]["text"] for i in selffix._loose_figures(sheet, {})] == [first.text]


def test_claude_is_not_asked_again_when_only_the_banks_own_numbers_are_off(tmp_path, fixes_off):
    made = Made(tmp_path, cut=True)
    word = next(w for w in made.geos[1].words if w.text.startswith("41,000.62"))
    word.text = word.text.replace("41,", "42,")
    got = made.solve(JOIN, NEAREST, NEAREST)
    assert len(got.check.breaks) == 1 and len(made.asked) == 1 and "own numbers" in got.tries[-1]["outcome"]


def test_a_fix_the_reader_chokes_on_is_a_failed_try_not_a_crash(tmp_path, fixes_off):
    made = Made(tmp_path, cut=True)
    real_read, calls = made.read, []

    def read(geos):
        calls.append(1)
        if len(calls) == 2:
            raise ArithmeticError("9,999.99")
        return real_read(geos)
    made.read = read
    got = made.solve(NEAREST, JOIN)
    assert got.solved and "could not be read any more" in got.tries[0]["outcome"] and "9,999" not in got.tries[0]["outcome"]


def test_a_problem_named_without_code_is_asked_for_once_more(tmp_path, fixes_off):
    made = Made(tmp_path, cut=True)
    assert made.solve("", JOIN).solved
    assert not made.solve("", "", JOIN).solved and len(made.asked) == 2


def test_only_a_whole_reading_may_be_used(tmp_path, fixes_off):
    made = Made(tmp_path, cut=True)
    assert made.solve(JOIN).usable
    half = JOIN.replace("return moves", "return moves[:3]")
    got = made.solve(half, tries=1)
    assert got.code and not got.solved and not got.usable


def test_the_wrong_entries_are_measured_together(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False, decimals=1)
    made.solve(EXACT)
    shown = made.asked[0][0]["content"]
    assert "read above what the balance needs" in shown and "read below what the balance needs" in shown


def test_only_words_without_a_digit_can_be_left_out(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    text = next(i for i, w in sheet.info.items() if w["text"] == "TRADERS")
    for column in ("amount", "balance", "date"):
        i = next(i for i, w in sheet.info.items() if w["column"] == column and w["row"] == 2)
        good, refused = selffix.check_moves(sheet, [{"words": [i], "row": None}])
        assert not good and refused
    good, _ = selffix.check_moves(sheet, [{"words": [text], "row": None}])
    assert good == [([text], None)]
    words = [w.text for w in selffix.make_moves(sheet, made.geos, good)[0].words]
    assert words.count("TRADERS") == sum(w.text == "TRADERS" for w in made.geos[0].words) - 1


@pytest.mark.parametrize("value, used", [(96.75, 1), (96.65, 1), (96.76, 0), (96.64, 0), (97.7, 0)])
def test_a_figure_exactly_halfway_may_be_printed_either_way(monkeypatch, value, used):
    from datetime import date
    from decimal import Decimal
    from types import SimpleNamespace
    t = SimpleNamespace(date=date(2026, 1, 1), debit=Decimal("96.7"), credit=Decimal(0), balance=Decimal(5), amount=Decimal("-96.7"))
    st = SimpleNamespace(transactions=[t], opening_balance=None, printed_total_debit=None, printed_total_credit=None)
    monkeypatch.setattr(selffix, "_printed_text", lambda *_: "96.7")
    assert selffix._use_values(st, [{"entry": 0, "field": "debit", "value": value}], [], {}) == used


@pytest.mark.parametrize("code", ['def fix(pages):\n    return [{"words": [12, 13], "row": pages[0]["rows"][0]["id"]}]',
                                  'def fix(pages):\n    return [{"words": [w["id"] for w in pages[0]["words"]], "row": 15}]'])
def test_code_that_names_the_words_it_was_shown_is_no_rule(code):
    with pytest.raises(selffix.BadCode, match="by its number"):
        selffix.check_code(code, "fix")


def test_an_entry_after_a_thrown_away_row_is_not_blamed(tmp_path, fixes_off):
    made = Made(tmp_path, cut=True)
    made.solve(JOIN)
    shown = made.asked[0][0]["content"]
    if "threw this row away" in shown:
        assert "cannot be checked, because row" in shown


def test_a_thrown_away_row_says_what_could_not_be_read(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    row = [i for i, w in sheet.info.items() if w["row"] == 3 and w["column"] == "date"]
    for i in row:
        sheet.info[i]["is_date"] = False  # as for a date printed in pieces
    said = selffix._thrown(sheet, 3, {})
    assert "no whole date could be read" in said and f"which holds w{row[0]}" in said and "amount" not in said


# ---------------------------------------------------------------- cells: any way of printing a date or a figure

@pytest.mark.parametrize("texts, value, money, good", [
    (["1,234.50"], 1234.5, True, True), (["1,23", "4.50"], 1234.5, True, True), (["1,234.50Dr"], 1234.5, True, True),
    (["1,234.50"], 1234.6, True, False), (["1,234.50"], 234.5, True, False), (["10.00", "20.00"], 10, True, False),
    (["UPI/REF991,234.50"], 1234.5, False, True), (["UPI/991234"], 1234, False, False), (["1,234.50"], "1234.5", True, False)])
def test_a_figure_counts_only_when_its_words_print_it(texts, value, money, good):
    assert selffix._prints_figure(texts, value, money) is good


@pytest.mark.parametrize("texts, value, good", [
    (["31", "Jul", "2026"], "2026-07-31", True), (["31/07"], "2026-07-31", True), (["31/07"], "2019-07-31", False),
    (["31-07-26"], "2026-07-31", True), (["31072026"], "2026-07-31", True), (["31-07-26"], "2025-07-31", False),
    (["30/07"], "2026-07-31", False), (["31/08"], "2026-07-31", False), (["Jul"], "2026-07-31", False), (["31/07"], 5, False)])
def test_a_date_counts_only_when_its_words_print_it(texts, value, good):
    assert (selffix._prints_date(texts, value, {2026}) is not None) is good


READ_YEAR = """
def cells(pages):
    return [{"row": None, "page": p["page"], "top": w["top"],
             "date": {"words": [w["id"]], "value": "%s-" + w["text"][3:5] + "-" + w["text"][0:2]}}
            for p in pages for w in p["words"] if w["column"] == "date" and len(w["text"]) == 5]
"""


def test_a_date_the_reader_cannot_read_is_read_by_the_code(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    from analyser.readers.parse import parse_date
    row, words = next((r, w) for r in range(2, 9) if len(w := [
        i for i, x in sheet.info.items() if x["row"] == r and x["column"] == "date"]) == 1)
    day = parse_date(sheet.info[words[0]]["text"])
    sheet.words[words[0]][1].text = day.strftime("%d/%m")
    assert not made.solve("def cells(pages):\n    return []", tries=1).solved
    got = made.solve(READ_YEAR % day.year)
    assert got.solved and figures(got.statement) == REAL, row


def test_cells_cannot_make_a_statement_add_up(tmp_path, fixes_off):
    """A figure that is not printed, a debit as a credit, a text's number in place of the amount: all refused."""
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    w = next(w for w in sheet.info.values() if w["column"] in ("debit", "credit", "amount") and w["row"] == 3 and w["value"])
    text = next(x for x in sheet.info.values() if x["column"] == "description" and x["row"] == 3)
    text["text"] = "REF/5,000.00"
    name = w["column"]
    for ask in ({"words": [w["id"]], "value": w["value"] + 1}, {"words": [text["id"]], "value": 5000}):
        good, refused = selffix.check_cells(sheet, [{"row": 3, name: ask}])
        assert not good and refused
    good, _ = selffix.check_cells(sheet, [{"row": 3, name: {"words": [w["id"]], "value": w["value"]}},
                                          {"row": 4, name: {"words": [w["id"]], "value": w["value"]}}])
    assert len(good) == 1  # one printed figure, one entry
    if name != "amount":
        other = "credit" if name == "debit" else "debit"
        assert not selffix.check_cells(sheet, [{"row": 3, other: {"words": [w["id"]], "value": w["value"]}}])[0]


def test_one_entry_off_is_never_usable():
    from types import SimpleNamespace
    off = SimpleNamespace(ok=False, breaks=[1])
    assert not selffix.Result(None, off, code="x", only_own_numbers=True).usable


# ---------------------------------------------------------------- what is sent: the first page, the format, one broken record

def _row_words(sheet, row, column):
    return [i for i, w in sheet.info.items() if w["row"] == row and w["column"] == column]


def test_a_whole_date_in_a_thrown_away_row_is_not_called_unreadable(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    assert any(sheet.info[i]["is_date"] for i in _row_words(sheet, 3, "date"))
    assert "no whole date" not in selffix._thrown(sheet, 3, {})


def test_other_words_beside_a_whole_date_are_named(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    extra = next(i for i, w in sheet.info.items() if w["row"] == 3 and w["column"] == "description")
    sheet.info[extra]["column"] = "date"
    said = selffix._thrown(sheet, 3, {})
    assert "no whole date" not in said and "besides its date" in said and f"w{extra}" in said


def test_the_dated_line_is_the_one_with_a_date(tmp_path, fixes_off):
    """A heading printed again just above an entry has words in the date column too."""
    from types import SimpleNamespace as NS
    col = NS(field="date")
    info = NS(table=NS(column_of=lambda w: col))
    row = NS(lines=[NS(top=10.0, words=[NS(text="DATE(VALUE")]), NS(top=36.0, words=[NS(text="02-Sep-25")])])
    assert selffix._dated_top(info, row) == 36.0
    row.lines[1].words[0].text = "02"  # a date in pieces: the first line, as before
    assert selffix._dated_top(info, row) == 10.0


def test_a_figure_under_the_wrong_heading_is_found_in_its_own_row(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False)
    st = made.read(copy.deepcopy(made.geos))
    sheet = selffix.lay_out(made.geos, made.opt)
    i = next(k for k in range(2, len(st.transactions)) if st.transactions[k].debit or st.transactions[k].credit)
    t = st.transactions[i]
    need = t.balance - st.transactions[i - 1].balance
    row = selffix._row_of_entry(sheet, sheet.pages, t)
    word = next(k for k in _row_words(sheet, row, "amount") if abs(sheet.info[k]["value"]) == float(abs(need)))
    sheet.info[word]["column"] = "cheque_no"
    assert [w["id"] for w in selffix._needed(sheet, t, need, row)] == [word]
    assert "cheque_no column" in selffix._facts(sheet, st, i, True, row)


def test_a_long_row_is_cut_short(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    p = sheet.rows[1][0]
    for w in sheet.data[p]["words"]:
        if w["row"] is not None:
            w["row"] = 1  # as when the bank prints a date only once a day
    shown = "\n".join(selffix._show_rows(sheet, [1], {}, edges=False))
    assert "more printed lines of row 1" in shown
    assert sum(" row 1" in line and line.startswith("  y ") for line in shown.splitlines()) <= selffix.ROW_LINES


def test_the_first_page_comes_first_then_right_records_then_the_broken_one(tmp_path, fixes_off):
    made = Made(tmp_path, cut=True)
    made.solve(JOIN)
    shown = made.asked[0][0]["content"]
    places = [shown.index(s) for s in ("How the table starts on the first page", "which our reader got right", "The record that is wrong")]
    assert places == sorted(places)


def test_after_a_failed_try_the_next_broken_record_is_sent(tmp_path, fixes_off):
    made = Made(tmp_path, cut=True)
    nothing = "def fix(pages):\n    return []"
    made.solve(nothing, nothing, tries=3)
    first, second = (re.search(r"The record that is wrong[^\n]*row (\d+)", asked[-1]["content"]).group(1) for asked in made.asked[:2])
    assert first != second


def test_only_the_first_message_and_the_last_try_are_sent_again(tmp_path, fixes_off):
    made = Made(tmp_path, cut=True)
    nothing = "def fix(pages):\n    return []"
    made.solve(*[nothing] * 4, tries=4)
    assert [len(asked) for asked in made.asked] == [1, 3, 3, 3]
    assert made.asked[3][0] == made.asked[0][0]


def test_three_hundred_broken_entries_do_not_make_the_message_longer(tmp_path, fixes_off):
    """One broken record is sent, however many are broken: the code then runs on all of them."""
    made = Made(tmp_path, cut=False)
    st = made.read(copy.deepcopy(made.geos))
    sheet = selffix.lay_out(made.geos, made.opt)
    from types import SimpleNamespace as NS

    def shown(broken):
        check = NS(breaks=[NS(index=i, page_no=st.transactions[i].page_no) for i in broken])
        text = selffix.show_problem(sheet, st, check, sheet.pages, {})
        return text, text.count("(its dated line)")
    one, rows_one = shown([5])
    many, rows_many = shown(range(5, len(st.transactions)))
    assert rows_many <= rows_one <= 8 and len(many) < len(one) * 1.3


# ---------------------------------------------------------------- the words of a description are sent as one piece

def _line(sheet, row, **change):
    """The printed lines of one row, after changing some words' entries: change = {id: {...}}."""
    for i, new in change.get("words", {}).items():
        sheet.info[i].update(new)
    return "\n".join(selffix._show_rows(sheet, [row], change.get("moved", {}), edges=False))


def test_the_words_of_a_description_are_one_piece(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    a, b = _row_words(sheet, 2, "description")[:2]
    shown = _line(sheet, 2)
    assert f"w{a}-w{b} description" in shown and f"w{b} description" not in shown.replace(f"-w{b}", "")
    assert "TRADERS" not in shown and "VELAN" not in shown
    for column in ("date", "amount", "balance"):  # each of these stays on its own
        assert all(f"w{i} {column}" in shown for i in _row_words(sheet, 2, column))


def test_a_figure_a_gap_or_a_moved_word_is_not_swallowed_by_a_description(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False)
    for case in ("figure", "gap", "moved"):
        sheet = selffix.lay_out(made.geos, made.opt)
        a, b = _row_words(sheet, 2, "description")[:2]
        change = {"figure": {"words": {b: {"text": "1,234.50"}}}, "moved": {"moved": {b: 3}},
                  "gap": {"words": {b: {"x0": sheet.info[a]["x1"] + 40, "x1": sheet.info[a]["x1"] + 70}}}}[case]
        shown = _line(sheet, 2, **change)
        assert f"w{a} description" in shown and f"; w{b} description" in shown, case


def test_a_rounding_gap_is_never_called_the_statements_own_number(tmp_path, fixes_off):
    """137.35 printed as 137.4: a fix that leaves the exact halves out must be asked again, not ended."""
    made = Made(tmp_path, cut=False, decimals=1)
    most = EXACT.replace("range(1, len(entries))", "range(1, len(entries) - 1)")
    got = made.solve(most, EXACT)
    first = got.tries[0]["outcome"]
    assert first.startswith(("1 off", "0 off")), first
    assert "own numbers" not in first and got.solved


def test_harmless_text_methods_are_allowed():
    selffix.check_code("def cells(pages):\n    return [str(len(pages)).zfill(2)] and []", "cells")


# ---------------------------------------------------------------- amounts printed under the wrong heading

def _two_columns(tmp_path):
    """A statement whose table has a debit and a credit column, every figure under "credit": debits end at x 420,
    credits at x 480."""
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    st = made.read(copy.deepcopy(made.geos))
    from types import SimpleNamespace as NS
    asked = []
    for t in st.transactions:
        row = selffix._row_of_entry(sheet, sheet.pages, t)
        i = _row_words(sheet, row, "amount")[0]
        x = 420.0 if t.debit else 480.0
        sheet.info[i].update(column="credit", x0=x - 40, x1=x)
        if t.debit:
            asked.append({"row": row, "debit": {"words": [i], "value": float(t.debit)}})
    for info in sheet.pages:
        info.table = NS(columns=[NS(field="debit"), NS(field="credit"), NS(field="balance")])
    return sheet, asked


def test_debits_printed_under_credit_are_read_as_debits_by_their_place(tmp_path, fixes_off):
    sheet, asked = _two_columns(tmp_path)
    good, refused = selffix.check_cells(sheet, asked)
    assert len(good) == len(asked) >= 3 and not refused


def test_one_credit_is_never_made_a_debit_on_its_own(tmp_path, fixes_off):
    """What would make an edited statement add up: the figures at one place must all go the same way."""
    sheet, asked = _two_columns(tmp_path)
    good, refused = selffix.check_cells(sheet, asked[:-1])
    assert not good and any("same place" in why for why in refused)
    row = next(w["row"] for w in sheet.info.values() if w["column"] == "credit" and w["x1"] == 480.0)
    i = _row_words(sheet, row, "credit")[0]
    good, refused = selffix.check_cells(sheet, asked + [{"row": row, "debit": {"words": [i], "value": sheet.info[i]["value"]}}])
    assert not good or refused


# ---------------------------------------------------------------- what is measured over the whole statement

def test_a_distance_seen_only_a_few_times_is_not_given(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    assert " balance " in selffix._column_heights(sheet)
    few = [i for i, w in sheet.info.items() if w["column"] == "balance" and w["row"] is not None][selffix.ENOUGH - 1:]
    for i in few:
        sheet.info[i]["row"] = None
    assert " balance " not in selffix._column_heights(sheet)


def test_balances_that_share_a_row_or_have_none_are_counted(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    assert selffix._balance_count(sheet) == ""
    balances = [i for i, w in sheet.info.items() if w["column"] == "balance" and w["row"] is not None]
    sheet.info[balances[1]]["row"], sheet.info[balances[2]]["row"] = sheet.info[balances[0]]["row"], None
    said = selffix._balance_count(sheet)
    assert "2 share a row" in said and "1 are in no row" in said


def test_balances_printed_off_their_row_are_measured(tmp_path, fixes_off):
    """Each balance a whole row higher: which printed balance goes with which amount is plain from the figures."""
    made = Made(tmp_path, cut=False)
    st = made.read(copy.deepcopy(made.geos))
    sheet = selffix.lay_out(made.geos, made.opt)
    row_of = [selffix._row_of_entry(sheet, sheet.pages, t) for t in st.transactions]
    for w in sheet.info.values():
        if w["column"] == "balance":
            w["top"] -= 9.0
            w["row"] = w["row"] - 1 if w["row"] else None
    said = selffix._balance_places(sheet, st.transactions, list(range(1, len(st.transactions))), row_of)
    assert re.search(r"printed -\d+\.\d below", said)


# ---------------------------------------------------------------- each try goes on from the best version

HALF = JOIN.replace("return moves", "return moves[:3]")


def test_a_worse_try_is_followed_by_what_the_best_version_left(tmp_path, fixes_off):
    made = Made(tmp_path, cut=True)
    got = made.solve(HALF, "def fix(pages):\n    return []", JOIN)
    assert got.solved and got.tries[1]["outcome"]
    said = made.asked[2][-1]["content"]
    assert "Go on from that earlier version" in said and "moves[:3]" in said
    left = re.search(r"which left (\d+) entries off", said).group(1)
    assert f"\n{left} of " in said  # the facts are those of the best version


def test_after_a_crash_the_best_version_is_given_again(tmp_path, fixes_off):
    made = Made(tmp_path, cut=True)
    made.solve(HALF, "def fix(pages):\n    return {}['x']", JOIN)
    said = made.asked[2][-1]["content"]
    assert "KeyError" in said and "moves[:3]" in said


def test_an_empty_cell_in_an_answer_is_no_mistake(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    assert selffix.check_cells(sheet, [{"row": 1, "amount": {"words": [], "value": None}}]) == ([], {})


def test_two_figures_in_the_balance_cell_are_named(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False)
    st = made.read(copy.deepcopy(made.geos))
    sheet = selffix.lay_out(made.geos, made.opt)
    row = selffix._row_of_entry(sheet, sheet.pages, st.transactions[2])
    a, b = _row_words(sheet, row, "amount")[0], _row_words(sheet, row, "balance")[0]
    sheet.info[a]["column"], st.transactions[2].balance = "balance", None
    said = selffix._facts(sheet, st, 2, True, row)
    assert "2 figures" in said and f"w{a}" in said and f"w{b}" in said


def test_entries_above_the_start_of_the_table_are_shown(tmp_path, fixes_off, monkeypatch):
    """The heading printed again in the middle of a page: our reader starts there, and what is above it was never seen."""
    made = Made(tmp_path, cut=False)
    real = selffix._pages

    def pages(geos, opt):
        out = real(geos, opt)
        info = out[1]
        cut = info.rows[3].top - 1
        info.rows, info.start_y = info.rows[3:], cut
        return out
    before = len(selffix.lay_out(made.geos, made.opt).data[1]["words"])
    monkeypatch.setattr(selffix, "_pages", pages)
    sheet = selffix.lay_out(made.geos, made.opt)
    assert len(sheet.data[1]["words"]) >= before
    assert "above the line where the reader starts" in selffix._above_start(sheet, {}) and "page 2" in selffix._above_start(sheet, {})
    # Only where entries are printed there: a page's own head (name, address, period) is not
    assert not [w for w in sheet.data[0]["words"] if w["bottom"] <= sheet.pages[0].start_y]


def test_balances_off_their_row_are_only_blamed_when_they_explain_most(tmp_path, fixes_off):
    """A fresh test, 24 Dec 2026: half the amounts were printed lower, and 163 of 438 entries fitted "the balance is
    in the row above" by chance. Claude was sent the wrong way."""
    made = Made(tmp_path, cut=False)
    st = made.read(copy.deepcopy(made.geos))
    sheet = selffix.lay_out(made.geos, made.opt)
    row_of = [selffix._row_of_entry(sheet, sheet.pages, t) for t in st.transactions]
    for w in sheet.info.values():
        if w["column"] == "balance":
            w["row"] = w["row"] - 1 if w["row"] else None
    broken = list(range(1, len(st.transactions)))
    assert selffix._balance_places(sheet, st.transactions, broken, row_of)
    assert selffix._balance_places(sheet, st.transactions, broken * 3, row_of[:1] + row_of[1:]) != ""
    few = [t if n < 6 else type(t)(**{**vars(t), "debit": t.debit + 1}) for n, t in enumerate(st.transactions)]
    assert selffix._balance_places(sheet, few, broken, row_of) == ""


def test_no_balance_read_is_not_called_every_balance_follows(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False)
    st = made.read(copy.deepcopy(made.geos))
    sheet = selffix.lay_out(made.geos, made.opt)
    assert "Every balance follows" in selffix.show_unused(sheet, {}, st)
    for t in st.transactions:
        t.balance = None
    said = selffix.show_unused(sheet, {}, st)
    assert "Every balance follows" not in said and "No balance was read" in said


def test_a_statement_whose_own_numbers_are_off_never_reaches_claude(tmp_path, fixes_off):
    """1,000 less 100 printed as anything but 900 is SUSPICIOUS: nobody is asked to explain it away."""
    made = Made(tmp_path, cut=False)
    word = next(w for w in made.geos[0].words if w.text.startswith("12,000.33"))
    word.text = word.text.replace("12,", "11,")
    got = made.solve(NEAREST, JOIN, EXACT)
    assert made.asked == [] and got.only_own_numbers and not got.usable and len(got.check.breaks) == 1


# ---------------------------------------------------------------- facts that were wrong or missing in the fresh test, 24 Dec 2026

def test_a_date_printed_in_pieces_is_a_whole_date(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    words = _row_words(sheet, 3, "description")[:2] + _row_words(sheet, 3, "date")
    for i, text, x in zip(words, ("05", "Nov", "2026"), (10.0, 20.0, 30.0), strict=True):
        sheet.info[i].update(column="date", text=text, is_date=False, top=100.0, x0=x)
    assert "no whole date" not in selffix._thrown(sheet, 3, {})


def test_words_without_a_figure_in_an_amount_cell_are_named(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    i = _row_words(sheet, 3, "description")[0]
    sheet.info[i].update(column="amount", value=None, text="Credits", top=sheet.info[i]["top"] + 9)
    said = selffix._thrown(sheet, 3, {})
    assert "besides its figure, its amount cell holds" in said and f"w{i}" in said and "Credits" not in said


def test_digits_after_the_point_are_given_when_columns_differ(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False, decimals=0)
    assert "amount 0" in selffix._decimals(selffix.lay_out(made.geos, made.opt))
    made = Made(tmp_path, cut=False)
    assert selffix._decimals(selffix.lay_out(made.geos, made.opt)) == ""


def test_figures_outside_every_column_are_counted(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    assert selffix._outside(sheet) == ""
    for w in sheet.info.values():
        if w["column"] == "balance":
            w.update(column="outside", value=None)
    assert "outside" in selffix._outside(sheet) and "x" in selffix._outside(sheet)


def test_tries_go_on_while_each_one_is_better(tmp_path, fixes_off):
    made = Made(tmp_path, cut=True)
    nothing = "def fix(pages):\n    return []"
    made.solve(*[nothing] * 9)
    assert len(made.asked) == 2 * selffix.TRIES  # three, and the fresh start's three
    made.solve(nothing, nothing, HALF, JOIN)
    assert len(made.asked) == selffix.TRIES + 1


def test_a_broken_entry_that_cannot_be_found_is_no_crash(tmp_path, fixes_off, monkeypatch):
    made = Made(tmp_path, cut=True)
    monkeypatch.setattr(selffix, "_row_of_entry", lambda *_: None)
    got = made.solve(JOIN)
    assert not got.usable


def test_a_date_cut_over_two_lines_is_a_whole_date(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    date, extra = _row_words(sheet, 3, "date")[0], _row_words(sheet, 3, "description")[0]
    sheet.info[date].update(text="05-Nov-", is_date=False)
    sheet.info[extra].update(column="date", text="2026", is_date=False, top=sheet.info[date]["top"] + 9, x0=sheet.info[date]["x0"])
    assert "no whole date" not in selffix._thrown(sheet, 3, {})


def test_words_under_an_empty_amount_cell_are_named(tmp_path, fixes_off):
    """An entry has a debit or a credit: the other cell is empty, and words there are as much in the way."""
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    i = _row_words(sheet, 3, "description")[0]
    sheet.info[i].update(column="credit", value=None, text="Credits", top=sheet.rows[3][1] + 9)
    assert f"its credit cell holds w{i}" in selffix._thrown(sheet, 3, {})


def test_reading_the_balances_is_progress_even_when_entries_are_then_off(tmp_path, fixes_off):
    """With no balance read nothing can be checked: that is not "0 entries off"."""
    made = Made(tmp_path, cut=False)
    st = made.read(copy.deepcopy(made.geos))
    blind = copy.deepcopy(st)
    for t in blind.transactions:
        t.balance = None
    st.transactions[2].debit += 1
    seen, none = (selffix.Applied(s, selffix.verify(s)) for s in (st, blind))
    assert none.off == len(blind.transactions) and 0 < seen.off < none.off
    assert selffix._better(seen, none) and not selffix._better(none, seen)


# ---------------------------------------------------------------- facts about what the reader threw away or never read

def test_the_figure_a_thrown_away_row_needs_is_pointed_at(tmp_path, fixes_off):
    """Its balance and the one before it are printed: which of its figures goes between them is arithmetic, not a guess."""
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    amount = _row_words(sheet, 3, "amount")[0]
    assert f"w{amount}" in selffix._thrown_needs(sheet, 3, 1)
    text = sheet.info[amount]["text"]
    sheet.info[amount].update(text="UPI/12345" + text, value=None)
    said = selffix._thrown_needs(sheet, 3, 1)
    assert "at the end of" in said and f"w{amount}" in said and text not in said  # where, never how much
    sheet.info[amount].update(text="7.77", value=7.77)
    assert "not printed" in selffix._thrown_needs(sheet, 3, 1)


def test_an_amount_stuck_to_a_reference_can_be_read(tmp_path, fixes_off):
    good = selffix._prints_figure
    assert good(["UPI/4500012345.67"], 12345.67, True) and good(["UPI/45000", "12345.67"], 12345.67, True)
    assert not good(["4500012345.67"], 12345.67, True)  # a plain figure is that figure
    assert not good(["UPI/12345.67"], 2345.67, True)  # one digit left out is no reference number
    assert not good(["UPI/4500012345.67"], 12345.68, True)


def test_a_page_without_a_row_is_shown(tmp_path, fixes_off, monkeypatch):
    """The fresh test, 24 Dec 2026: a page printed a little to the side had no row, and Claude never saw it."""
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    assert selffix._pages_without_rows(sheet) == []
    for w in sheet.data[1]["words"]:
        w["row"] = None
        if w["column"] == "date":
            w["column"] = "other"
    sheet.data[1]["rows"] = []
    said = "\n".join(selffix._pages_without_rows(sheet))
    assert "page 2" in said.lower() and "no row" in said and "date" in said
    assert "xxx" in said or "99" in said  # its lines, hidden
    for i, w in sheet.info.items():
        if sheet.words[i][0] == 1 and w["column"] == "description" and len(w["text"]) > 3 and w["text"].isalpha():
            assert w["text"] not in said


def test_balances_without_a_date_of_their_own_are_counted(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    assert selffix._dates_missing(sheet) == ""
    dates = [i for i, w in sheet.info.items() if w["column"] == "date" and w["is_date"]]
    for i in dates[2:]:
        sheet.info[i].update(text="", is_date=False, column="description")
    said = selffix._dates_missing(sheet)
    assert "have no date printed beside them" in said and str(len(dates) - 2) in said


def test_a_date_a_little_off_its_line_is_still_its_date(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    for w in sheet.info.values():
        if w["column"] == "date":
            w["top"] += 4
    assert selffix._dates_missing(sheet) == ""


def test_where_figures_end_is_given_when_some_are_outside_the_table(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    assert selffix._right_edges(sheet, {}) == ""
    for w in sheet.info.values():
        if w["column"] == "balance" and w["value"] is not None:
            w.update(column="outside", value=None)
    said = selffix._right_edges(sheet, {})
    assert "outside" in said and "amount" in said and re.search(r"x\d+ \(\d+, outside", said)
    assert selffix._outside(sheet, {i: 0 for i in sheet.info}) == ""  # placed by the fix: no longer news


def test_dates_in_pieces_at_different_heights_are_counted(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    assert selffix._date_pieces(sheet) == ""
    for r in range(1, 6):
        date, text = _row_words(sheet, r, "date")[0], _row_words(sheet, r, "description")
        b = sheet.info[date]
        for i, t, x, up in zip([date, *text[:2]], ("05", "Nov", "2026"), (0, 15, 35), (0, 2, -1), strict=False):
            sheet.info[i].update(column="date", text=t, is_date=False, top=b["top"] + up, x0=b["x0"] + x)
        for i, w in sheet.info.items():
            if w["row"] == r:
                w["row"] = None
    said = selffix._date_pieces(sheet)
    assert "pieces" in said and "points apart" in said


def test_claude_is_told_not_to_use_numbers_of_rows():
    assert "Never write the number of a word, row, page or entry" in selffix.SYSTEM


# ---------------------------------------------------------------- what counts as better, and what is said when little was read

def test_finding_missing_entries_is_better_even_with_more_of_them_off(tmp_path, fixes_off):
    """The fresh test, 24 Dec 2026: 93 entries with 2 off became 195 with 18 off, and was called worse."""
    made = Made(tmp_path, cut=False)
    whole = made.read(copy.deepcopy(made.geos))
    part = copy.deepcopy(whole)
    del part.transactions[4:20]
    whole.transactions[8].debit += 1
    whole.transactions[12].debit += 1
    more, few = (selffix.Applied(s, selffix.verify(s)) for s in (whole, part))
    assert more.off > few.off and selffix._better(more, few) and not selffix._better(few, more)


def test_an_entry_the_code_added_can_be_shown(tmp_path, fixes_off, monkeypatch):
    made = Made(tmp_path, cut=False)
    st = made.read(copy.deepcopy(made.geos))
    st.transactions[3].debit += 1
    sheet = selffix.lay_out(made.geos, made.opt)
    monkeypatch.setattr(selffix, "_row_of_entry", lambda *_: None)
    said = selffix.show_problem(sheet, st, selffix.verify(st), sheet.pages, {1: None}, set())
    assert "entry your code added" in said and "\n  y " in said


def test_one_row_of_each_kind_is_shown_when_no_balance_was_read(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False)
    st = made.read(copy.deepcopy(made.geos))
    for t in st.transactions:
        t.balance = None
    sheet = selffix.lay_out(made.geos, made.opt)
    for w in sheet.info.values():
        if w["column"] == "balance" and w["value"] is not None:
            w.update(column="outside", value=None)
        elif w["column"] == "amount" and w["value"] is not None and w["row"] is not None and w["row"] >= 6 and w["row"] % 2:
            w["column"] = "balance"
    said = selffix.show_unused(sheet, {}, st)
    assert "Rows by the columns their figures were read into" in said
    assert "row 0 (its dated line)" in said and "row 7 (its dated line)" in said


def test_no_code_is_not_taken_for_an_answer_while_rows_are_thrown_away(tmp_path, fixes_off):
    made = Made(tmp_path, cut=True)
    made.solve("", JOIN)
    st = made.read(copy.deepcopy(made.geos))
    sheet = selffix.lay_out(made.geos, made.opt)
    thrown = selffix._thrown_rows(sheet, sheet.pages, st)
    assert bool(thrown) == ("rows away" in made.asked[1][-1]["content"])


def test_claude_is_told_how_to_leave_a_figure_out():
    assert "a page total" in selffix.SYSTEM


def test_a_value_date_is_not_taken_for_the_date_above_when_they_differ(tmp_path, fixes_off):
    """The fresh test, 24 Dec 2026: 2 of 713 dates a day late, and every balance followed. Balances cannot see a date."""
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    own = _row_words(sheet, 3, "date")[0]
    other = _row_words(sheet, 3, "description")[0]
    above = parse_date(sheet.info[_row_words(sheet, 2, "date")[0]]["text"])
    sheet.info[own].update(text="", is_date=False, column="description")
    late = above + timedelta(days=1)
    sheet.info[other].update(text=late.strftime("%d/%m/%Y"), column="value_date")
    asked = [{"row": 3, "date": {"words": [other], "value": late.isoformat()}}]
    good, refused = selffix.check_cells(sheet, asked)
    assert not good and "value date" in next(iter(refused))
    # Where nearly all agree with the date above, the bank prints a date once a day, and the odd one is the date above
    rest = [{"row": r, "date": {"words": [_row_words(sheet, r, "description")[0]], "value": ""}} for r in range(4, 16)]
    for e in rest:
        i = e["date"]["words"][0]
        for k in _row_words(sheet, e["row"], "date"):
            sheet.info[k].update(text="", is_date=False, column="description")
        sheet.info[i].update(text=above.strftime("%d/%m/%Y"), column="value_date")
        e["date"]["value"] = above.isoformat()
    good, refused = selffix.check_cells(sheet, asked + rest)
    assert not refused and {c.text for c in good} == {above.isoformat()}
    sheet.info[other]["text"] = above.strftime("%d/%m/%Y")
    good, refused = selffix.check_cells(sheet, [{"row": 3, "date": {"words": [other], "value": above.isoformat()}}])
    assert len(good) == 1 and not refused


def test_a_new_entrys_cell_holds_only_what_the_code_reads_there(tmp_path, fixes_off):
    """The fresh test, 24 Dec 2026: a branch name beside the balance of an entry the code added spoiled 18 of 102."""
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    b, text = _row_words(sheet, 3, "balance")[0], _row_words(sheet, 3, "description")[0]
    figure = _row_words(sheet, 3, "amount")[0]
    p, top = sheet.words[b][0], sheet.info[b]["top"]
    for i in (b, text, figure):
        sheet.info[i]["row"] = None
    sheet.info[text]["column"] = "balance"
    cell = selffix.Cell(p, top, None, "balance", "1.00", [b])
    left = selffix.make_moves(sheet, made.geos, [], [cell])[p].words
    place = lambda i: (round(sheet.words[i][1].x0, 2), round(sheet.words[i][1].top, 2))
    at = {(round(w.x0, 2), round(w.top, 2)) for w in left}
    assert place(text) not in at and place(b) not in at
    assert place(figure) in at  # a printed figure is never dropped unread


def test_words_read_into_a_new_entry_are_not_said_to_be_left_out(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    i = _row_words(sheet, 3, "balance")[0]
    said = selffix._show_line(sheet, [sheet.info[i]], {i: selffix.NEW_ENTRY})
    assert "new entry" in said and "left it out" not in said


def test_reading_the_debit_empties_the_credit_cell(tmp_path, fixes_off):
    """The fresh test, 24 Dec 2026: a page total prints a debit and a credit under the last entry, which has one of them."""
    got = selffix._replaced([selffix.Cell(0, 1.0, 5, "debit", "1.00", [1]), selffix.Cell(0, 1.0, None, "credit", "1.00", [2])])
    assert got == {(5, "debit"), (5, "credit")}


def test_a_heading_repeated_on_a_page_does_not_hide_the_entries_above_it(tmp_path, fixes_off):
    """The fresh test, 24 Dec 2026: Claude read all 232 entries above IOB's repeated headings, and our reader, which starts
    below a heading, never looked at them."""
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    page, rows = sheet.data[1], [r for r, (p, _) in enumerate(sheet.rows) if p == 1]

    head = [w for w in page["words"] if w["row"] == rows[1] and not any(c.isdigit() for c in w["text"])][:1]
    copies = [w for w in page["words"] if w["row"] == rows[3] and w["column"] == head[0]["column"] and not any(c.isdigit() for c in w["text"])][:1]
    page["start"] = head[0]["bottom"]
    copies[0].update(text=head[0]["text"], x0=head[0]["x0"])

    cell = selffix.Cell(1, sheet.rows[rows[0]][1], None, "date", "2026-01-01", [])
    left = selffix.make_moves(sheet, made.geos, [], [cell])[1].words
    at = {(w.text, round(w.top, 1)) for w in left}
    for w in (head[0], copies[0]):
        assert (sheet.words[w["id"]][1].text, round(sheet.words[w["id"]][1].top, 1)) not in at



def test_a_date_read_into_later_entries_stays_with_its_own(tmp_path, fixes_off):
    """The fresh test, 24 Dec 2026: TMB prints a date once a day. Copying it down took it away from the first entry of the day."""
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    date = _row_words(sheet, 3, "date")[0]
    p, w = sheet.words[date]
    later = selffix.Cell(p, w.top + 60, None, "date", "2026-01-01", [date])
    own = selffix.Cell(p, w.top, 3, "date", "2026-01-01", [date])
    there = lambda cells: any(x.text == w.text and abs(x.top - w.top) < 0.1 for x in selffix.make_moves(sheet, made.geos, [], cells)[p].words)
    assert there([later]) and not there([own, later])


def test_what_the_code_got_wrong_is_never_blamed_on_the_statement(tmp_path, fixes_off):
    """The fresh test, 24 Dec 2026: 2 of 195 entries off after Claude's code read them, and a good statement was said to have
    numbers of its own that do not add up."""
    made = Made(tmp_path, cut=False)
    st = made.read(copy.deepcopy(made.geos))
    st.transactions[5].debit += 1
    sheet = selffix.lay_out(made.geos, made.opt)
    t = st.transactions[5]
    now = selffix.Applied(st, selffix.verify(st), pages=sheet.pages)
    assert not selffix._of_the_code(sheet, now, {})
    now.cells = [selffix.Cell(t.page_no - 1, t.row_top, None, "debit", "1.00", [1])]
    assert selffix._of_the_code(sheet, now, {})


def test_a_balance_outside_the_table_takes_the_place_of_an_amount_read_as_balance(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    amount, balance = _row_words(sheet, 3, "amount")[0], _row_words(sheet, 3, "balance")[0]
    value, total = sheet.info[amount]["value"], sheet.info[balance]["value"]
    sheet.info[amount]["column"] = "balance"
    sheet.info[balance].update(column="outside", value=None)
    alone = {"row": 3, "balance": {"words": [balance], "value": total}}
    good, refused = selffix.check_cells(sheet, [alone])
    assert not good and "figure of its own" in next(iter(refused))
    good, refused = selffix.check_cells(sheet, [{**alone, "debit": {"words": [amount], "value": abs(value)}}])
    assert len(good) == 2 and not refused


def test_no_row_counts_as_thrown_away_when_all_were_read(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False)
    st = made.read(copy.deepcopy(made.geos))
    sheet = selffix.lay_out(made.geos, made.opt)
    assert selffix._thrown_rows(sheet, sheet.pages, st) == 0  # entries whose text starts above their dated line too
    del st.transactions[4:6]
    assert selffix._thrown_rows(sheet, sheet.pages, st) == 2


def test_a_line_left_unread_does_not_undo_a_big_step(tmp_path, fixes_off):
    """The fresh test, 24 Dec 2026: 7,831 of 7,832 entries read, and thrown away for one line left unread."""
    made = Made(tmp_path, cut=False)
    whole = made.read(copy.deepcopy(made.geos))
    part = copy.deepcopy(whole)
    del part.transactions[4:20]
    part.transactions[2].debit += 1
    whole.warnings.append("page 1: 1 line skipped")
    more, few = (selffix.Applied(s, selffix.verify(s)) for s in (whole, part))
    assert selffix._skipped(whole) > selffix._skipped(part) and selffix._better(more, few)
    same = copy.deepcopy(whole)
    same.warnings.clear()
    assert not selffix._better(more, selffix.Applied(same, selffix.verify(same)))


def test_a_page_number_under_a_new_entry_is_not_its_balance(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    b, foot, real = _row_words(sheet, 3, "balance")[0], _row_words(sheet, 3, "description")[0], _row_words(sheet, 4, "balance")[0]
    p, top = sheet.words[b][0], sheet.info[b]["top"]
    sheet.info[foot].update(row=None, column="balance", text="35", value=35.0, top=top + 40)
    sheet.info[real]["row"] = None
    left = selffix.make_moves(sheet, made.geos, [], [selffix.Cell(p, top, None, "balance", "1.00", [b])])[p].words
    at = {(round(w.x0, 1), round(w.top, 1)) for w in left}
    where = {i: (round(sheet.words[i][1].x0, 1), round(sheet.words[i][1].top, 1)) for i in (foot, real)}
    assert where[foot] not in at and where[real] in at


def test_a_fifth_of_the_balances_missing_is_not_every_balance_follows(tmp_path, fixes_off):
    """The fresh test, 24 Dec 2026: balances printed lower fell into the next row, and the message said every balance follows."""
    made = Made(tmp_path, cut=False)
    st = made.read(copy.deepcopy(made.geos))
    for k in range(0, len(st.transactions), 5):
        st.transactions[k].balance = None
    said = selffix.show_unused(selffix.lay_out(made.geos, made.opt), {}, st)
    assert "Every balance follows" not in said and "No balance was read for" in said
    assert 0 < selffix.Applied(st, selffix.verify(st)).off < len(st.transactions)


def test_a_page_without_a_row_is_shown_from_its_entries_not_its_letterhead(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    first = min(w["top"] for w in sheet.data[1]["words"] if w["is_date"])
    for n in range(20):
        w = {**sheet.data[1]["words"][0], "id": 90000 + n, "text": "01/01/2026" if n == 3 else "Branch", "top": first - 200 + n, "row": None, "value": None}
        sheet.data[1]["words"].append(w)
        sheet.info[w["id"]], sheet.words[w["id"]] = w, sheet.words[sheet.data[1]["words"][0]["id"]]
    for w in sheet.data[1]["words"]:
        w["row"] = None
    sheet.data[1]["rows"] = []
    said = "\n".join(selffix._pages_without_rows(sheet))
    assert "w90000" not in said and "9.99" in said


def test_a_serial_number_beside_the_table_does_not_stop_the_move(tmp_path, fixes_off):
    """The fresh test, 24 Dec 2026: Kotak's 183 moves were all refused for the serial number on the line."""
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    a, b = _row_words(sheet, 3, "amount")[0], _row_words(sheet, 3, "description")[0]
    sheet.info[b]["column"] = "other"
    assert selffix.check_moves(sheet, [{"words": [b, a], "row": 4}]) == ([([a], 4)], {})
    good, refused = selffix.check_moves(sheet, [{"words": [b], "row": 4}])
    assert not good and refused


def test_a_row_still_thrown_away_after_the_fix_is_shown(tmp_path, fixes_off):
    """The fresh test, 24 Dec 2026: 7,831 of 7,832 entries read; the message showed the entry after the missing one, where
    nothing is wrong, and never the one the reader had thrown away."""
    made = Made(tmp_path, cut=False)
    st = made.read(copy.deepcopy(made.geos))
    gone = st.transactions.pop(5)
    sheet = selffix.lay_out(made.geos, made.opt)
    check = selffix.verify(st)
    said = selffix.show_problem(sheet, st, check, sheet.pages, {1: 0}, set())
    assert "still throws an entry away" in said and f"on page {gone.page_no} at y {gone.row_top:.1f}" in said
    line = next(x for x in said.splitlines() if "still throws" in x)
    assert "balance w" in line and not re.search(r"[1-8]\d*,\d{3}\.", line)  # hidden, as everywhere


def test_gaps_within_the_last_printed_digit_are_called_that(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False, decimals=1)
    asked = made.solve("", "", "").tries
    first = made.asked[0][0]["content"]
    if "off by less than 1.00" in first:
        assert "last digit that figure is printed with" in first and len(asked) == 3
        assert "no error of the statement" in made.asked[1][-1]["content"]


def test_the_banks_closing_notes_are_not_read_into_an_added_entry(tmp_path, fixes_off):
    """24 Dec 2026: 1,392 of TMB's 1,393 entries. The last one was thrown away for the notes printed under it."""
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    b = _row_words(sheet, 3, "balance")[0]
    note, figure = _row_words(sheet, 4, "description")[0], _row_words(sheet, 4, "amount")[0]
    p, top = sheet.words[b][0], sheet.info[b]["top"]
    sheet.info[note].update(row=2, column="balance", value=None, top=top + 100)  # our reader has it all in the last dated row
    sheet.info[figure].update(row=2, column="balance", top=top + 100)
    under = _row_words(sheet, 5, "description")[0]  # in no row, in a column the answer did not read
    sheet.info[under].update(row=None, column="debit", value=None, top=top + 10)
    left = selffix.make_moves(sheet, made.geos, [], [selffix.Cell(p, top, None, "balance", "1.00", [b])])[p].words
    at = {(round(w.x0, 1), round(w.top, 1)) for w in left}
    where = {i: (round(sheet.words[i][1].x0, 1), round(sheet.words[i][1].top, 1)) for i in (note, figure, under)}
    assert where[under] not in at
    assert where[note] not in at and where[figure] in at


def test_figures_with_digits_cut_off_get_their_exact_value(tmp_path, fixes_off):
    """The fresh test, 24 Dec 2026: 0.09 cut to 0.0 is further off than rounding can be, and the right value was refused."""
    made = Made(tmp_path, cut=False, decimals=1)
    st = made.read(copy.deepcopy(made.geos))
    pages = selffix.lay_out(made.geos, made.opt).pages
    tx = st.transactions
    for t in tx:
        name = "debit" if t.debit else "credit"
        setattr(t, name, getattr(t, name).quantize(Decimal("0.1"), ROUND_DOWN))
    balance = tx[0].balance
    for n, t in enumerate(tx[1:], 1):
        balance += t.amount + (Decimal("0.09") if n % 3 == 0 else 0) * (1 if t.amount > 0 else -1)
        t.balance = balance
    name = "debit" if tx[3].debit else "credit"
    exact = float(getattr(tx[3], name) + Decimal("0.09"))
    refused = {}
    assert selffix._use_values(st, [{"entry": 3, "field": name, "value": exact}], pages, refused) == 1 and not refused
    too_much = float(getattr(tx[6], "debit" if tx[6].debit else "credit") + Decimal("0.1"))
    assert selffix._use_values(st, [{"entry": 6, "field": "debit" if tx[6].debit else "credit", "value": too_much}], pages, refused) == 0


def test_a_balance_we_could_not_read_is_never_the_statements_own_fault(tmp_path, fixes_off):
    """The fresh test, 24 Dec 2026: a second figure in the balance cell on a genuine statement left 5 balances unread, and
    the statement's own numbers were blamed before Claude was asked."""
    made = Made(tmp_path, cut=False)
    st = made.read(copy.deepcopy(made.geos))
    sheet = selffix.lay_out(made.geos, made.opt)
    st.transactions[5].balance = None
    check = selffix.verify(st)
    assert check.breaks and not selffix.nothing_left(sheet, st, check, sheet.pages, {})


def test_one_figure_with_paise_does_not_make_a_whole_rupee_statement_exact(monkeypatch):
    """The fresh test, 24 Dec 2026: ".99" in one of 3,953 entries, and all 61 right values were refused."""
    from types import SimpleNamespace as Bag
    def statement(paise):
        tx = [Bag(debit=Decimal(0), credit=Decimal("0.99") if n < paise else Decimal(100), balance=None, amount=Decimal(100)) for n in range(200)]
        return Bag(transactions=tx, opening_balance=None, printed_total_debit=None, printed_total_credit=None)
    monkeypatch.setattr(selffix, "_printed_text", lambda _pages, t: ".99" if t.credit < 1 else "100")
    exact, refused = [{"entry": 150, "field": "credit", "value": 100.4}, {"entry": 0, "field": "credit", "value": 1.2}], {}
    assert selffix._use_values(statement(1), exact, [], refused) == 1 and sum(refused.values()) == 1  # .99 itself stays
    assert selffix._use_values(statement(20), exact, [], {}) == 0  # this one prints its paise: 100 is 100


def test_a_closing_balance_that_repeats_an_added_entrys_balance_is_left_out(tmp_path, fixes_off):
    """24 Dec 2026, TMB: the last entry had two balances, its own and the same one again as the closing balance."""
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    b, again, other = (_row_words(sheet, r, "balance")[0] for r in (3, 4, 5))
    p, top = sheet.words[b][0], sheet.info[b]["top"]
    sheet.info[again].update(row=None, text=sheet.info[b]["text"], top=top + 10)
    sheet.info[other].update(row=None, top=top + 20)  # another figure may be an entry nobody read: it stays
    left = selffix.make_moves(sheet, made.geos, [], [selffix.Cell(p, top, None, "balance", "1.00", [b])])[p].words
    ids = {(round(w.x0, 1), round(w.top, 1)) for w in left}
    where = {i: (round(sheet.words[i][1].x0, 1), round(sheet.words[i][1].top, 1)) for i in (again, other)}
    assert where[again] not in ids and where[other] in ids


def test_an_unknown_opening_balance_does_not_hide_the_entries_that_are_off(tmp_path, fixes_off):
    """The fresh test, 24 Dec 2026: the first balance was not read, and an answer that left 15 entries wrong was told 0 are off."""
    made = Made(tmp_path, cut=False)
    st = made.read(copy.deepcopy(made.geos))
    st.opening_balance = None
    for k in (0, 5, 9):
        st.transactions[k].balance = None
    check = selffix.check_all(st)
    assert {0, 5, 9} <= {b.index for b in check.breaks} and "Opening balance unknown" in check.problems
    assert not check.ok and st.opening_balance is None and selffix.Applied(st, check).off >= 3
    right = made.read(copy.deepcopy(made.geos))
    right.opening_balance = None
    assert not selffix.check_all(right).ok  # everything follows, but the opening balance is still not known


def test_a_heading_over_an_added_entry_is_cleared_from_every_money_column(tmp_path, fixes_off):
    """The fresh test, 24 Dec 2026: "Withdrawal Amt." over an added credit stayed in the debit cell of the entry above, and
    neither Haiku nor Sonnet could pass HDFC's last entry of 7,832."""
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    b, word, figure = (_row_words(sheet, r, "balance")[0] for r in (3, 4, 5))
    p, top = sheet.words[b][0], sheet.info[b]["top"]
    sheet.info[word].update(row=None, column="debit", value=None, text="Withdrawal", top=top - 10)
    sheet.info[figure].update(row=None, column="debit", top=top - 10)
    left = selffix.make_moves(sheet, made.geos, [], [selffix.Cell(p, top, None, "balance", "1.00", [b])])[p].words
    ids = {(round(w.x0, 1), round(w.top, 1)) for w in left}
    where = {i: (round(sheet.words[i][1].x0, 1), round(sheet.words[i][1].top, 1)) for i in (word, figure)}
    assert where[word] not in ids and where[figure] in ids  # a figure is never dropped like this


def test_lines_the_code_passes_over_are_shown(tmp_path, fixes_off):
    """24 Dec 2026, TMB: a date inside a description was taken for the entry's date and the 4 entries below it were lost; the
    message pointed at another entry."""
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    b, other = _row_words(sheet, 3, "balance")[0], _row_words(sheet, 5, "balance")[0]
    sheet.info[b]["row"] = None
    assert not selffix._still_unread(sheet, {other: 5}, 100)  # a balance alone is an opening or closing balance
    sheet.info[_row_words(sheet, 3, "amount")[0]]["row"] = None
    said = "\n".join(selffix._still_unread(sheet, {other: 5}, 100))
    assert "1 printed lines" in said and f"w{b}" in said and not re.search(r"[1-8]\d*,\d{3}\.", said)
    assert not selffix._still_unread(sheet, {}, 100) and not selffix._still_unread(sheet, {b: 3}, 100)
    assert "date printed inside a description" in selffix.SYSTEM


def test_where_the_figures_stand_is_told_when_no_balance_was_read(tmp_path, fixes_off):
    """The fresh test, 24 Dec 2026: ICICI's figures one column to the left. Haiku was told of page totals in the balance
    column, and not where the figures of the entries stand."""
    made = Made(tmp_path, cut=False)
    st = made.read(copy.deepcopy(made.geos))
    sheet = selffix.lay_out(made.geos, made.opt)
    for w in sheet.info.values():
        if w["column"] == "balance" and w["row"] is not None:
            w["column"], w["value"] = "description", None
    for t in st.transactions:
        t.balance = None
    said = selffix.show_unused(sheet, {}, st)
    line = next(x for x in said.splitlines() if "figures end on the line at" in x)
    assert "read as description" in line and "The columns our reader takes: " in line
    assert "no row has a figure in the balance column" in said and "every entry prints one balance" not in said


def test_description_lines_in_no_row_are_told(tmp_path, fixes_off):
    """The fresh test, 24 Dec 2026: every amount of IDFC was put right and 1,043 second lines of text were lost."""
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    assert not selffix._loose_text(sheet, {})
    loose = [i for r in range(1, len(sheet.rows)) for i in _row_words(sheet, r, "description")]
    for i in loose:
        sheet.info[i].update(row=None, top=sheet.info[i]["top"] + 3)
    st = made.read(copy.deepcopy(made.geos))
    st.transactions.pop(5)
    said = selffix.show_problem(sheet, st, selffix.check_all(st), sheet.pages, {}, set())
    assert "printed lines of text" not in said  # first the figures: with both at once Haiku got neither right
    assert "are in no row." in selffix._loose_text(sheet, {}) and not selffix._loose_text(sheet, dict.fromkeys(loose, 1))


def test_a_balance_on_the_other_side_of_its_dated_line_is_told(tmp_path, fixes_off):
    """The fresh test, 24 Dec 2026: Kotak's last figures of a page were read into the next page's first entry, and the message
    called that entry right."""
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    assert not selffix._above_dated(sheet, {})
    balances = [_row_words(sheet, r, "balance")[0] for r in range(len(sheet.rows))]
    for r, i in enumerate(balances):
        sheet.info[i]["top"] = sheet.rows[r][1] + (-8 if r == 5 else 13)
    assert list(selffix._above_dated(sheet, {})) == [5]
    assert "in 1 rows the reader took one printed on the other side" in selffix._say_above(sheet, {})
    assert not selffix._say_above(sheet, {balances[5]: 4})  # put right by the code


def test_text_left_out_is_asked_for_and_never_changes_a_figure(tmp_path, fixes_off, monkeypatch):
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    good = made.read(copy.deepcopy(made.geos))
    best = selffix.Applied(good, selffix.check_all(good), pages=sheet.pages)
    assert best.check.ok
    left = {"old": 30, "new": 0}
    monkeypatch.setattr(selffix, "_loose_text", lambda _s, moved: "- 30 printed lines of text")
    monkeypatch.setattr(selffix, "_loose_lines", lambda _s, moved: [(0, 100)] * left["new" if moved == {1: 1} else "old"])
    monkeypatch.setattr(selffix, "_moved", lambda _s, _new: {1: 1})
    asked = []

    def run(change):
        def applied(*_a):
            st = copy.deepcopy(good)
            change(st)
            return selffix.Applied(st, selffix.check_all(st), pages=sheet.pages)
        monkeypatch.setattr(selffix, "apply_code", applied)
        result = selffix.Result(good, best.check, "old", "p")
        selffix._complete_text(result, sheet, best, {}, made.geos, made.opt, made.read,
                               lambda *a: asked.append(a) or json.dumps({"problem": "p", "code": "new"}), {"role": "user", "content": "x"})
        return result.code

    assert run(lambda st: None) == "new" and len(asked) == 1
    assert run(lambda st: setattr(st.transactions[3], "date", st.transactions[3].date + timedelta(days=1))) == "old"  # no balance would show this
    left["new"] = 30
    assert run(lambda st: None) == "old"  # nothing gained
    assert len(asked) == 5 and "30 lines left out (was 30)" in asked[-1][2][-1]["content"]  # told what came of the first try


def test_a_failed_statement_gets_one_fresh_start(tmp_path, fixes_off):
    """25 Dec 2026: 9 of 10 failed statements were right when asked again, nothing changed."""
    made = Made(tmp_path)
    wrong = "def fix(pages):\n    return []"
    result = made.solve(*[wrong] * 12)
    first = made.asked[0]
    starts = [m for m in made.asked if len(m) == 1]
    assert not result.usable and starts == [first, first]  # the very same question, and only once more
    assert len(result.tries) == 2 * selffix.TRIES


def test_the_statements_own_numbers_get_no_second_try():
    from types import SimpleNamespace as Bag
    def result(outcome, own=False, off=1):
        r = selffix.Result(None, Bag(ok=False, breaks=[0] * off), "", "", [{"outcome": outcome}])
        r.only_own_numbers = own
        return r
    assert selffix._worth_again(result("5 off (was 9)"))
    assert not selffix._worth_again(result("5 off (was 9)", own=True))
    assert not selffix._worth_again(result("says the rest is as printed"))
    assert selffix._worth_again(result("says the rest is as printed", off=867))  # that many are never the bank's own
    assert not selffix._worth_again(result("no usable answer"))  # no money or no network


def test_figures_above_the_first_date_and_none_in_the_last_row_are_told(tmp_path, fixes_off):
    """24 Dec 2026, Kotak: the figures stand above their date. Read as below it, every balance follows and 341 entries are wrong."""
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    assert not selffix._ends(sheet, {})
    amount, balance = _row_words(sheet, 0, "amount")[0], _row_words(sheet, 0, "balance")[0]
    for i in (amount, balance):
        sheet.info[i].update(row=None, top=sheet.rows[0][1] - 8)
    assert not selffix._ends(sheet, {})  # the last row still has its own
    for i in _row_words(sheet, len(sheet.rows) - 1, "balance"):
        sheet.info[i]["row"] = None
    said = selffix._ends(sheet, {})
    assert f"w{amount}" in said and f"w{balance}" in said and "the last dated line has no balance" in said


def test_one_place_read_into_two_columns_is_told_as_one_place(tmp_path, fixes_off):
    """25 Dec 2026, Yes Bank's figures 20-40% of a column to the right: some of each column were read into the next one."""
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    assert not selffix._right_edges(sheet, {}, split=True)  # every place in one column: nothing to say
    for r in range(8):
        sheet.info[_row_words(sheet, r, "balance")[0]]["column"] = "outside"
    said = selffix._right_edges(sheet, {}, split=True)
    n = len(sheet.rows)
    assert "8 outside the table" in said and f"{n - 8} read as balance" in said


def _bare_sheet(rows, words):
    """A sheet of one page: `rows` are tops of dated lines, `words` (text, column, row, top)."""
    sheet = selffix.Sheet([SimpleNamespace(geo=SimpleNamespace(words=[]))])
    sheet.rows = [(0, y) for y in rows]
    data = {"page": 1, "start": 0, "words": [], "rows": [{"id": n, "top": y} for n, y in enumerate(rows)]}
    sheet.data.append(data)
    for i, (text, column, row, top) in enumerate(words, 1):
        value = float(text) if column in ("debit", "credit", "balance") else None
        sheet.info[i] = {"id": i, "text": text, "column": column, "row": row, "top": top, "bottom": top + 6, "x0": 100.0, "value": value, "is_date": column == "date"}
        sheet.words[i] = (0, None)
        data["words"].append(sheet.info[i])
    return sheet


def _read_as(sheet, balances, off):
    tx = [SimpleNamespace(page_no=1, row_top=y, balance=None if b is None else Decimal(b)) for (_, y), b in zip(sheet.rows, balances, strict=True)]
    return SimpleNamespace(statement=SimpleNamespace(transactions=tx), check=SimpleNamespace(breaks=[SimpleNamespace(index=i) for i in off]), moves=[], cells=[])


@pytest.mark.parametrize("last", [None, "7.00"])  # left empty, or filled with a figure from elsewhere
def test_a_run_of_entries_with_their_neighbours_figures_is_all_in_doubt(last):
    """24 and 25 Dec 2026, KVB and Kotak: one entry off, and 189 and 341 wrong."""
    tops = [100 + 20 * n for n in range(40)]
    words = [("5.00", "debit", None, 90), ("900.00", "balance", None, 90)]  # the first entry's own, above its date
    words += [w for n in range(39) for w in ((f"{n + 1}.00", "debit", n, tops[n] + 10), (f"{800 - n}.00", "balance", n, tops[n] + 10))]
    sheet = _bare_sheet(tops, words)
    now = _read_as(sheet, [f"{800 - n}.00" for n in range(39)] + [last], [39])
    assert selffix.doubtful(sheet, now) >= 39


def test_one_wrong_entry_is_one_in_doubt_and_a_total_below_is_no_entry():
    tops = [100 + 20 * n for n in range(40)]
    words = [w for n in range(40) for w in ((f"{n + 1}.00", "debit", n, tops[n]), (f"{800 - n}.00", "balance", n, tops[n]))]
    words += [("820.00", "debit", None, 950), ("761.00", "balance", None, 950)]  # the total, with the last balance again
    sheet = _bare_sheet(tops, words)
    assert selffix.doubtful(sheet, _read_as(sheet, [f"{800 - n}.00" for n in range(40)], [12])) <= 2


def test_entries_left_out_are_in_doubt():
    """25 Dec 2026: 2 entries off and 104 of 195 not there at all."""
    tops = [100 + 20 * n for n in range(40)]
    sheet = _bare_sheet(tops, [w for n in range(40) for w in ((f"{n + 1}.00", "debit", n, tops[n]), (f"{800 - n}.00", "balance", n, tops[n]))])
    now = _read_as(sheet, [f"{800 - n}.00" for n in range(40)], [3])
    now.statement.transactions = now.statement.transactions[:10]
    assert selffix.doubtful(sheet, now) >= 30


def test_few_in_doubt_means_a_report_marked_check():
    def result(doubt, n=200, own=False, ok=False, opening=1):
        r = selffix.Result(SimpleNamespace(transactions=[0] * n, opening_balance=opening), SimpleNamespace(ok=ok, breaks=[] if ok else [0]), "code")
        r.doubt, r.only_own_numbers = doubt, own
        return r
    assert result(1).to_check and result(5).to_check and result(5, n=40).to_check
    assert result(50, n=1000).to_check and not result(51, n=1000).to_check  # 5 in 100
    assert not result(11).to_check and not result(341, n=6332).to_check
    assert not result(3, n=10).to_check  # few, but too many for so short a statement
    assert not result(1, own=True).to_check  # the bank's own numbers: SUSPICIOUS, not "check"
    assert not result(0, ok=True).to_check and not result(1, opening=None).to_check


def test_text_goes_to_the_entry_it_is_printed_closest_to():
    """25 Dec 2026, Axis without its ruled lines: the first line of each text is printed above its date."""
    tops = [100 + 22 * n for n in range(12)]
    words = [w for n, y in enumerate(tops) for w in ((f"first{n}", "description", n - 1 if n else None, y - 9), (f"second{n}", "description", n, y))]
    sheet = _bare_sheet(tops, words)
    moved = {i: row for ids, row in selffix.text_moves(sheet, {}) for i in ids}
    assert all(moved.get(i, w["row"]) == int(w["text"].lstrip("firstecond")) for i, w in sheet.info.items())


def test_text_printed_at_even_distances_is_left_alone():
    tops = [100 + 20 * n for n in range(12)]
    sheet = _bare_sheet(tops, [("text", "description", n, y + 10) for n, y in enumerate(tops)])
    assert selffix.text_moves(sheet, {}) == []


def test_the_words_beside_a_page_total_are_no_entrys_text():
    tops = [100 + 20 * n for n in range(6)]
    words = [("text1", "description", n, y) for n, y in enumerate(tops)] + [("Page Total", "description", 5, 212), ("99.00", "debit", None, 212)]
    sheet = _bare_sheet(tops, words)
    assert ([7], None) in selffix.text_moves(sheet, {})


def test_a_page_printed_to_the_side_is_measured_on_its_first_dates():
    """25 Dec 2026, HDFC and Canara with every second page moved: the text near a column's edge was lost. HDFC prints a
    value date in the same line, which is no measure."""
    table = SimpleNamespace(columns=[SimpleNamespace(field="date", x0=40.0, x1=80.0), SimpleNamespace(field="description", x0=80.0, x1=200.0)])
    sheet = selffix.Sheet([SimpleNamespace(table=table)] * 3)
    n = 0
    for p, x in enumerate((48.0, 18.0, 48.5)):
        for line in range(8):
            for x0 in (x, x + 300):
                n += 1
                sheet.info[n], sheet.words[n] = {"is_date": True, "x0": x0, "top": 100.0 + 20 * line}, (p, None)
    assert selffix._aside(sheet) == {1: -30.0}
    for w in sheet.info.values():  # in line, but in the text's column
        w["x0"] += 60.0
    assert selffix._aside(sheet) == {}
    for i, w in sheet.info.items():  # dates only inside the text: here and there on the line, no measure at all
        w["x0"] += 13.0 * (i % 7)
    assert selffix._aside(sheet) == {}


def test_the_bigger_model_is_asked_only_when_the_first_fails_twice(tmp_path, fixes_off):
    made, calls = Made(tmp_path, cut=True), []

    def asker(name, code):
        def ask(_system, _schema, _messages):
            calls.append(name)
            return json.dumps({"problem": "p", "code": code})
        return ask
    wrong = asker("small", "def fix(pages):\n    return []")
    got = selffix.solve(made.geos, made.opt, made.read, wrong, bigger=asker("bigger", JOIN))
    assert got.usable and calls == ["small"] * 2 * selffix.TRIES + ["bigger"]
    calls.clear()
    got = selffix.solve(made.geos, made.opt, made.read, asker("small", JOIN), bigger=asker("bigger", JOIN))
    assert got.usable and calls == ["small"]


def test_a_bigger_model_that_cannot_be_reached_changes_nothing(tmp_path, fixes_off):
    made = Made(tmp_path, cut=True)
    small = lambda *_: json.dumps({"problem": "p", "code": HALF})
    alone = selffix.solve(made.geos, made.opt, made.read, small)
    got = selffix.solve(made.geos, made.opt, made.read, small, bigger=lambda *_: None)
    assert (got.code, got.doubt, len(got.tries)) == (alone.code, alone.doubt, len(alone.tries))


# ---------------------------------------------------------------- the statement's own mistakes, however many (the owner, 25 Dec 2026)

def _entries(opening, *rows):
    """rows: (amount, printed balance)."""
    from types import SimpleNamespace
    return SimpleNamespace(opening_balance=Decimal(opening), transactions=[
        SimpleNamespace(amount=Decimal(a), balance=Decimal(b)) for a, b in rows])


def test_any_number_of_wrong_balances_is_the_statements_own_and_claude_is_not_asked(tmp_path, fixes_off):
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    changed = [w for i, (_, w) in sheet.words.items() if i in sheet.info and sheet.info[i]["column"] == "balance"
               and sheet.info[i]["row"] is not None and sheet.info[i]["value"] is not None][1::2]
    assert len(changed) > selffix.MAX_SPOTS
    for w in changed:
        w.text = str(int(w.text[0]) % 9 + 1) + w.text[1:]
    got = made.solve(NEAREST, JOIN, EXACT)
    assert made.asked == [] and got.only_own_numbers and not got.usable and len(got.check.breaks) > selffix.MAX_SPOTS


def test_a_debit_read_as_a_credit_is_our_mistake_not_the_statements():
    assert selffix._other_side(_entries("647819.72", ("1.00", "647818.72")), {0})
    # one balance printed for two entries, one of them on the wrong side
    assert selffix._other_side(_entries("142872.00", ("-46.00", "142817.72"), ("8.28", "142817.72")), {0, 1})


def test_a_wrong_balance_that_looks_like_the_other_side_by_chance_is_still_the_statements():
    # 200 less 100 printed as 300: the next balance is right again, so only that one balance is wrong
    assert not selffix._other_side(_entries("200", ("-100", "300"), ("-50", "50")), {0, 1})


def test_a_whole_rupee_off_is_not_rounding(monkeypatch):
    monkeypatch.setattr(selffix, "_printed_text", lambda now, t: "100")
    assert not selffix._rounding_gap([], _entries("0", ("200", "200"), ("-100", "101")).transactions, 1)
    assert selffix._rounding_gap([], _entries("0", ("200", "200"), ("-100", "100.40")).transactions, 1)


def _loaded(st, **kw):
    from analyser.engine import LoadedStatement
    return LoadedStatement(st, selffix.check_all(st), **kw)


def test_a_known_banks_statement_is_reported_however_many_of_its_own_numbers_are_wrong(tmp_path):
    from analyser.engine import MAX_SUSPECT_BREAKS, whose_mistake
    made = Made(tmp_path, cut=False)
    sheet = selffix.lay_out(made.geos, made.opt)
    for i, (_, w) in sheet.words.items():
        it = sheet.info.get(i, {})
        if it.get("column") == "balance" and it["row"] is not None and it["value"] is not None and it["row"] % 2:
            w.text = str(int(w.text[0]) % 9 + 1) + w.text[1:]
    st = made.read(copy.deepcopy(made.geos))
    st.bank = "hdfc"
    ls = _loaded(st, reader_options=made.opt)
    assert len(ls.check.breaks) > max(MAX_SUSPECT_BREAKS, len(st.transactions) // 5) and not ls.reportable, "the old limit"
    whose_mistake(ls, made.geos)
    assert ls.own_numbers and ls.reportable and ls.suspicious and not ls.reader_gap


def test_an_amount_printed_in_the_next_row_is_our_mistake_never_suspicious(tmp_path, fixes_off):
    from analyser.engine import whose_mistake
    made = Made(tmp_path, cut=False)
    st = made.read(copy.deepcopy(made.geos))
    st.bank = "hdfc"
    k = next(k for k in range(2, len(st.transactions) - 1) if abs(st.transactions[k].amount) != abs(st.transactions[k + 1].amount))
    a, b = st.transactions[k], st.transactions[k + 1]
    a.debit, a.credit, b.debit, b.credit = b.debit, b.credit, a.debit, a.credit  # each took the other's amount
    ls = _loaded(st, reader_options=made.opt)
    assert ls.check.breaks
    whose_mistake(ls, made.geos)
    assert ls.own_numbers is False and not ls.suspicious


def test_a_printed_figure_is_known_however_it_is_dressed():
    for text in ("12,000.33(Dr)", "12000.33 CR", "₹12,000.33", "12,000.33-", "TRANSFER12,000.33", "62740034958712,000.33"):
        assert selffix._says(text, Decimal("-12000.33")), text
    for text in ("112,000.33", "12,000.35", "2,000.33", "UPI/12000"):
        assert not selffix._says(text, Decimal("12000.33")), text
