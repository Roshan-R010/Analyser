"""Yes Bank's wording: what each kind of entry is, who it is with, where the cheque number is.

Only entries of a Yes Bank statement come here. Each function returns None when the entry is not
in one of the formats below, and the general rules then apply.

    UPI/ <rrn>/ From:<upi id>/ To:<upi id>/ <remark>
    FTX/ A2A/ <id>/ <ref>/ <payer>/ <code>              money moved within Yes Bank (PhonePe settlements)
    IMPS/ <name or NA>/ XXXX1234/ RRN:<rrn>/ [<ref>/] <their bank>[/ <name>/ <remark>]
    CTS CLG NUN <payee> <payee's bank>                  the borrower's cheque, paid in clearing
    CHQ PAID-<name>-<branch>                            a cheque paid at the counter
    ATW:... / ATD:...                                   cash from an ATM
    PCA:<..>:<ref>:<merchant> ... / DIFF TTUM ...       debit card purchase and its later adjustment
The 12-digit "Cheque No/ Reference No" column pads a 6-digit cheque number with six zeros.
"""
from __future__ import annotations

import re

from analyser.model import Transaction

BANK = "yesbank"

# Mode names are those of enrich.modes (which imports this module)
_MODES: list[tuple[str, re.Pattern]] = [
    # The ₹50 charged for a technical return is worded like the return itself
    ("Charges", re.compile(r"^chq return technical reasons|upgrade fee", re.I)),
    ("Return", re.compile(r"^i/\s*w chq ret|^o/\s*w chq ret|^chq retn\b", re.I)),
    ("Cash", re.compile(r"^(atw|atd|ati|csw):|^chq paid[_\- ]self\b", re.I)),
    ("Card", re.compile(r"^(pca|pcd):|^diff ttum\b", re.I)),
    ("Transfer", re.compile(r"^ftx/", re.I)),
    # Settled here so that a payee's name or a sender's remark is not read as a keyword
    ("Cheque", re.compile(r"^cts clg\b", re.I)),
    ("UPI", re.compile(r"^upi/", re.I)),
]


def mode(t: Transaction) -> str | None:
    text = re.sub(r"\s+", " ", t.description or "").strip()
    return next((name for name, pattern in _MODES if pattern.search(text)), None)


# ---------------------------------------------------------------- cheque numbers

_CHEQUE_REF = re.compile(r"^000000([1-9]\d{5})$")


def cheque_number(t: Transaction) -> str | None:
    m = _CHEQUE_REF.match((t.ref_no or "").strip())
    return m.group(1) if m else None


# ---------------------------------------------------------------- parties

_UPI = re.compile(r"^UPI/\s*\d+/\s*From:\s*(?P<payer>[^/\s]+)\s*/\s*To:\s*(?P<payee>[^/\s]+)\s*/?\s*(?P<remark>.*)$", re.I)
# "Pay To SOME CINEMA" names the merchant; "Pay to BharatPe Merchant" names nobody
_PAY_TO = re.compile(r"^pay to (?!.*\bmerchant\b)(?P<name>.*[A-Za-z]{3}.*)$", re.I)
# Ids that payment apps hand to merchants: the digits are what tells two merchants apart
_APP_ID = re.compile(r"^(vyapar|paytm|gpay-|bharatpe|boim-|pinelabs|ombk|q[\dx]{5})", re.I)
_MASK = re.compile(r"x{4,}", re.I)
_CLEARING = re.compile(r"^CTS CLG [A-Z]{3}\s+", re.I)
# The payee's bank follows their name with nothing in between
_BANK_AT_END = re.compile(
    r"\s+(TAMILNAD MERCANTILE|TAMILNADU MERCANTILE|INDUSIND|PUNJAB NATIONAL|PUNJAB AND SIND|INDIAN OVERSEAS"
    r"|KARUR VYSYA|CITY UNION|SOUTH INDIAN|UNION BANK OF INDIA|STATE BANK OF INDIA|CENTRAL BANK OF INDIA"
    r"|BANK OF (?:INDIA|BARODA|MAHARASHTRA)|HDFC|ICICI|AXIS|YES|FEDERAL|IDFC(?: FIRST)?|IDBI|KOTAK MAHINDRA"
    r"|UCO|INDIAN|CANARA|DEUTSCHE|DEVELOPMENT CREDIT|RBL|BANDHAN|DBS|KARNATAKA|CSB|DHANLAXMI|EQUITAS"
    r"|AU SMALL|HSBC|STANDARD CHARTERED)\b[A-Z .]*$", re.I)
