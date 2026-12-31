"""What every front door needs, in two calls: read one statement file, make one borrower's report.

The command line, the Telegram bot (and later the website and WhatsApp) all use this, so a front door
only deals with its own chat or page. Nothing here prints or asks questions.

    read_file(path, password)   -> FileOutcome   (ok / needs password / wrong password / unreadable / rejected)
    make_report(loaded, out)    -> ReportResult  (the PDF and a short plain-text summary)
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

from analyser.engine import UNKNOWN, LoadedStatement, UnknownFormat, load_statement
from analyser import safety
from analyser.fmt import inr
from analyser.safety import NOT_STATEMENT, SCAN, UNSAFE
from analyser.sections.suspicion import (
    CHECK_OPENING,
    check_pages,
    gap_amount,
    opening_differs,
    page_list,
)
from analyser.unlock import PasswordRequired, StatementError, WrongPassword

log = logging.getLogger(__name__)

UNKNOWN_FORMAT_MESSAGE = ("This statement format does not exist in our system yet (the bank or its layout is not "
                          "supported), so it was left out.")

OK, SUSPICIOUS = "ok", "suspicious"
CHECK = "check"  # readable, but our reader left a gap: reported (never as suspicious), PDF to the developer
NEEDS_PASSWORD, WRONG_PASSWORD, UNREADABLE, REJECTED = "needs_password", "wrong_password", "unreadable", "rejected"

# A file that is no statement we can use, whoever's fault: no report, not for the owner, and counted (frontends: a pause
# after three)
WRONG_FILE = {
    NOT_STATEMENT: "This doesn't look like a bank statement. Send the statement PDF from your bank.",
    SCAN: "NO SCANS or photos. Send the original PDF from your bank's app, website or email.",
    UNSAFE: "This file isn't safe to open. Download the statement again from your bank.",
}


@dataclass
class FileOutcome:
    status: str
    name: str
    message: str  # plain words for the person, safe to show
    loaded: LoadedStatement | None = None
    repaired: bool = False  # a known bank whose misplaced entries step 2c put right: the reader needs a look
    self_fixed: str = ""  # solved by code Claude wrote (self_fix): what was wrong, for the owner
    notes: str = ""  # not solved by it: what Claude found and why it was not used, for the owner

    @property
    def ok(self) -> bool:
        """The statement can go into a report (a suspicious one too: the report says so)."""
        return self.status in (OK, SUSPICIOUS, CHECK)


@dataclass
class ReportResult:
    pdf: Path
    summary: str  # the message sent with it (Telegram HTML): see report/message.py
    all_checks_ok: bool


def refused(name: str, kind: str) -> FileOutcome:
    return FileOutcome(kind, name, WRONG_FILE[kind])


def read_file(path: str | Path, password: str | None = None, layout_reader=None) -> FileOutcome:
    """Read and balance-check one statement.

    Balances add up: OK. A known bank layout whose balances don't add up: SUSPICIOUS (it goes into the
    report, marked). An unknown bank or a layout we cannot read: tried again with our other banks'
    settings, then with Claude naming the columns (layout_reader, when given: see new_layout); OK only
    when every balance adds up, else REJECTED, never put in a report."""
    from analyser.excel import is_excel
    if is_excel(path):
        return _read_excel(Path(path), password, layout_reader)
    if found := safety.look(path, password):
        return refused(Path(path).name, found)
    outcome = _opening_looked_up(Path(path), password, _read_known(Path(path), password), layout_reader)
    if (outcome.status in (CHECK, SUSPICIOUS, REJECTED) and layout_reader is not None and outcome.loaded is not None
            and not outcome.loaded.own_numbers):  # the statement's own mistakes are nobody's to repair
        outcome = _repaired_known(Path(path), password, outcome, layout_reader)
    if outcome.status != REJECTED:
        return outcome
    new = _read_new_layout(Path(path), password, layout_reader)
    if _claude_said_no(path, password, layout_reader) and not (new is not None and new.ok and _bank_named(new.loaded)):
        return refused(Path(path).name, NOT_STATEMENT)
    return new or outcome


def _bank_named(loaded: LoadedStatement) -> bool:
    """By its header or its IFSC code. A shop's bill or ledger names no bank."""
    return loaded.statement.bank not in (UNKNOWN, "New bank")


def _claude_said_no(path: str | Path, password: str | None, layout_reader) -> bool:
    from analyser.excel import is_excel, sheet_text
    from analyser.new_layout import first_page_text
    said_no = getattr(layout_reader, "said_no", None)
    try:
        return said_no is not None and said_no((sheet_text if is_excel(path) else first_page_text)(path, password))
    except Exception:  # noqa: BLE001 - not known: as if Claude had not been asked
        return False


