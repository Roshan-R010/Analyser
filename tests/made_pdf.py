"""Small PDFs made by hand, for files that are not statements and files that mean harm. Invented text only."""
from __future__ import annotations

import zlib
from pathlib import Path


def pdf(path: Path, pages: list[list[tuple[int, int, str]]], extra: list[bytes] = (), catalog: bytes = b"",
        image: bool = False) -> Path:
    """pages: the words of each page as (x, y from the top, text). extra: objects 100, 101... catalog: more of its entries."""
    objects: dict[int, bytes] = {1: b"<</Type/Catalog/Pages 2 0 R" + catalog + b">>", 3: b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"}
    if image:
        objects[4] = stream(b"\x00" * 100, b"/Type/XObject/Subtype/Image/Width 10/Height 10/BitsPerComponent 8/ColorSpace/DeviceGray")
    kids = []
    for n, words in enumerate(pages):
        body = b"q 595 0 0 842 0 0 cm /I Do Q\n" if image else b""
        for x, y, text in words:
            shown = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            body += f"BT /F 9 Tf {x} {842 - y} Td ({shown}) Tj ET\n".encode("latin-1")
        page, content = 10 + 2 * n, 11 + 2 * n
        objects[page] = (f"<</Type/Page/Parent 2 0 R/MediaBox[0 0 595 842]/Contents {content} 0 R/Resources<</Font<</F 3 0 R>>"
                         + ("/XObject<</I 4 0 R>>" if image else "") + ">>>>").encode()
        objects[content] = stream(body)
        kids.append(f"{page} 0 R")
    objects[2] = f"<</Type/Pages/Kids[{' '.join(kids)}]/Count {len(kids)}>>".encode()
    objects.update({100 + i: e for i, e in enumerate(extra)})
    out, at = b"%PDF-1.4\n", {}
    for n in sorted(objects):
        at[n] = len(out)
        out += f"{n} 0 obj\n".encode() + objects[n] + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 1\n0000000000 65535 f \n" + b"".join(f"{n} 1\n{at[n]:010d} 00000 n \n".encode() for n in sorted(at))
    path.write_bytes(out + f"trailer\n<</Size {max(objects) + 1}/Root 1 0 R>>\nstartxref\n{xref}\n%%EOF\n".encode())
    return path


def stream(data: bytes, entries: bytes = b"") -> bytes:
    packed = zlib.compress(data)
    return b"<<" + entries + f"/Filter/FlateDecode/Length {len(packed)}>>\nstream\n".encode() + packed + b"\nendstream"


def lines(*rows: str, top: int = 60) -> list[tuple[int, int, str]]:
    return [(60, top + 18 * i, r) for i, r in enumerate(rows)]


LETTER = lines("Dear Sir,", "Thank you for your visit to our shop on the 4th of May.", "We hope to see you and your family again soon.",
               "The next sale is in the first week of June.", "With regards, the manager")
HEADINGS = ("Date", "Particulars", "Debit", "Credit", "Balance")
XS = (60, 130, 290, 370, 450)


def table(top_line: str, rows: list[tuple], headings=HEADINGS) -> list[tuple[int, int, str]]:
    out = [(60, 50, top_line)] + [(x, 90, h) for x, h in zip(XS, headings, strict=True)]
    for i, row in enumerate(rows):
        out += [(x, 110 + 18 * i, cell) for x, cell in zip(XS, row, strict=True) if cell]
    return out


def bill_rows(adds_up: bool) -> list[tuple]:
    """A shop's page that looks like a statement: dates, debit, credit and a balance."""
    total, out = 50000, []
    for d in range(1, 15):
        amount = 1000 + 37 * d
        total -= amount
        out.append((f"{d:02d}/04/2026", "Steel rods", f"{amount:,}.00", "", f"{total if adds_up else 900 + d * 137:,}.00"))
    return out