_CARD = [re.compile(r"^(?:PCA|PCD):[^:]*:[^:]*:(?P<m>.+)$", re.I), re.compile(r"^DIFF TTUM DT:[^:]*:(?P<m>.+)$", re.I)]
# Formats in which the bank names nobody
_NAMELESS = re.compile(r"^(to clg$|funds trf to |chq deposit\b|chq paid-inward\b)", re.I)


def _core(local: str) -> str:
    return re.sub(r"-\d{1,2}$", "", local.lower())  # "-2": the same id's second, third ... account link


def _is_own(other: str, own: str) -> bool:
    """The same person's id with another number after it, the leading digits possibly masked."""
    a, b = (_core(x.split("@")[0]) for x in (other, own))
    shape = re.compile(r"^(?:\d{6}|x{6})(\d{4}-[a-z0-9]+)$")  # "9000012345-ab1c"
    x, y = shape.match(a), shape.match(b)
    return a == b or bool(x and y and x.group(1) == y.group(1))


def known_ids(descriptions: list[str]) -> set[str]:
    """Every id written in full, to give a masked one its digits back."""
    out = set()
    for d in descriptions:
        m = _UPI.match(d or "")
        if m:
            out |= {i.lower() for i in (m.group("payer"), m.group("payee")) if not _MASK.search(i.split("@")[0])}
    return out


def _unmask(upi_id: str, ids: set[str]) -> str:
    """The bank masks leading digits on some entries only. Filled in when exactly one id fits."""
    local, _, handle = upi_id.partition("@")
    m = _MASK.search(local)
    if not m:
        return upi_id
    pattern = re.compile(re.escape(local[:m.start()].lower()) + rf"\d{{{len(m.group(0))}}}"
                         + re.escape(local[m.end():].lower()) + "@" + re.escape(handle.lower()) + "$")
    found = [i for i in ids if pattern.match(i)]
    return found[0] if len(found) == 1 else upi_id


def _id_name(upi_id: str, ids: set[str]) -> str:
    local = _core(_unmask(upi_id, ids).split("@")[0])
    if _APP_ID.match(local) or re.fullmatch(r"[\dx]+", local, re.I):
        return local.upper()  # a merchant number or a phone number
    stripped = re.sub(r"(?:x{4,}|\d)[x\d._-]*$", "", local)  # "somestores9884511959" -> "somestores"
    return (stripped.rstrip("._-") if sum(c.isalpha() for c in stripped) >= 3 else local).upper()


def party(t: Transaction, ids: set[str]) -> str | None:
    """The other side's name; "" when the bank gives none, "SELF" for the borrower's own id."""
    text = re.sub(r"\s+", " ", t.description or "").strip()
    upi = _UPI.match(text)
    if upi:
        own, other = (upi.group("payer"), upi.group("payee"))
        if t.credit:
            own, other = other, own
        if _is_own(other, own):
            return "SELF"
        named = _PAY_TO.match(upi.group("remark"))
        return named.group("name").strip().upper() if named and t.debit else _id_name(other, ids)
    if _CLEARING.match(text):
        payee = _CLEARING.sub("", text)
        return _BANK_AT_END.sub("", payee).strip(" .-").upper()
    pieces = [p.strip() for p in text.split("/")]
    head = pieces[0].upper()
    if head == "FTX" and len(pieces) > 4:
        return pieces[4].upper()
    if head == "IMPS" and len(pieces) > 4:
        if pieces[1].upper() != "NA":
            return pieces[1].upper()
        return pieces[6].upper() if len(pieces) > 6 else ""
    counter = re.match(r"^CHQ PAID-(?!INWARD\b)(?P<name>[^-]+)-", text, re.I)
    if counter:
        return counter.group("name").strip().upper()
    for pattern in _CARD:
        m = pattern.match(text)
        if m:  # the merchant's name runs up to its number
            return re.split(r"\s+\S*\d", m.group("m"))[0].strip().upper()
    return "" if _NAMELESS.match(text) else None