SELF_FIX_NOTE = "Some entries are printed in an unusual way: check the name and a few entries."


def wants_self_fix(path: str | Path, outcome: FileOutcome, layout_reader) -> bool:
    """We could not read it all, and it may be our reader. Never for the statement's own wrong numbers, nor when only
    the opening balance differs (opening.py). PDFs only so far."""
    from analyser.excel import is_excel
    loaded = outcome.loaded
    return (layout_reader is not None and os.environ.get("SELF_FIX", "").strip().lower() != "off"
            and outcome.status in (CHECK, REJECTED)
            and not (loaded is not None and (loaded.own_numbers or loaded.opening_unclear)) and not is_excel(path))


def self_fix(path: str | Path, password: str | None, outcome: FileOutcome, layout_reader, purse) -> FileOutcome:
    """The last step before the owner: Claude writes the fix our reader is missing (selffix_run.py). The outcome of
    `read_file` in, a better one out, or the same one with what was tried in its notes."""
    from analyser import selffix_run
    path = Path(path)
    try:
        got = selffix_run.run(path, password, outcome.loaded, layout_reader, purse)
        better = outcome
        if got.how == selffix_run.SOLVED:
            better = _ok(path, got.loaded, SELF_FIX_NOTE)
            better.self_fixed = got.problem or "solved"
        elif got.how == selffix_run.OWN_NUMBERS and _bank_named(got.loaded) or got.how == selffix_run.SOME_LEFT and (
                outcome.status == REJECTED or len(got.loaded.check.breaks) < len(outcome.loaded.check.breaks)):
            better = _judge(path, got.loaded)
        if not better.ok:
            better = outcome
        better.notes = got.notes
        return better
    except Exception as e:  # noqa: BLE001 - never worse than without it: the statement goes to the owner as before
        log.warning("self-fix stopped: %s", type(e).__name__)
        return outcome


def _opening_looked_up(path: Path, password: str | None, outcome: FileOutcome, layout_reader) -> FileOutcome:
    """Everything adds up but the opening balance we found: Claude points at where it is printed, and it counts
    only when the figure there is exactly what the entries start from (see opening.py)."""
    from analyser.opening import find_opening
    if outcome.loaded is not None and find_opening(outcome.loaded, path, password, layout_reader):
        return _judge(path, outcome.loaded)
    return outcome


EXCEL_NOTE = "\nRead from an Excel file, which can be edited: ask for the bank's PDF before relying on it."


def _read_excel(path: Path, password: str | None, layout_reader) -> FileOutcome:
    """An Excel statement: our own heading names first (free), then Claude naming the headings, only when ours
    could not read the sheet at all. Like PDFs, a new bank is used only when every balance adds up."""
    from analyser.excel import load_excel, sheet_text
    from analyser.new_layout import (
        CLAUDE_NOTE,
        POOL_NOTE,
        build_profile,
        fill_details,
        lacks_details,
    )
    from analyser.opening import find_opening

    outcome = _opening_looked_up(path, password, _read_known(path, password), layout_reader)
    loaded = outcome.loaded
    if loaded is None:
        return outcome
    if outcome.status == REJECTED and not safety.has_balance(top := sheet_text(path, password)) and not safety.has_entries(top):
        return refused(path.name, NOT_STATEMENT)
    note = POOL_NOTE
    if layout_reader is not None and (outcome.status == REJECTED
                                      or loaded.new_layout and lacks_details(loaded.statement)):
        try:
            hint = layout_reader.read(sheet_text(path, password))
            if hint is not None and outcome.status == REJECTED:
                again = load_excel(path, password, hint)
                if again.new_layout:  # every balance adds up
                    find_opening(again, path, password, layout_reader)
                    loaded, note = again, CLAUDE_NOTE
            elif hint is not None:
                fill_details(loaded, hint)
        except Exception:  # noqa: BLE001 - never worse than without Claude
            pass
    if (loaded.new_layout or outcome.status == REJECTED) and not _bank_named(loaded) and _claude_said_no(path, password, layout_reader):
        return refused(path.name, NOT_STATEMENT)
    if loaded.new_layout:
        loaded.suggested_profile = build_profile(loaded)
        outcome = _ok(path, loaded, note)
    if loaded.statement.columns_swapped:
        outcome.message += "\nThe file has its debit and credit headings reversed, so they were read by the balance."
    if outcome.ok:
        outcome.message += EXCEL_NOTE
    return outcome


