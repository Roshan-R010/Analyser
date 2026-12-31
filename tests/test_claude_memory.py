"""What Claude answered is kept on the disk: the same question is never paid for twice, also after a restart."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from test_selffix import fixes_off  # noqa: F401 - a fixture
from test_selffix_bot import JOIN, REAL, Api, build, figures, fixed

from analyser import claude_memory, selffix_run
from analyser.layout_ai import LayoutReader


class Paid:
    """Stands in for Anthropic's client."""

    def __init__(self, text='{"is_bank_statement": false}', stop="end_turn"):
        self.text, self.stop, self.asked = text, stop, []
        self.beta = SimpleNamespace(messages=self)
        self.messages = self

    def with_options(self, **_):
        return self

    def create(self, **ask):
        self.asked.append(ask)
        if isinstance(self.text, Exception):
            raise self.text
        return SimpleNamespace(stop_reason=self.stop, usage=SimpleNamespace(input_tokens=2000, output_tokens=500),
                               content=[SimpleNamespace(type="text", text=self.text)])


@pytest.fixture
def folder(monkeypatch, tmp_path):
    monkeypatch.setenv("AI_MEMORY", str(tmp_path / "claude"))
    monkeypatch.setattr(selffix_run, "SAVED", tmp_path / "none")
    monkeypatch.setattr(selffix_run, "_seen", {})
    return tmp_path / "claude"


PAGE = "[x=40] Some Bank\n[x=40] Date [x=100] Particulars [x=200] Debit [x=300] Credit [x=400] Balance\n" \
       "[x=40] 01/04/2026 [x=100] SHOP [x=200] 10.00 [x=400] 90.00"


def test_the_same_page_after_a_restart_costs_nothing(folder):
    first, second = Paid(), Paid()
    before = LayoutReader(claude_memory.remembering(first))
    assert before.read(PAGE) is None and before.said_no(PAGE) and before.tokens_in == 2000
    after = LayoutReader(claude_memory.remembering(second))  # as after a restart, or in the website's next process
    assert after.read(PAGE) is None and after.said_no(PAGE)
    assert len(first.asked) == 1 and not second.asked and after.tokens_in == after.tokens_out == 0


def test_another_page_another_model_or_new_instructions_are_asked(folder):
    paid = Paid()
    ask = {"model": "small", "system": "s", "messages": [{"role": "user", "content": "a"}], "max_tokens": 5}
    client = claude_memory.remembering(paid)
    client.messages.create(**ask, timeout=100)
    client.with_options(max_retries=0).messages.create(**ask, timeout=7.5)  # how long we wait changes nothing
    client.beta.messages.create(**ask)
    assert len(paid.asked) == 1
    for change in ({"model": "big"}, {"system": "t"}, {"messages": [{"role": "user", "content": "b"}]}):
        client.messages.create(**{**ask, **change})
    assert len(paid.asked) == 4


def test_no_answer_and_half_an_answer_are_not_kept(folder):
    ask = {"model": "small", "messages": []}
    for paid in (Paid(ConnectionError()), Paid(stop="max_tokens"), Paid(stop="refusal")):
        client = claude_memory.remembering(paid)
        for _ in range(2):
            try:
                client.messages.create(**ask)
            except ConnectionError:
                pass
        assert len(paid.asked) == 2


def test_the_question_itself_is_never_kept(folder):
    claude_memory.remembering(Paid()).messages.create(model="small", messages=[{"role": "user", "content": "99,999.99 xxxxx"}])
    kept = [p for p in folder.rglob("*") if p.is_file()]
    assert len(kept) == 1 and "99,999" not in kept[0].read_text("utf-8") and "xxxxx" not in kept[0].read_text("utf-8")


def test_a_folder_that_cannot_be_used_or_a_damaged_file_only_costs_the_call(folder, monkeypatch, tmp_path):
    paid = Paid()
    client = claude_memory.remembering(paid)
    client.messages.create(model="small", messages=[])
    for p in folder.rglob("*.json"):
        p.write_text("{", "utf-8")
    assert client.messages.create(model="small", messages=[]).stop_reason == "end_turn" and len(paid.asked) == 2
    (tmp_path / "a_file").write_text("")
    monkeypatch.setenv("AI_MEMORY", str(tmp_path / "a_file"))
    assert claude_memory.remembering(paid).messages.create(model="small", messages=[]).content[0].text == paid.text


def test_code_that_worked_is_kept_and_solves_the_next_customers_statement(folder, tmp_path, fixes_off):
    paid = Api(JOIN)
    assert fixed(build(tmp_path / "s.pdf", cut=True), paid)[1].self_fixed == "cut entry" and paid.asked
    selffix_run._seen.clear()  # a restart
    later = Api()
    _, got = fixed(build(tmp_path / "t.pdf", cut=True), later)
    assert figures(got) == REAL and not later.asked and "saved fix" in got.self_fixed


def test_the_reader_remembers_without_being_told(folder, monkeypatch):
    import anthropic
    paid = Paid()
    monkeypatch.setattr(anthropic, "Anthropic", lambda **_: paid)
    for _ in range(2):
        assert LayoutReader().said_no(PAGE) is False
        LayoutReader().read(PAGE)
    assert len(paid.asked) == 1


def test_code_that_did_not_work_is_not_kept(folder, tmp_path, fixes_off):
    fixed(build(tmp_path / "s.pdf", cut=True), Api())
    assert not list(folder.rglob("*.txt"))


def test_our_own_measured_fixes_still_get_their_turn(folder, tmp_path, fixes_off, monkeypatch):
    monkeypatch.setattr(selffix_run, "SAVED", tmp_path / "ours")
    (tmp_path / "ours").mkdir()
    (tmp_path / "ours" / "01_cut.txt").write_text(JOIN, "utf-8")
    (folder / "fixes").mkdir(parents=True)
    for i in range(60):
        (folder / "fixes" / f"{i:02}.txt").write_text(f"def fix(pages):\n    return []  # {i}\n", "utf-8")
    assert "01_cut" in fixed(build(tmp_path / "s.pdf", cut=True), Api())[1].self_fixed
