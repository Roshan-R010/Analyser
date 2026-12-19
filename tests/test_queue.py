"""Several PDFs at once: none refused while a password is awaited; passwords asked one by one."""
from __future__ import annotations

import asyncio

from test_billing_bot import OWNER, PayChat
from test_privacy import doc_for

from analyser import service
from analyser.frontends import tgbot


def locked_by_content(monkeypatch):
    """Each fake PDF's bytes are its password ("-" = none); b"junk" is an unsupported format."""
    def read_file(path, password=None):
        need = path.read_bytes().decode()
        if need == "junk":
            return service.FileOutcome(service.REJECTED, path.name, "format not supported")
        if need == "-" or password == need:
            return service.FileOutcome(service.OK, path.name, "balance ok", loaded=need)
        return service.FileOutcome(service.WRONG_PASSWORD if password else service.NEEDS_PASSWORD, path.name, "")
    monkeypatch.setattr(tgbot.service, "read_file", read_file)


def send(c, name, password):
    c.run(tgbot.on_document, document=doc_for(password.encode(), name))


def test_files_sent_while_a_password_is_awaited_are_queued_not_refused(tmp_path, monkeypatch):
    locked_by_content(monkeypatch)
    c = PayChat(tmp_path, user_id=OWNER)
    send(c, "a.pdf", "pw")
    send(c, "b.pdf", "pw")
    send(c, "c.pdf", "pw")
    assert not any("First send the password" in m for m in c.said)
    assert "Queued c.pdf" in c.said[-1]
    c.run(tgbot.on_text, text="pw")
    s = c.user_data["session"]
    assert len(s.files) == 3 and not s.waiting and not s.queue
    assert c.deleted == ["pw"], "one shared password is typed once"
    tgbot.end_session(c.context)


def test_passwords_are_asked_one_by_one_with_numbers(tmp_path, monkeypatch):
    locked_by_content(monkeypatch)
    c = PayChat(tmp_path, user_id=OWNER)
    send(c, "a.pdf", "one")
    send(c, "b.pdf", "two")
    c.run(tgbot.on_text, text="one")
    assert "b.pdf" in c.said[-1] and "(2 of 2)" in c.said[-1] and "password" in c.said[-1]
    c.run(tgbot.on_text, text="two")
    assert len(c.user_data["session"].files) == 2
    tgbot.end_session(c.context)


def test_an_unlocked_file_behind_a_locked_one_is_read_after_it(tmp_path, monkeypatch):
    locked_by_content(monkeypatch)
    c = PayChat(tmp_path, user_id=OWNER)
    send(c, "a.pdf", "pw")
    send(c, "open.pdf", "-")
    assert len(c.user_data["session"].files) == 0
    c.run(tgbot.on_text, text="pw")
    assert len(c.user_data["session"].files) == 2
    tgbot.end_session(c.context)


def test_a_dropped_or_unsupported_file_does_not_stop_the_queue(tmp_path, monkeypatch):
    locked_by_content(monkeypatch)
    c = PayChat(tmp_path, user_id=OWNER)
    send(c, "a.pdf", "pw")
    send(c, "junk.pdf", "junk")
    send(c, "b.pdf", "-")
    for _ in range(tgbot.MAX_PASSWORD_TRIES):
        c.run(tgbot.on_text, text="nope")
    s = c.user_data["session"]
    assert "too many" in "\n".join(c.said) and "format not supported" in "\n".join(c.said)
    assert len(s.files) == 1 and not s.queue and not s.waiting
    assert [p.name for p in s.folder.iterdir()] == ["3.pdf"], "dropped and rejected files are deleted"
    tgbot.end_session(c.context)


def test_start_over_deletes_queued_files_too(tmp_path, monkeypatch):
    locked_by_content(monkeypatch)
    c = PayChat(tmp_path, user_id=OWNER)
    send(c, "a.pdf", "pw")
    send(c, "b.pdf", "pw")
    folder = c.user_data["session"].folder
    c.run(tgbot.on_menu, text=tgbot.MENU_CLEAR)
    assert not folder.exists()


def test_queued_files_count_toward_the_limit(tmp_path, monkeypatch):
    locked_by_content(monkeypatch)
    c = PayChat(tmp_path, user_id=OWNER)
    for i in range(tgbot.MAX_FILES + 1):
        send(c, f"{i}.pdf", "pw")
    assert "6 statements already" in c.said[-1]
    s = c.user_data["session"]
    assert len(s.queue) == tgbot.MAX_FILES - 1
    tgbot.end_session(c.context)


def test_report_waits_while_a_password_is_pending(tmp_path, monkeypatch):
    locked_by_content(monkeypatch)
    c = PayChat(tmp_path, user_id=OWNER)
    send(c, "a.pdf", "-")
    send(c, "b.pdf", "pw")
    c.run(tgbot.report)
    assert not c.documents and "waiting for the password" in c.said[-1]
    tgbot.end_session(c.context)


def test_an_album_sent_at_once_is_all_kept_with_one_note_per_file(tmp_path, monkeypatch):
    locked_by_content(monkeypatch)
    c = PayChat(tmp_path, user_id=OWNER)

    async def album():
        await asyncio.gather(*(tgbot.on_document(c._update(document=doc_for(b"pw", f"{n}.pdf")), c.context)
                               for n in ("a", "b", "c")))
    asyncio.run(album())
    notes = [m for m in c.said if m.startswith("Queued")]
    assert sorted(m.split()[1].rstrip(".") for m in notes) == ["b.pdf", "c.pdf"], c.said
    c.run(tgbot.on_text, text="pw")
    assert len(c.user_data["session"].files) == 3
    tgbot.end_session(c.context)