def _repaired_known(path: Path, password: str | None, outcome: FileOutcome, layout_reader) -> FileOutcome:
    """Step 2c for a bank we know: a few entries that don't add up because of how they are printed.
    Kept only where the moved words make the balances add up; the rest is judged as before (a statement
    whose own numbers don't add up stays SUSPICIOUS: 2c never changes a number)."""
    from analyser.repair import repair
    if outcome.loaded.statement.bank == UNKNOWN:
        return outcome
    try:
        result = repair(path, password, outcome.loaded, layout_reader)
    except Exception:  # noqa: BLE001 - never worse than without it
        return outcome
    if not result.fixed:
        return outcome
    judged = _judge(path, result.loaded)
    judged.repaired = True
    return judged


def _read_new_layout(path: Path, password: str | None, layout_reader) -> FileOutcome | None:
    """Step 2a (free, our banks' settings), then 2b (Claude names the columns). None: neither worked."""
    from analyser.new_layout import (
        CLAUDE_NOTE,
        POOL_NOTE,
        build_profile,
        fill_details,
        first_page_text,
        lacks_details,
        load_new_layout,
    )
    from analyser.opening import find_opening

    def done(loaded: LoadedStatement, note: str) -> FileOutcome:
        find_opening(loaded, path, password, layout_reader)
        loaded.suggested_profile = build_profile(loaded)  # sent to the developer with the PDF
        return _ok(path, loaded, note)

    try:
        loaded = load_new_layout(path, password, with_picture=True)
        if loaded is not None:
            if lacks_details(loaded.statement) and layout_reader is not None:
                hint = layout_reader.read(first_page_text(path, password))
                if hint is not None:
                    fill_details(loaded, hint)
            return done(loaded, POOL_NOTE)
        if layout_reader is None:
            return None
        hint = layout_reader.read(first_page_text(path, password))
        loaded = load_new_layout(path, password, hint, with_picture=True) if hint is not None else None
        if loaded is not None:
            return done(loaded, CLAUDE_NOTE)
        return _repaired_new(path, password, layout_reader, hint)
    except Exception:  # never worse than the plain refusal
        return None


def _repaired_new(path: Path, password: str | None, layout_reader, hint) -> FileOutcome | None:
    """Step 2c for a new layout that nearly reads: the closest reading (a few spots off), its spots
    repaired by moving printed words. Adds up: a normal report. Still a few spots off: a report that
    lists the pages to check (those entries are printed in an unusual way; it is never called
    suspicious, since we cannot rule out our own reading of a layout we don't know)."""
    from analyser.new_layout import (
        CLAUDE_NOTE,
        POOL_NOTE,
        build_profile,
        fill_details,
        load_new_layout,
    )
    from analyser.repair import repair
    tries = [load_new_layout(path, password, with_picture=True, near_miss=True)]
    if hint is not None:
        tries.append(load_new_layout(path, password, hint, with_picture=True, near_miss=True))
    tries = [t for t in tries if t is not None]
    if not tries:
        return None
    near = min(tries, key=lambda t: len(t.check.breaks))
    result = repair(path, password, near, layout_reader, left_is_ours=True)
    loaded = result.loaded
    st = loaded.statement
    if hint is not None:
        fill_details(loaded, hint)
    if loaded is near:  # nothing kept: the spots left are still ours to show
        st.unplaced = sorted(set(st.unplaced) | {b.page_no for b in loaded.check.breaks})
    loaded.suggested_profile = build_profile(loaded) if loaded.check.ok else {}
    note = CLAUDE_NOTE if loaded.new_layout == "claude" else POOL_NOTE
    if loaded.check.ok:
        return _ok(path, loaded, note)
    if not loaded.reader_gap:
        return None
    when = f" · {st.period_from:%d %b %Y} to {st.period_to:%d %b %Y}" if st.period_from and st.period_to else ""
    gaps = len(loaded.check.breaks)
    return FileOutcome(CHECK, path.name,
                       f"{st.bank.upper()}{when} · {len(st.transactions)} entries. {gaps} of them are printed in an "
                       f"unusual way and could not be matched to the balance before them{_off_text(loaded)}; "
                       "the report lists where." + _check_by_hand(loaded), loaded)


