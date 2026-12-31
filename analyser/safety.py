"""The first look at a PDF from a stranger: may we open it, is it a scan, is it a statement at all? Free: Claude is not asked.

    look(path, password)        -> "" (go on), UNSAFE, SCAN or NOT_STATEMENT
    look_apart(path, password)  -> the same from a process of its own, with a time and memory limit and none of our keys
    extras(path, password)      -> scripts and attachments in it (some banks do send a script: such a file is read)
    clean_copy(src, password, dest) -> a copy without those, for the owner, whose PDF program would run them

Refused only when it is plain; in doubt "" and the reader goes on (balances, then Claude). Measured on 31 Dec 2026 on every
real statement we have: none refused. The largest stream in them opens to 5 MB, a whole file to 11 MB.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import zlib
from itertools import islice
from pathlib import Path

from pdfminer.pdftypes import PDFObjRef, PDFStream
from pdfminer.psparser import PSLiteral

from analyser import engine
from analyser.detect import UNKNOWN, detect_bank
from analyser.unlock import StatementError, open_statement

log = logging.getLogger(__name__)

UNSAFE, SCAN, NOT_STATEMENT = "unsafe", "scan", "not_statement"

MAX_STREAM = 100 * 2**20  # what one stream may open to
MAX_ALL = 400 * 2**20  # and all of them together
MAX_OBJECTS = 1_000_000
SLOW_FILTERS = 2 * 2**20  # packed bytes: the other ways of packing are opened by slow code that has no limit
SECONDS = 60
MEMORY = 1024 * 2**20
SCAN_LETTERS = 60  # a page with fewer has no text of its own: "Scanned by CamScanner", a page number

_DATE = re.compile(r"\b\d{1,2}[-/. ](?:\d{1,2}|[A-Za-z]{3,9})[-/. ,]+\d{2,4}\b|\b\d{4}-\d\d-\d\d\b")
_MONEY = re.compile(r"\d[\d,]*\.\d\d\b")
_BALANCE = re.compile(r"balance|\bbal\b", re.I)
_COMMON = re.compile(r"\b(?:the|and|of|to|for|date|name|account|page|no|number|total|from|bank|amount|is|in)\b", re.I)


class Harmful(Exception):
    pass


def look(path: str | Path, password: str | None = None) -> str:
    try:
        with open_statement(path, password) as pdf:
            _check_objects(pdf.doc)
            return _what_is_it(pdf)
    except (Harmful, MemoryError, RecursionError):
        return UNSAFE
    except StatementError:  # locked, or no PDF: the reader says what is wrong with it
        return ""
    except Exception as e:  # noqa: BLE001 - a PDF we cannot look through is judged by the reader, as before
        log.info("first look stopped: %s", type(e).__name__)
        return ""


# ---------------------------------------------------------------- is it a statement?

def _what_is_it(pdf) -> str:
    n = len(pdf.pages)
    if n > engine.MAX_PAGES:  # the reader refuses it, with words saying what to do
        return ""
    seen = []
    for i in sorted({0, 1, 2, n - 1} & set(range(n))):
        text = pdf.pages[i].extract_text() or ""
        if has_balance(text) and _MONEY.search(text):
            return ""
        seen.append(text)
    if max(len(re.sub(r"\s", "", t)) for t in seen) < SCAN_LETTERS:
        return SCAN
    text = "\n".join(seen)
    if "(cid:" in text or len(_COMMON.findall(text)) < 3:  # a font whose letters we do not get: we cannot tell
        return ""
    dates, money = len(_DATE.findall(text)), len(_MONEY.findall(text))
    if has_entries(text) or dates >= 10 and money >= 20:  # a table of entries, whatever its headings say
        return ""
    if has_balance(text) and (dates or money > 1 or detect_bank(pdf).bank != UNKNOWN):
        return ""
    return NOT_STATEMENT


def has_entries(text: str) -> bool:
    """Lines with a date, an amount and what is left. A bank can head that column "Left" or "Running Total"."""
    return sum(bool(_DATE.search(line)) and len(_MONEY.findall(line)) >= 2 for line in text.splitlines()) >= 2


def has_balance(text: str) -> bool:
    """Nearly every statement prints this word: in its table, or beside the opening figure. Also printed "B A L A N C E"."""
    return bool(_BALANCE.search(text) or "balance" in re.sub(r"\s", "", text).lower())


# ---------------------------------------------------------------- does it mean harm?

def _objects(doc):
    ids = {i for xref in doc.xrefs for i in islice(xref.get_objids(), MAX_OBJECTS + 1)}
    if len(ids) > MAX_OBJECTS:
        raise Harmful
    for i in ids:
        try:
            yield doc.getobj(i)
        except (MemoryError, RecursionError):
            raise
        except Exception:  # noqa: BLE001, S112 - a damaged object: real files have them
            continue


def _dicts(obj, depth: int = 8):
    """This object's own dictionaries, not those it points at: they are objects themselves."""
    if isinstance(obj, PDFStream):
        obj = obj.attrs
    if isinstance(obj, PDFObjRef) or not depth:
        return
    if isinstance(obj, dict):
        yield obj
        obj = list(obj.values())
    if isinstance(obj, list):
        for x in obj:
            yield from _dicts(x, depth - 1)


