"""One person's statements never reach another, nothing outlives its use, and the log holds no client data."""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_billing_bot import OWNER, PayChat

from analyser import service
from analyser.frontends import tgbot


def test_public_privacy_while_waiting_for_password(tmp_path, monkeypatch):
    monkeypatch.setenv("PRIVACY_CONTACT", "Operator · privacy@example.org")
    c = PayChat(tmp_path)
    session = tgbot.session_of(c.context)
    session.waiting = session.folder / "1.pdf"
    c.run(tgbot.privacy, text="/privacy")
    assert session.waiting and not c.deleted and not c.pushed
    assert len(c.said) == 1 and len(c.said[0]) < 4096
    for phrase in ("privacy@example.org", "unlocked PDF", "48 hours", "Claude", "end-to-end", "/clear",
                   "improving statement recognition", "Customer financial information is never sold."):
        assert phrase in c.said[0]
    assert any("privacy" in getattr(h, "commands", ()) and h.callback is tgbot.privacy
               for h in tgbot.build_app("123:abc", set()).handlers[0])
    tgbot.end_session(c.context)


def test_direct_upload_has_no_privacy_message(tmp_path, monkeypatch):
    tagged_reading(monkeypatch)
    c = PayChat(tmp_path, user_id=OWNER)
    c.run(tgbot.on_document, document=doc_for(b"fake", "test.pdf"))
    assert "Reading it now" in c.said[0]
    assert all("privacy" not in m.lower() and "developer" not in m for m in c.said)
    tgbot.end_session(c.context)


def test_policy_only_on_request_before_payment(tmp_path, monkeypatch):
    monkeypatch.delenv("PRIVACY_CONTACT", raising=False)
    c = PayChat(tmp_path)
    c.run(tgbot.start)
    assert c.said[0] == tgbot.HELP
    assert all("unlocked PDF" not in m and "developer" not in m for m in c.said)
    assert all(b.text != tgbot.MENU_PRIVACY for row in c.markups[0].keyboard for b in row)  # off the menu for now
    c.run(tgbot.on_menu, text=tgbot.MENU_PRIVACY)
    assert c.said[-1] == tgbot.PRIVACY


SECRET_NAME = "SIRAJ MILK AGENCY april.pdf"
SECRET_PASSWORD = "Siraj@1985"


def tagged_reading(monkeypatch):
    """read_file "loads" the file's own bytes, so a report shows exactly whose statements went into it."""
    def read_file(path, password=None):
        return service.FileOutcome(service.OK, path.name, "balance ok", loaded=Path(path).read_bytes())
    made = {}

    def make_report(loaded, out):
        made[out.parent] = sorted(loaded)
        out.write_bytes(b"%PDF-1.4 " + b"+".join(sorted(loaded)))
        return service.ReportResult(out, "Checks: ok", True)
    monkeypatch.setattr(tgbot.service, "read_file", read_file)
    monkeypatch.setattr(tgbot.service, "make_report", make_report)
    return made


def doc_for(content: bytes, name: str):
    async def download(dest):
        Path(dest).write_bytes(content)
    return SimpleNamespace(file_name=name, mime_type="application/pdf", file_size=100,
                           get_file=AsyncMock(return_value=SimpleNamespace(download_to_drive=download)))


def test_each_report_holds_only_its_own_persons_statements(tmp_path, monkeypatch):
    made = tagged_reading(monkeypatch)
    a = PayChat(tmp_path, user_id=OWNER)
    b = PayChat(tmp_path, user_id=OWNER + 1, accounts=a.accounts, rp=a.rp)
    a.app.bot_data["allowed"].add(OWNER + 1)
    b.app = a.app

    async def both():
        jobs = []
        for i in range(3):
            jobs.append(tgbot.on_document(a._update(document=doc_for(b"A%d" % i, f"a{i}.pdf")), a.context))
            jobs.append(tgbot.on_document(b._update(document=doc_for(b"B%d" % i, f"b{i}.pdf")), b.context))
        await asyncio.gather(*jobs)
        fa, fb = a.user_data["session"].folder, b.user_data["session"].folder
        assert fa != fb
        assert sorted(p.read_bytes() for p in fa.iterdir()) == [b"A0", b"A1", b"A2"]
        assert sorted(p.read_bytes() for p in fb.iterdir()) == [b"B0", b"B1", b"B2"]
        await asyncio.gather(tgbot.report(a._update(), a.context), tgbot.report(b._update(), b.context))
        return fa, fb
    fa, fb = asyncio.run(both())
    assert made[fa] == [b"A0", b"A1", b"A2"] and made[fb] == [b"B0", b"B1", b"B2"]
    assert not fa.exists() and not fb.exists()


def test_files_are_saved_under_numbers_not_the_clients_file_name(tmp_path, monkeypatch):
    tagged_reading(monkeypatch)
    c = PayChat(tmp_path, user_id=OWNER)
    c.run(tgbot.on_document, document=doc_for(b"X", SECRET_NAME))
    folder = c.user_data["session"].folder
    assert [p.name for p in folder.iterdir()] == ["1.pdf"]
    assert "SIRAJ" in c.said[-1] or "SIRAJ" in c.said[0], "the person still sees their own file name"
    tgbot.end_session(c.context)