def _opening_to_check(path: Path, loaded: LoadedStatement) -> FileOutcome:
    st = loaded.statement
    when = f" · {st.period_from:%d %b %Y} to {st.period_to:%d %b %Y}" if st.period_from and st.period_to else ""
    by_hand = _check_by_hand(loaded)  # a row the reader had to skip
    return FileOutcome(CHECK, path.name, f"{st.bank.upper()}{when} · {len(st.transactions)} entries"
                                         f"{'' if by_hand else ', all of them add up'}.\n{opening_differs(st)}\n"
                                         f"{CHECK_OPENING}{by_hand}", loaded)


def _ok(path: Path, loaded: LoadedStatement, note: str) -> FileOutcome:
    if loaded.opening_unclear:
        return _opening_to_check(path, loaded)
    st = loaded.statement
    when = f" · {st.period_from:%d %b %Y} to {st.period_to:%d %b %Y}" if st.period_from and st.period_to else ""
    return FileOutcome(OK, path.name, f"{st.bank.upper()}{when} · {len(st.transactions)} entries, every balance "
                                      f"adds up.\n{note}", loaded)


def _off_text(loaded: LoadedStatement) -> str:
    amount = gap_amount(loaded.check)
    return f" (₹{inr(amount)} off in all)" if amount else ""


def _check_by_hand(loaded: LoadedStatement) -> str:
    pages = check_pages(loaded)
    place = loaded.statement.place
    return f" Check {place if len(pages) == 1 else place + 's'} {page_list(pages)} by hand." if pages else ""


def _read_known(path: Path, password: str | None) -> FileOutcome:
    try:
        loaded = load_statement(path, password, with_picture=True, known_only=True)
    except UnknownFormat:
        return FileOutcome(REJECTED, path.name, UNKNOWN_FORMAT_MESSAGE)
    except PasswordRequired:
        return FileOutcome(NEEDS_PASSWORD, path.name, "This statement is password protected.")
    except WrongPassword:
        return FileOutcome(WRONG_PASSWORD, path.name, "That password did not open the statement.")
    except StatementError as exc:
        return FileOutcome(UNREADABLE, path.name, str(exc))
    except Exception:  # a layout we cannot even start on must not take the front door down
        return FileOutcome(UNREADABLE, path.name, "This statement could not be read.")
    return _judge(path, loaded)


def _judge(path: Path, loaded: LoadedStatement) -> FileOutcome:
    st = loaded.statement
    pages = page_list(check_pages(loaded))
    to_check = f" {st.place.title()}s to check by hand: {pages}." if pages else ""
    if st.bank == UNKNOWN:  # even when its balances add up: only banks we have a profile for go in a report
        return FileOutcome(REJECTED, path.name, UNKNOWN_FORMAT_MESSAGE, loaded)
    if loaded.supported:
        bank = st.bank.upper()
        note = (f" It took a second reading method ({loaded.second_reading}), so check names and a few entries."
                if loaded.second_reading else "")
        return FileOutcome(OK, path.name, f"{bank} · {st.period_from:%d %b %Y} to {st.period_to:%d %b %Y} · "
                                          f"{len(st.transactions)} entries, every balance adds up." + note, loaded)
    if loaded.opening_unclear:
        return _opening_to_check(path, loaded)
    if loaded.reader_gap:
        gaps = len(loaded.check.breaks)
        when = f" · {st.period_from:%d %b %Y} to {st.period_to:%d %b %Y}" if st.period_from and st.period_to else ""
        return FileOutcome(CHECK, path.name,
                           f"{st.bank.upper()}{when} · "
                           f"{len(st.transactions)} entries. {gaps or 'A few'} of them could not be matched to the "
                           f"balance before them{_off_text(loaded)}; the report lists where." + _check_by_hand(loaded), loaded)
    if loaded.suspicious:
        return FileOutcome(SUSPICIOUS, path.name,
                           "This statement does not add up.\nIt will be marked SUSPICIOUS in the report."
                           + (f"\n\n{to_check.strip()}" if to_check else ""), loaded)
    if not st.transactions:
        return FileOutcome(REJECTED, path.name, UNKNOWN_FORMAT_MESSAGE, loaded)
    return FileOutcome(REJECTED, path.name,
                       "This statement could not be read reliably (its balances do not add up on most rows), "
                       "so it was left out." + to_check, loaded)


def make_report(loaded: list[LoadedStatement], out_pdf: str | Path) -> ReportResult:
    """The report PDF for one borrower from statements that all passed `read_file`."""
    from analyser.analysis import analyse
    from analyser.report.message import report_message
    from analyser.report.render import write_report

    report = analyse(loaded)
    paths = write_report(report, Path(out_pdf))
    return ReportResult(pdf=paths["pdf"], summary=report_message(report),
                        all_checks_ok=all(c.ok for c in report.checks))
