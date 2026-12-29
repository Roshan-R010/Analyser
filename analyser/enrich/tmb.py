"""Tamilnad Mercantile Bank's wording: what each kind of entry is and who it is with.

Only entries of a TMB statement come here. Each function returns None when the entry is not in one
of the formats below, and the general rules then apply.

    IWCLG-<payee>                          the borrower's cheque, paid in clearing
    MBank/<ref>/Tr by <payer>              mobile banking transfer in
    MBank/<ref>/Tr To <payee>/Transfer     mobile banking transfer out
    <n>/TR/IBO/<name>                      transfer at a branch (with a cheque number when paid by cheque)
    TR/<branch>/<name>                     transfer at a branch
    Std Ins to <account>                   standing instruction to another account
    MNDTREGCHRG<date><lender>              mandate registration / cancellation fee
    MNDTCANCLCHRG<date><lender>
    TO/CHQ BOOK ISSUE, DUPLICATE STATEMENT bank fees
"""
from __future__ import annotations

import re

from analyser.model import Transaction

BANK = "tmb"

# Mode names are those of enrich.modes (which imports this module)
_FEES = re.compile(r"^mndt(reg|cancl)chrg|^to/chq book issue$|^duplicate statement$", re.I)
_CLEARING = re.compile(r"^IWCLG-\s*(?P<name>.+)$", re.I)
_MBANK = re.compile(r"^MBank/\d+/Tr (?:by|to)\s+(?P<name>[^/]+?)\s*(?:/\s*Transfer)?$", re.I)
_BRANCH_TR = re.compile(r"^(?:\d+/)?TR/[A-Z]+/(?:[A-Z]+/)?(?P<name>[^/]+)$", re.I)
_STANDING = re.compile(r"^Std Ins to\s+(?P<acct>\d{6,})$", re.I)


def _text(t: Transaction) -> str:
    return re.sub(r"\s+", " ", t.description or "").strip()


def _has_cheque(t: Transaction) -> bool:
    return bool((t.cheque_no or "").strip().strip("0"))


def mode(t: Transaction) -> str | None:
    text = _text(t)
    if _FEES.search(text):
        return "Charges"
    if _CLEARING.match(text):
        return "Cheque"
    if _MBANK.match(text) or _STANDING.match(text):
        return "Transfer"
    if _BRANCH_TR.match(text):
        return "Cheque" if _has_cheque(t) else "Transfer"
    return None


def party(t: Transaction) -> str | None:
    """The other side's name; "" when the bank gives none."""
    text = _text(t)
    for pattern in (_CLEARING, _MBANK, _BRANCH_TR):
        m = pattern.match(text)
        if m:
            return m.group("name").strip(" .").upper()
    m = _STANDING.match(text)
    if m:
        return f"A/C {m.group('acct')}"
    return None