def _name(x) -> str:
    return str(x.name) if isinstance(x, PSLiteral) else ""


def _check_objects(doc) -> None:
    total = 0
    for obj in _objects(doc):
        if any(_name(d.get("S")) == "Launch" for d in _dicts(obj)):  # starts a program
            raise Harmful
        if isinstance(obj, PDFStream) and _name(obj.attrs.get("Subtype")) != "Image":  # pictures are never opened by us
            total += _opened_size(obj)
            if total > MAX_ALL:
                raise Harmful


def _opened_size(stream: PDFStream) -> int:
    """How large it becomes, without ever holding more than the limit."""
    data = stream.rawdata or b""
    if stream.decipher:
        data = stream.decipher(stream.objid, stream.genno, data, stream.attrs)
    filters = [str(getattr(f, "name", f)) for f, _ in stream.get_filters()]
    for f in filters:
        if f in ("FlateDecode", "Fl"):
            try:
                data = zlib.decompressobj().decompress(data, MAX_STREAM + 1)
            except zlib.error:
                return len(data)
            if len(data) > MAX_STREAM:
                raise Harmful
        elif f in ("LZWDecode", "LZW", "RunLengthDecode", "RL"):
            if len(data) > SLOW_FILTERS:
                raise Harmful
            return len(data)
        elif f in ("ASCII85Decode", "A85", "ASCIIHexDecode", "AHx"):
            if len(filters) > 1:
                data = _plain(f, data)
        else:
            return len(data)
    return len(data)


def _plain(name: str, data: bytes) -> bytes:
    from pdfminer.ascii85 import ascii85decode, asciihexdecode
    return ascii85decode(data) if name in ("ASCII85Decode", "A85") else asciihexdecode(data)


# ---------------------------------------------------------------- in a process of its own

_START = "import sys; sys.path.insert(0, sys.argv[1]); from analyser.safety import main; main()"


def look_apart(path: str | Path, password: str | None = None) -> str:
    env = {k: os.environ[k] for k in ("SYSTEMROOT",) if k in os.environ}  # Windows cannot start Python without it
    try:
        done = subprocess.run([sys.executable, "-I", "-c", _START, str(Path(__file__).resolve().parents[1])],
                              input=json.dumps([str(Path(path).resolve()), password]).encode(), env=env, capture_output=True,
                              timeout=SECONDS, check=False)
        said, end = done.stdout, str(done.returncode)
    except subprocess.TimeoutExpired as e:
        said, end = e.stdout or b"", "too late"
    except OSError as e:
        said, end = b"", type(e).__name__
    ready, _, answer = said.partition(b"\n")
    if ready.strip() != b"ready":  # our own problem, not the file's: `look` in the reader still checks it
        log.error("the first look could not start (%s)", end)
        return ""
    try:
        found = json.loads(answer)
    except ValueError:  # it broke the process that opened it, or kept it busy
        log.warning("the first look did not finish (%s)", end)
        return UNSAFE
    return found if found in (UNSAFE, SCAN, NOT_STATEMENT) else ""


def main() -> None:
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (MEMORY, MEMORY))
        resource.setrlimit(resource.RLIMIT_CPU, (SECONDS, SECONDS))
        resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
        resource.setrlimit(resource.RLIMIT_NPROC, (0, 0))
    except (ImportError, ValueError, OSError):  # Windows, or a server with stricter limits than ours
        pass
    path, password = json.load(sys.stdin)
    print("ready", flush=True)
    sys.stdout.write(json.dumps(look(path, password)))


# ---------------------------------------------------------------- the owner's copy

def extras(path: str | Path, password: str | None = None) -> set[str]:
    """Scripts, attachments and programs in it. A file that cannot be opened has none we know of."""
    found = set()
    try:
        with open_statement(path, password) as pdf:
            for obj in [pdf.doc.catalog, *_objects(pdf.doc)]:
                for d in _dicts(obj):
                    if _name(d.get("S")) in ("JavaScript", "Launch"):
                        found.add(_name(d.get("S")))
                    if "EF" in d or _name(d.get("Type")) == "EmbeddedFile":
                        found.add("EmbeddedFile")
    except StatementError:
        pass
    return found


def clean_copy(src: str | Path, password: str | None, dest: str | Path) -> bool:
    """Only the pages, without links and notes. False: something is still in it, so it must not be sent."""
    import pypdfium2 as pdfium
    import pypdfium2.raw as raw
    old = pdfium.PdfDocument(str(src), password=password or None)
    new = pdfium.PdfDocument.new()
    try:
        new.import_pages(old)
        for page in new:
            while raw.FPDFPage_GetAnnotCount(page) > 0 and raw.FPDFPage_RemoveAnnot(page, 0):
                pass
        new.save(str(dest))
    finally:
        new.close()
        old.close()
    return not extras(dest)
