"""analyse(): checked statements in, every report section out.

Order: combine statements per account -> check the joins -> enrich (mode, cheque,
party, lender) -> returns -> cashflow -> parties -> loans -> recurring -> cheques ->
modes -> flags -> cross-checks.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from analyser.combine import Account, Gap, combine
from analyser.enrich import enrich
from analyser.enrich.parties import PartyIndex, same_name
from analyser.fmt import inr2
from analyser.model import Statement, Transaction
from analyser.sections.cashflow import (
    CashflowSection,
    build_cashflow,
    total_daily_balances,
)
from analyser.sections.checks import Check, build_checks
from analyser.sections.cheques import build_cheque_list
from analyser.sections.flags import Flag, build_flags
from analyser.sections.loans import LenderLoan, build_loans
from analyser.sections.modes import ModeShare, build_mode_split
from analyser.sections.parties import (
    MonthParties,
    UnknownSection,
    build_month_parties,
    build_unknown,
)
from analyser.sections.recurring import RecurringRow, build_recurring
from analyser.sections.returns import ReturnsSection, build_returns
from analyser.sections.suspicion import (
    SuspiciousStatement,
    build_suspicion,
    check_by_hand_flag,
    check_pages,
    gap_amount,
    opening_differs,
    opening_flag,
    page_list,
    suspicion_flag,
)
from analyser.verify import VerifyResult, verify


@dataclass
class Report:
    statements: list  # LoadedStatement, in upload order
    accounts: list[Account]
    account_checks: list[tuple[Account, VerifyResult]]
    transactions: list[Transaction]  # all accounts, date order
    parties: PartyIndex
    returns: ReturnsSection
    cashflow: CashflowSection
    month_parties: list[MonthParties]
    unknown: UnknownSection
    loans: list[LenderLoan]
    recurring: list[RecurringRow]
    cheques: list[Transaction]
    modes_in: list[ModeShare]
    modes_out: list[ModeShare]
    flags: list[Flag] = field(default_factory=list)
    checks: list[Check] = field(default_factory=list)
    suspicious: list[SuspiciousStatement] = field(default_factory=list)

    @property
    def borrower(self) -> str:
        """The holders' names as the statements print them, each once; "" when none prints one."""
        names: list[str] = []
        for a in self.accounts:
            if a.holder and not any(same_name(a.holder, n) for n in names):
                names.append(a.holder)
        return ", ".join(names)

    @property
    def to_check(self) -> list[dict]:
        """Statements whose printed opening balance is another figure, or with entries our reader could not match to the balance before them (a reader gap,
        never suspicious): page 1 says which pages to compare with the original, instead of "Verified"."""
        out = []
        for ls in self.statements:
            if getattr(ls, "opening_unclear", False):
                pages = check_pages(ls)  # of rows the reader had to skip
                out.append({"statement_no": ls.statement.statement_no, "opening": opening_differs(ls.statement),
                            "rest": f"Also check {ls.statement.place} {page_list(pages)}." if pages
                            else "Every other balance adds up."})
            elif getattr(ls, "reader_gap", False):
                c = ls.check
                pages = check_pages(ls) or sorted({b.page_no for b in c.breaks})
                out.append({"statement_no": ls.statement.statement_no, "breaks": len(c.breaks), "rows": c.rows_checked,
                            "off_by": gap_amount(c), "pages": page_list(pages), "many_pages": len(pages) > 1, "place": ls.statement.place})
        return out

    @property
    def all_checks_ok(self) -> bool:
        return all(c.ok for c in self.checks)

    @property
    def missing(self) -> list[tuple[Account, Gap]]:
        """Days that no statement covers, though the account was used then."""
        return [(acc, gap) for acc in self.accounts for gap in acc.gaps if gap.missing]

    @property
    def missing_lines(self) -> list[str]:
        """One line for each, the same on page 1, in the message and on the website."""
        return [f"No statement was given for {gap.when}{f' (account ending {acc.account_no[-4:]})' if len(self.accounts) > 1 and acc.account_no else ''}. "
                f"The balance went from ₹{inr2(gap.before)} to ₹{inr2(gap.after)} in that time, so some entries are not in this report."
                for acc, gap in self.missing]


def _find_missing(acc: Account, joined: VerifyResult) -> None:
    """A balance that jumps exactly where no statement covers the days is no mistake of anyone: those entries were not
    given. Every other jump stays a failed check."""
    breaks = {b.index: b for b in joined.breaks}
    for gap in acc.gaps:
        b = breaks.get(gap.at)
        if b is None or b.printed is None or acc.transactions[gap.at - 1].balance is None:
            continue
        gap.before = acc.transactions[gap.at - 1].balance
        gap.after = gap.before + b.printed - b.expected
        joined.breaks.remove(b)


def analyse(loaded: list) -> Report:
    """`loaded` are LoadedStatement objects that are `reportable`: balance check passed, or a known layout
    whose numbers don't add up (reported as suspicious)."""
    for i, ls in enumerate(loaded, start=1):
        ls.statement.statement_no = i
        for t in ls.statement.transactions:
            t.statement_no = i
    accounts = combine([ls.statement for ls in loaded])
    account_checks = []
    # suspicious, or a gap our reader left (with only the opening balance to check, the entries do add up)
    suspect = {id(ls.statement) for ls in loaded if not ls.check.ok and not ls.opening_unclear}
    for acc in accounts:
        if len(acc.statements) < 2:
            continue
        joined = verify(Statement(bank=acc.bank, opening_balance=acc.opening_balance, transactions=acc.transactions))
        _find_missing(acc, joined)
        # Joins are only worth checking between statements that each add up
        if not any(id(st) in suspect for st in acc.statements):
            account_checks.append((acc, joined))

    gaps = {st.statement_no: [g for g in acc.gaps if g.missing] for acc in accounts for st in acc.statements}

    parties = enrich(accounts)
    tx = sorted((t for acc in accounts for t in acc.transactions), key=lambda t: t.date)

    printed = [p for ls in loaded for p in ls.statement.printed_returns]
    returns = build_returns(tx, printed)
    daily = total_daily_balances(accounts)
    cashflow = build_cashflow(accounts, returns.count_by_month(), daily)

    report = Report(
        statements=loaded, accounts=accounts, account_checks=account_checks, transactions=tx,
        parties=parties, returns=returns, cashflow=cashflow,
        month_parties=build_month_parties(tx), unknown=build_unknown(tx),
        loans=build_loans(tx, returns, gaps), recurring=build_recurring(tx), cheques=build_cheque_list(tx),
        modes_in=build_mode_split(tx, credit=True), modes_out=build_mode_split(tx, credit=False),
    )
    notes = [n for acc in accounts for n in acc.notes]
    report.flags = build_flags(tx, daily, returns, report.loans, notes, cashflow.total.avg_balance,
                               overdraft=any(acc.overdraft for acc in accounts))
    report.suspicious = build_suspicion(loaded)
    report.flags[:0] = ([Flag("high", suspicion_flag(s)) for s in report.suspicious]
                        + [Flag("watch", check_by_hand_flag(ls)) for ls in loaded if ls.reader_gap]
                        + [Flag("watch", opening_flag(ls)) for ls in loaded if ls.opening_unclear])
    report.checks = build_checks(report)
    return report
