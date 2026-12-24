"""A made-up 3-page statement (32 entries) with the problems real banks gave us, each of which can be switched on:
entries cut by the page break, rounded amounts, (Cr)/(Dr) or a minus, amounts off their row, "Carried forward",
a summary box under the table, an opening balance printed after the first entries. Written as a PDF by hand, so
every word sits exactly where it is put. Everyone and every number is invented."""
from __future__ import annotations

from datetime import date
from decimal import ROUND_HALF_UP
from decimal import Decimal as D

from pdfminer.fontmetrics import FONT_METRICS
W = FONT_METRICS["Helvetica"][1]
def width(s, z): return sum(W.get(c, 556) for c in s) * z / 1000

class Page:
    def __init__(self): self.ops = []
    def text(self, x, top, s, z=8, right=False):
        if right: x -= width(s, z)
        s = s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        self.ops.append(f"BT /F1 {z} Tf {x:.2f} {842 - top - z:.2f} Td ({s}) Tj ET")
    def line(self, y): self.ops.append(f"0.4 w 36 {842 - y:.2f} m 560 {842 - y:.2f} l S")

def save(pages, path):
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", "", "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for p in pages:
        body = "\n".join(p.ops)
        objs.append(f"<< /Length {len(body)} >>\nstream\n{body}\nendstream")
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 3 0 R >> >> /Contents {len(objs)} 0 R >>")
        kids.append(f"{len(objs)} 0 R")
    objs[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>"
    out, at = "%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        at.append(len(out)); out += f"{i} 0 obj\n{o}\nendobj\n"
    x = len(out)
    out += f"xref\n0 {len(objs)+1}\n0000000000 65535 f \n" + "".join(f"{a:010d} 00000 n \n" for a in at)
    path.write_bytes((out + f"trailer << /Size {len(objs)+1} /Root 1 0 R >>\nstartxref\n{x}\n%%EOF").encode("latin-1"))

def inr(x):
    s = f"{abs(x):.2f}"; a, b = s.split("."); h, t = a[:-3], a[-3:]
    g = []
    while h: g.insert(0, h[-2:]); h = h[:-2]
    return ("-" if x < 0 else "") + ",".join([*g, t]) + "." + b

START = D("84250.37")
RAW = [  # day, what (one or two lines), amount (+ in), how far the amounts sit from their row
 (1, "UPI/661094252092/KANNAN G", "-1500.24", 0), (1, "UPI/143962005599/SELVI|STORES/CNRB/Payment", "2300.48", 5), (1, "NEFT-VELAN TRADERS", "-12000.33", -5),
 (1, "ATM WDL KATPADI", "-2000.00", 0), (2, "UPI/984988376307/MEENA R", "450.72", 7), (3, "NACH/BAJAJ FINANCE LTD/EMI|LOAN 4471", "-6215.68", 0),
 (4, "IMPS/P2A/3333/ARUL TRADERS", "18250.91", -7), (5, "CASH DEPOSIT", "25000.00", 0), (6, "CHQ PAID 000123 RAVI KUMAR", "-9000.00", 5), (7, "SMS CHARGES", "-17.70", 0),
 (8, "UPI/661044662821/GANGATHARAN|D/HDFC/UPI", "3300.15", 14), (9, "UPI/555444/PETROL BUNK", "-1200.56", 0),
 (10, "NEFT-LAKSHMI AGENCIES", "41000.62", 0), (11, "UPI/7788/MILK", "-96.76", -5), (12, "CHQ RETURN 000124 FUNDS INSUFFICIENT", "-590.00", 0), (13, "RTGS-SRI VELAN METALS", "200000.00", 5),
 (14, "TRF TO RENT ACCOUNT|FEBRUARY", "-15000.00", 0), (15, "UPI/8899/KUMAR", "-745.33", 7), (16, "UPI/9900/RAJA", "1234.56", 0), (17, "NACH/HDFC BANK LTD/EMI", "-22340.44", -7),
 (18, "CASH WDL SELF", "-50000.00", 0), (18, "UPI/1212/TEA SHOP", "-60.28", 5), (19, "NEFT-ANBU & CO", "9875.95", 0),
 (20, "UPI/3434/MURUGAN|STORES/IOBA/UPI", "-4321.09", 0), (21, "IMPS/P2A/4545/DEVI", "7000.07", -5), (22, "ELECTRICITY BILL", "-3456.78", 0), (23, "UPI/5656/SALES", "2222.22", 7), (24, "UPI/6767/SALES", "3333.33", 0),
 (25, "CHQ PAID 000125 MANI", "-8000.00", 5), (26, "INTEREST CREDIT", "312.49", 0), (27, "UPI/7878/GAS", "-1103.50", 0), (28, "UPI/8989/SALES", "5150.84", -5)]
HEAD = ["Txn Date", "Narration", "Cheque/Ref", "Amount(Rs.)", "Balance(Rs.)"]
def side(x): return "(Cr)" if x >= 0 else "(Dr)"
def heading(p, y):
    p.line(y)
    for x, h, r in ((40, HEAD[0], 0), (110, HEAD[1], 0), (300, HEAD[2], 0), (440, HEAD[3], 1), (552, HEAD[4], 1)): p.text(x, y + 6, h, 8, r)
    p.line(y + 20); return y + 20

CUT = (11, 23)  # the entries at the foot of page 1 and page 2


def entries() -> list[tuple]:
    """(date, what, signed amount, balance after it, how far its amounts sit from its row)"""
    out, bal = [], START
    for day, what, amount, off in RAW:
        bal += D(amount)
        out.append((date(2026, 2, day), what, D(amount), bal, off))
    return out


def build(path, sign="(Cr)", decimals=2, cut=True, carried=False, box=False, other_opening=False, shifts=(), date_once=False, ditto=""):
    """sign: "(Cr)" beside each amount, or "-" for money out. decimals: 2, 1 or 0 on the amounts (balances always 2).
    shifts: which of the offsets in RAW are used. date_once: the date only on the first entry of each day, `ditto` on
    the others."""
    rows, pages, p = entries(), [], Page()
    pages.append(p)

    def figure(x):
        text = inr(abs(x).quantize(D(1).scaleb(-decimals), ROUND_HALF_UP))
        text = text if decimals == 2 else text[:-1] if decimals == 1 else text[:-3]
        return ("-" if x < 0 else "") + text if sign == "-" else text + side(x)

    def balance(x):
        return inr(x) + ("" if sign == "-" else side(x))

    def forward(label, y, value):
        p.text(110, y, label)
        p.text(552, y, balance(value), 8, True)

    p.text(40, 30, "Nilgiri Peoples Bank Ltd", 13)
    p.text(40, 50, "Branch : KATPADI   IFSC : NPBL0000123")
    p.text(40, 64, "Customer Name : PONNUSAMY TEXTILES")
    p.text(40, 92, "Account No : 510210099887766")
    p.text(300, 80, "Statement Period : 01-02-2026 to 28-02-2026")
    if other_opening:
        p.text(300, 104, "Account opened 12-03-2019 with Opening Balance 500.00")
    y = heading(p, 116)
    for i, (day, what, amount, bal, off) in enumerate(rows):
        words, off = what.split("|"), off if off in shifts else 0
        turn = i in CUT
        if turn and not cut:  # the page turns between two entries
            if carried:
                forward("Carried forward", y + 6, rows[i - 1][3])
            p = Page()
            pages.append(p)
            y = heading(p, 60)
        mid = y + 9
        same_day = date_once and i and rows[i - 1][0] == day
        p.text(40, mid, ditto if same_day else f"{day:%d-%b-}".upper() if turn and cut else f"{day:%d-%m-%Y}")
        for k, w in enumerate(words):
            p.text(110, mid + (k * 10 - 5 if len(words) == 2 else 0), w)
        if turn and cut:  # the year and the figures are on the next page
            if carried:
                forward("Carried forward", y + 32, rows[i - 1][3])
            p.text(270, 815, f"Page {len(pages)} of 3")
            p = Page()
            pages.append(p)
            p.text(40, 42, "Account No : 510210099887766")
            y = heading(p, 60)
            if carried:
                forward("Brought forward", y + 6, rows[i - 1][3])
                y += 20
            mid, off = y + 9, 0
            p.text(40, mid, "2026")
        p.text(440, mid + off, figure(amount), 8, True)
        p.text(552, mid + off, balance(bal), 8, True)
        y += 26
        p.line(y)
    if box:  # "brought forward" is the balance after the first three entries, as TMB prints it
        for x, label, value in ((110, "Balance brought forward", inr(rows[2][3])), (300, "Entries", str(len(rows))),
                                (440, "Drawing limit", "1,00,000.00"), (552, "Available", inr(rows[-1][3]))):
            p.text(x, y + 5, label, 8, x > 400)
            p.text(x, y + 17, value, 8, x > 400)
    p.text(40, y + 60, "This is a computer generated statement")
    p.text(270, 815, "Page 3 of 3")
    save(pages, path)
    return path
