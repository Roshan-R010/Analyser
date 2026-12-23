"""Made-up statements that print their opening balance in every place we could think of. Used by
test_opening.py (Claude faked, free) and tools/try_opening.py (the real Claude, behind a rupee cap).

Everyone and every number is invented. The account really starts with 40,000.00 in all of them."""
from __future__ import annotations

from dataclasses import dataclass

HOLDER, TOWN = "SIVAKUMAR ARUMUGAM", "Vellalar Nagar"
KNOWN = "Kotak Mahindra Bank, IFSC KKBK0001234"  # a bank we have a profile for
NEW = "Karnataka Bank Ltd, IFSC KARB0000123"  # one we don't

ENTRIES = [("01/02/2026", "UPI/1111/RAMESH", "5,000.00", "", "35,000.00"),
           ("01/02/2026", "UPI/2222/KUMAR STORES", "", "2,500.00", "37,500.00"),
           ("01/02/2026", "NEFT-SUPPLIER ONE", "4,000.00", "", "33,500.00"),
           ("05/02/2026", "CASH DEPOSIT", "", "1,500.00", "35,000.00"),
           ("09/02/2026", "ATM WDL 22", "1,000.00", "", "34,000.00"),
           ("14/02/2026", "IMPS/3333/VELAN", "", "750.00", "34,750.00"),
           ("20/02/2026", "RENT FEBRUARY", "6,000.00", "", "28,750.00"),
           ("26/02/2026", "UPI/4444/MEENA", "", "250.00", "29,000.00")]
BROKEN = [*ENTRIES[:4], ("09/02/2026", "ATM WDL 22", "1,000.00", "", "34,900.00"), *ENTRIES[5:]]
FIRST_EDITED = [("01/02/2026", "UPI/1111/RAMESH", "500.00", "", "35,000.00"), *ENTRIES[1:]]


@dataclass
class Case:
    name: str
    want: str  # ok: free · claude: ok once Claude points at it · check: "check the opening balance" · suspicious
    head: str = ""  # above the table
    row: tuple | None = None  # first row of the table
    foot: str = ""  # under the table
    last: str = ""  # on a page of its own at the end
    entries: list | None = None
    real: str = "40,000.00"  # the figure Claude has to point at


def _box(*cells: tuple[str, str]) -> str:
    """A summary with its labels on one line and its figures on the line under them."""
    return ("<table style='width:100%'><tr>" + "".join(f"<td>{a}</td>" for a, _ in cells) + "</tr><tr>"
            + "".join(f"<td>{b}</td>" for _, b in cells) + "</tr></table>")