def test_the_log_holds_no_names_passwords_or_keys(tmp_path, monkeypatch, caplog):
    def locked(path, password=None):
        if password == SECRET_PASSWORD:
            return service.FileOutcome(service.OK, path.name, "SIRAJ MILK AGENCY · balance ok", loaded=b"x")
        return service.FileOutcome(service.NEEDS_PASSWORD, path.name, "")

    def boom(loaded, out):
        raise RuntimeError(f"cannot render {out}")
    monkeypatch.setattr(tgbot.service, "read_file", locked)
    monkeypatch.setattr(tgbot.service, "make_report", boom)
    caplog.set_level(logging.DEBUG)
    c = PayChat(tmp_path, user_id=OWNER)
    c.run(tgbot.on_document, document=doc_for(b"X", SECRET_NAME))
    c.run(tgbot.on_text, text=SECRET_PASSWORD)
    c.run(tgbot.report)  # fails: the traceback goes to the log
    text = caplog.text
    assert "report failed" in text
    for secret in ("SIRAJ", SECRET_PASSWORD, "s3cret"):
        assert secret not in text, secret


def test_idle_statements_are_deleted_after_an_hour(tmp_path, monkeypatch):
    tagged_reading(monkeypatch)
    t = {"now": 1_800_000_000}
    monkeypatch.setattr(tgbot, "now", lambda: t["now"])
    c = PayChat(tmp_path, user_id=OWNER)
    c.app.user_data = {OWNER: c.user_data}
    c.run(tgbot.on_document, document=doc_for(b"X", "a.pdf"))
    folder = c.user_data["session"].folder
    tgbot.sweep(c.app)
    assert folder.exists(), "a fresh session is kept"
    t["now"] += tgbot.SESSION_IDLE + 1
    tgbot.sweep(c.app)
    assert not folder.exists() and "session" not in c.user_data
    c.run(tgbot.report)
    assert "deleted" in c.said[-1] and "1 hour" in c.said[-1]


def test_a_session_in_use_is_never_swept(tmp_path, monkeypatch):
    tagged_reading(monkeypatch)
    t = {"now": 1_800_000_000}
    monkeypatch.setattr(tgbot, "now", lambda: t["now"])
    c = PayChat(tmp_path, user_id=OWNER)
    c.app.user_data = {OWNER: c.user_data}
    c.run(tgbot.on_document, document=doc_for(b"X", "a.pdf"))
    folder = c.user_data["session"].folder
    t["now"] += tgbot.SESSION_IDLE + 1

    async def while_busy():
        lock = c.app.bot_data.setdefault("turns", {}).setdefault(OWNER, asyncio.Lock())
        async with lock:
            tgbot.sweep(c.app)
    asyncio.run(while_busy())
    assert folder.exists()
    tgbot.end_session(c.context)


def test_leftover_folders_from_a_crash_are_removed(tmp_path, monkeypatch):
    monkeypatch.setattr(tgbot.tempfile, "gettempdir", lambda: str(tmp_path))
    old = tmp_path / "stmt_old"
    new = tmp_path / "stmt_new"
    other = tmp_path / "not_ours"
    for d in (old, new, other):
        d.mkdir()
        (d / "1.pdf").write_bytes(b"x")
    stale = time.time() - tgbot.SESSION_IDLE - 60
    os.utime(old, (stale, stale))
    os.utime(other, (stale, stale))
    app = SimpleNamespace(user_data={}, bot_data={})
    tgbot.sweep(app)
    assert not old.exists() and new.exists() and other.exists()
    shutil.rmtree(new)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_statement_folders_are_private_to_the_bot_user(tmp_path):
    s = tgbot.Session(folder=Path(tgbot.tempfile.mkdtemp(prefix="stmt_")))
    try:
        assert s.folder.stat().st_mode & 0o777 == 0o700
    finally:
        s.close()


def test_a_crash_while_reading_leaks_no_file_name_into_the_log(tmp_path, monkeypatch, caplog):
    """An unexpected error inside the PDF reader reaches the error log with its traceback and message."""
    def broken(path, password=None):
        raise ValueError(f"cannot parse {path}")
    monkeypatch.setattr(tgbot.service, "read_file", broken)
    caplog.set_level(logging.DEBUG)
    c = PayChat(tmp_path, user_id=OWNER)
    with pytest.raises(ValueError) as e:
        c.run(tgbot.on_document, document=doc_for(b"X", SECRET_NAME))
    asyncio.run(tgbot.on_error(None, SimpleNamespace(error=e.value)))
    assert "unhandled error" in caplog.text and "SIRAJ" not in caplog.text
    tgbot.end_session(c.context)


def test_an_error_message_quoting_statement_text_is_not_logged(caplog):
    """A parser error can quote the line it choked on: a name, an amount. Only its type and our code's
    stack go to the log."""
    row = "SIRAJ MILK AGENCY 5,000.00 CR"  # as read from a statement, so not in the stack's source lines
    try:
        raise ValueError(f"bad row: {row}")
    except ValueError as err:
        error = err
    caplog.set_level(logging.DEBUG)
    asyncio.run(tgbot.on_error(None, SimpleNamespace(error=error)))
    assert "ValueError" in caplog.text and "test_privacy.py" in caplog.text
    assert "SIRAJ" not in caplog.text and "5,000" not in caplog.text


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_the_accounts_file_is_private(tmp_path):
    from analyser.accounts import Accounts
    Accounts(tmp_path / "users.db")
    assert (tmp_path / "users.db").stat().st_mode & 0o777 == 0o600
