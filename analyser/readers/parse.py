"""Read amounts and dates written in any of the formats Indian banks use."""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal, InvalidOperation

_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
_MONTHS["sept"] = 9

# Day first always (Indian statements). Year may be 2 or 4 digits.
_DATE_PATTERNS = [
    # 01-OCT-2026, 01 Oct 2026, 01-Oct-26, 01/Oct/2026
    re.compile(r"(?<!\d)(\d{1,2})[\s\-/.]*([A-Za-z]{3,4})[a-z]*[\s\-/.,']*(\d{4}|\d{2})(?!\d)"),
    # 01-10-2026, 01/10/26, 01.10.2026
    re.compile(r"(?<!\d)(\d{1,2})[\-/.](\d{1,2})[\-/.](\d{4}|\d{2})(?!\d)"),
    # 2026-10-01
    re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)"),
    # May 1, 2026 (month first: ICICI's savings download)
    re.compile(r"\b([A-Za-z]{3,9})\.? (\d{1,2}), (\d{4})(?!\d)"),
]


def _year(y: str) -> int:
    n = int(y)
    return n + 2000 if n < 100 else n


def parse_date(text: str) -> date | None:
    """First date found in the text, or None."""
    if not text:
        return None
    for i, pat in enumerate(_DATE_PATTERNS):
        for m in pat.finditer(text):
            a, b, c = m.groups()
            try:
                if i == 0:
                    month = _MONTHS.get(b.lower()[:4]) or _MONTHS.get(b.lower()[:3])
                    if not month:
                        continue
                    return date(_year(c), month, int(a))
                if i == 1:
                    return date(_year(c), int(b), int(a))
                if i == 3:
                    month = _MONTHS.get(a.lower()[:4]) or _MONTHS.get(a.lower()[:3])
                    if not month:
                        continue
                    return date(int(c), month, int(b))
                return date(int(a), int(b), int(c))
            except ValueError:
                continue
    return None


_AMOUNT = re.compile(r"^(\(?)(-?)([\d,]*\d(?:\.\d+)?)(\)?)\s*(cr|dr)?\.?$", re.I)


def parse_amount(text: str) -> Decimal | None:
    """Parse '1,00,000.50', '-', '0.00', '(500.00)', '1,234.00 Cr', '₹ 67058.89'.

    Returns None when the text is not an amount. A blank or '-' is zero.
    A trailing 'Dr' or brackets make it negative (used for overdrawn balances).
    """
    if text is None:
        return None
    t = text.replace("−", "-").replace("–", "-")  # typographic minus / en dash
    t = t.replace("₹", "").replace("INR", "").replace("Rs.", "").replace("Rs", "")
    t = re.sub(r"\s+", " ", t).strip()
    if t in ("", "-", "--", "—"):
        return Decimal("0.00")
    t = t.replace(" ", "")
    t = re.sub(r"(?i)\((cr|dr)\)$", r"\1", t)  # Union Bank: "21500.0(Cr)"
    t = re.sub(r"(?i)^(cr|dr)\.?([\d,]*\.?\d+)$", r"\2\1", t)  # the side first: "Cr 10000", "DR10,000.00"
    t = re.sub(r"^([\d,]*\.?\d+)-$", r"-\1", t)  # a trailing minus: "10000.00-" (an overdrawn balance)
    t = re.sub(r"(?i)(cr|dr)\.?$", r" \1", t)
    # Some banks drop the leading zero: ".00", "-.50"
    t = re.sub(r"^(\(?-?)\.(\d)", r"\g<1>0.\2", t)
    m = _AMOUNT.match(t)
    if not m:
        return None
    open_b, minus, digits, close_b, side = m.groups()
    if digits.replace(",", "").count(".") > 1:
        return None
    try:
        value = Decimal(digits.replace(",", "")).quantize(Decimal("0.01"))
    except InvalidOperation:  # also more digits than any amount has: several numbers run together
        return None
    negative = bool(minus) or (open_b and close_b) or (side and side.lower() == "dr")
    return -value if negative else value


def amount_side(text: str) -> str:
    """'dr', 'cr' or '' from a Dr/Cr marker in the text."""
    m = (re.search(r"\b(dr|cr|debit|credit|d|c)\b\.?", text or "", re.I)
         or re.search(r"\d(dr|cr)\.?$|^(?:\s*)(dr|cr)(?=\d)", (text or "").strip(), re.I))  # stuck on: "10000cr", "CR10000"
    if not m:
        return ""
    word = next(g for g in m.groups() if g)
    return "dr" if word.lower().startswith("d") else "cr"


def find_dates(text: str) -> list[date]:
    """Every date in the text, in the order they appear."""
    found: list[tuple[int, date]] = []
    taken: list[tuple[int, int]] = []
    for pat in _DATE_PATTERNS:
        for m in pat.finditer(text or ""):
            if any(a < m.end() and m.start() < b for a, b in taken):
                continue
            d = parse_date(m.group(0))
            if d:
                found.append((m.start(), d))
                taken.append((m.start(), m.end()))
    return [d for _, d in sorted(found)]