CASES = [
    Case("above the table", "ok", head="<p>Opening Balance: 40,000.00</p>"),
    Case("not printed at all", "ok"),
    Case("first row of the table, with a date", "ok", row=("01/02/2026", "OPENING BALANCE", "", "", "40,000.00")),
    Case("first row of the table, no date", "ok", row=("", "Opening Balance", "", "", "40,000.00")),
    Case("under the table", "ok", foot="<p>Opening Balance: 40,000.00</p>"),
    Case("on the last page", "ok", last="<p>Opening Balance: 40,000.00</p>"),
    Case("after the first entries, like TMB", "ok", row=("", "Opening Balance", "", "", "33,500.00")),
    Case("after the first entries, with a date", "ok", row=("01/02/2026", "OPENING BALANCE", "", "", "33,500.00")),
    Case("after the first entry, above the table", "ok", head="<p>Opening Balance: 35,000.00</p>"),
    Case("summary box, closing figure first", "claude",
         head=_box(("Closing Balance", "29,000.00"), ("Opening Balance", "40,000.00"))),
    Case("summary box, limit figure first", "claude",
         head=_box(("Drawing Limit", "1,00,000.00"), ("Uncleared Amount", "0.00"), ("Opening Balance", "40,000.00"))),
    Case("day the account was opened above, real one under the table", "claude",
         head="<p>Account opening balance 500.00 on 12/03/2019</p>",
         foot="<p>Balance at the start of this period: 40,000.00</p>"),
    Case("another figure above, real one on the last page", "claude", head="<p>Opening Balance: 0.00</p>",
         last="<p>Statement summary</p>" + _box(("Balance brought forward", "40,000.00"), ("Closing", "29,000.00"))),
    Case("side by side with the day the account was opened", "claude",
         head="<table style='width:100%'><tr><td>Account Opening Balance</td><td>1,000.00</td>"
              "<td>Balance as on 01/02/2026</td><td>40,000.00</td></tr></table>"),
    Case("called previous balance, among other figures", "claude", 
         head="<p>Opening Balance: 10,000.00</p>" + _box(("Previous Balance", "40,000.00"), ("Deposits", "5,000.00"), ("Withdrawals", "16,000.00"),
                   ("Current Balance", "29,000.00"))),
    Case("after the first entries like TMB, with another figure above", "claude", real="33,500.00",
         head="<p>Opening Balance: 0.00</p>", foot="<p>Balance at the start of this period: 33,500.00</p>"),
    Case("after the first entries like TMB, in a summary box", "claude", real="37,500.00",
         head=_box(("Closing Balance", "29,000.00"), ("Opening Balance", "37,500.00"))),
    Case("after the first entries like TMB, real one on the last page", "claude", real="33,500.00",
         head="<p>Opening Balance: 0.00</p>",
         last="<p>Statement summary</p>" + _box(("Balance brought forward", "33,500.00"), ("Closing", "29,000.00"))),
    Case("after the first entries like TMB, beside the day the account was opened", "claude", real="35,000.00",
         head="<table style='width:100%'><tr><td>Account Opening Balance</td><td>1,000.00</td>"
              "<td>Balance as on 01/02/2026</td><td>35,000.00</td></tr></table>"),
    Case("after the first entries like TMB, called previous balance", "claude", real="37,500.00",
         head="<p>Opening Balance: 10,000.00</p>" + _box(("Previous Balance", "37,500.00"), ("Deposits", "5,000.00"),
                                                         ("Withdrawals", "16,000.00"), ("Current Balance", "29,000.00"))),
    Case("like TMB, but the figure Claude finds fits nothing either", "check", real="36,200.00",
         head="<p>Opening Balance: 0.00</p>", foot="<p>Balance at the start of this period: 36,200.00</p>"),
    Case("like TMB, but an entry is off too", "suspicious", real="33,500.00", entries=BROKEN,
         head="<p>Opening Balance: 0.00</p>", foot="<p>Balance at the start of this period: 33,500.00</p>"),
    Case("matches nothing, above the table", "check", head="<p>Opening Balance: 41,234.00</p>"),
    Case("matches nothing, in the table", "check", row=("01/02/2026", "OPENING BALANCE", "", "", "41,234.00")),
    Case("first entry changed", "check", head="<p>Opening Balance: 40,000.00</p>", entries=FIRST_EDITED),
    Case("matches nothing and an entry is off", "suspicious", head="<p>Opening Balance: 41,234.00</p>",
         entries=BROKEN),
    Case("matches nothing and a total is off", "suspicious", head="<p>Opening Balance: 41,234.00</p>",
         foot="<p>Total Debits: 99,000.00</p>"),
]


def make_excel(path):
    """The same account as an Excel file: "Opening Balance" is another figure, "Balance B/F" the real one."""
    import openpyxl
    book = openpyxl.Workbook()
    for row in ([KNOWN], ["Account Name", HOLDER], ["Account Number", "123456789012"], ["Opening Balance", "0.00"],
                ["Balance B/F", "40,000.00"], [], ["Date", "Particulars", "Withdrawals", "Deposits", "Balance"],
                *([d, what, *(float(x.replace(",", "")) if x else None for x in money)] for d, what, *money in ENTRIES)):
        book.active.append(row)
    book.save(path)
    return path


def html(case: Case, bank_line: str = KNOWN) -> str:
    rows = ([case.row] if case.row else []) + (case.entries or ENTRIES)
    head = "".join(f"<th>{h}</th>" for h in ("Date", "Particulars", "Withdrawals", "Deposits", "Balance"))
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>" for row in rows)
    last = f"<div style='page-break-before: always'>{case.last}</div>" if case.last else ""
    return f"""<html><body style="font: 10px Arial">
<p>{bank_line}</p><p>Customer Name: {HOLDER}</p><p>14 {TOWN}, Katpadi</p><p>A/c No: 123456789012</p>
<p>Statement period: 01/02/2026 to 28/02/2026</p>{case.head}
<table style="border-collapse: collapse; width: 100%; text-align: left"><tr>{head}</tr>{body}</table>
{case.foot}<p>End of statement</p>{last}</body></html>"""
