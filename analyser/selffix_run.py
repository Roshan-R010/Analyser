"""The self-fix for one statement file: the last step before a statement goes to the owner.

Our reader and Claude's small help (2b, 2c) have failed. Claude writes the one fix our reader is missing (selffix.py)
within the owner's limits (selffix_ask.py), and it counts only when the balances then follow. The statement's own
wrong numbers never get here (LoadedStatement.own_numbers)."""
from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass, field, replace
from pathlib import Path

from analyser import claude_memory, selffix
from analyser.detect import UNKNOWN
from analyser.engine import LoadedStatement
from analyser.new_layout import fill_details, first_page_text, load_new_layout
from analyser.readers.generic import read_statement
from analyser.readers.layout import page_geometry_sets
from analyser.readers.parallel import page_layouts
from analyser.unlock import open_statement

log = logging.getLogger(__name__)

SOLVED, OWN_NUMBERS, SOME_LEFT, FAILED = "solved", "own numbers", "some left", "failed"
NOTES_MAX = 350  # what the owner is told of the tries has to fit in a Telegram caption


@dataclass
class Fixed:
    how: str
    loaded: LoadedStatement | None = None
    notes: str = ""  # for the owner: what Claude found, and why it was not used
    code: str = ""
    problem: str = ""


@dataclass
class _Page:
    text: str

    def extract_text(self, *a, **k) -> str:
        return self.text


@dataclass
class _Texts:
    """Stands in for the open PDF: with the layouts at hand read_statement needs only its pages' plain text."""
    pages: list[_Page] = field(default_factory=list)


# What came of a file already asked about (by its content): code that worked, or None. The same file sent again is not
# paid for twice. Kept until the bot restarts (code that worked: for good, claude_memory); it holds no customer data.
_seen: dict[str, tuple[str, str] | None] = {}


SAVED = Path(__file__).parent / "saved_fixes"  # code Claude wrote that worked, the most useful first; no customer data
SAVED_SECONDS = 30  # then Claude is asked


def _saved(geos, opt, read) -> selffix.Result | None:
    """A code that worked before, tried on this statement: free. Taken only when every balance follows, like a new one
    (measured on 35 statements they were not written for, 25 Dec 2026: 28 solved, 0 read wrong)."""
    until = time.monotonic() + SAVED_SECONDS
    for file in (*claude_memory.fixes(), *sorted(SAVED.glob("*.txt"))):
        if time.monotonic() > until:
            break
        try:
            code = file.read_text("utf-8")
            done = selffix.apply_code(code, geos, opt, read)
        except Exception:  # noqa: BLE001, S112 - written for another layout
            continue
        if done.check.ok:
            return selffix.Result(done.statement, done.check, code=code, problem=f"saved fix {file.stem}, no Claude needed")
    return None


def _notes(tries: list[dict]) -> str:
    told = [f"{t['problem'][:120]} → {t['outcome'][:110]}" if t["problem"] else t["outcome"][:110] for t in tries]
    return "\n".join(told[-3:])[:NOTES_MAX]


def _start(path: Path, password: str | None, loaded: LoadedStatement | None, layout_reader) -> LoadedStatement | None:
    """The reading to go on from: the one we have, or for a new layout the closest of our banks' settings and
    Claude's column names (asked before, so the answer is remembered and free)."""
    if loaded is not None and loaded.statement.bank != UNKNOWN and loaded.reader_options is not None:
        return loaded
    hint = layout_reader.read(first_page_text(path, password))
    found = [load_new_layout(path, password, h, with_picture=True, closest=True) for h in ([None, hint] if hint else [None])]
    found = [f for f in found if f is not None]
    if not found:
        return None
    best = max(found, key=lambda f: selffix.read_well(f.statement))
    if hint is not None:
        fill_details(best, hint)
    return best


def run(path: str | Path, password: str | None, loaded: LoadedStatement | None, layout_reader, purse) -> Fixed:
    path = Path(path)
    seen_key = hashlib.sha256(path.read_bytes()).hexdigest()
    if seen_key in _seen and _seen[seen_key] is None:
        return Fixed(FAILED, notes="Claude already tried this file and could not solve it.")
    start = _start(path, password, loaded, layout_reader)
    if start is None or not start.statement.transactions:
        return Fixed(FAILED, notes="No entries could be read, so there was nothing to fix.")
    was, opt = start.statement, start.reader_options
    key = (opt.y_tolerance, opt.use_text_flow)
    with open_statement(path, password) as pdf:
        found = page_layouts(path, password, len(pdf.pages), [key])
        geos = found[key] if found else [page_geometry_sets(p, [key])[0] for p in pdf.pages]
        texts = _Texts([_Page(p.extract_text() or "") for p in pdf.pages])

    def read(geometries):
        return read_statement(texts, was.bank, opt, statement_no=was.statement_no, geometries=geometries)

    if seen_key in _seen:
        code, problem = _seen[seen_key]
        done = selffix.apply_code(code, geos, opt, read)
        result = selffix.Result(done.statement, done.check, code=code, problem=problem)
    else:
        result = _saved(geos, opt, read) or selffix.solve(geos, opt, read, purse.ask, bigger=purse.bigger)
        if result.usable:
            _seen[seen_key] = (result.code, result.problem)
            if result.tries:  # Claude has just written it: the next statement like this one is free
                claude_memory.keep_fix(result.code)
        elif result.tries and result.tries[-1]["outcome"] != "no usable answer":  # that one is the network or the credit
            _seen[seen_key] = None
    log.info("self-fix: %s after %s tries, Rs %.2f %s", "solved" if result.usable else "not solved", len(result.tries),
             purse.inr, {m: n for m, (n, _) in purse.by_model.items()})
    st = result.statement
    for name in ("account_holder", "account_no", "overdraft", "period_from", "period_to"):
        setattr(st, name, getattr(was, name) or getattr(st, name))
    new = replace(start, statement=st, check=result.check, own_numbers=None)
    out = Fixed(FAILED, new, _notes(result.tries), result.code, result.problem)
    if result.check.ok:
        out.how = SOLVED
    elif result.only_own_numbers:
        new.own_numbers = True
        out.how = OWN_NUMBERS if new.suspicious else FAILED
    elif result.to_check:
        new.own_numbers = False
        st.unplaced = sorted(set(st.unplaced) | {b.page_no for b in new.check.breaks})
        out.how = SOME_LEFT if new.reader_gap else FAILED
    return out
