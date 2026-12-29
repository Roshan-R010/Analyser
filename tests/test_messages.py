"""The bot's replies are short: what happened, then what to do. File names are shown as the person sent them."""
from __future__ import annotations

from test_billing_bot import ME, OWNER, PayChat, fake_reading

from analyser import service
from analyser.accounts import Plan
from analyser.frontends import tgbot

MAX_LINES, MAX_CHARS = 4, 250


def short(messages):
    long = [m for m in messages if m.count("\n") + 1 > MAX_LINES or len(m) > MAX_CHARS]
    assert not long, f"too long: {long}"


def test_welcome_names_the_product_and_says_what_to_do():
    assert "StatementSense" in tgbot.HELP and tgbot.MENU_REPORT in tgbot.HELP
    commands = {cmd for h in tgbot.build_app("123:abc", set()).handlers[0] for cmd in getattr(h, "commands", ())}
    listed = {line.split()[0][1:] for line in tgbot.HELP.splitlines() if line.startswith("/")}
    assert {"pay", "plan", "report", "clear", "privacy", "terms", "team", "leave", "myid", "help"} == listed
    assert listed <= commands
    assert len(tgbot.HELP) < 500


def test_paying_messages_are_short(tmp_path):
    c = PayChat(tmp_path)
    c.run(tgbot.start)
    c.tap("pay")
    c.tap("pay:starter")
    c.tap("check")
    c.rp.pay("plink_1")
    c.tap("check")
    c.run(tgbot.plan_cmd)
    assert c.said[0] == tgbot.HELP
    short(c.said[1:])


def test_statement_messages_are_short_and_use_the_real_file_name(tmp_path, monkeypatch):
    def locked(path, password=None):
        if password == "pw":
            return service.FileOutcome(service.OK, path.name, "HDFC · 1 Apr 2026 to 30 Apr 2026 · 80 entries, every balance adds up.")
        return service.FileOutcome(service.WRONG_PASSWORD if password else service.NEEDS_PASSWORD, path.name, "")
    monkeypatch.setattr(tgbot.service, "read_file", locked)
    f = tmp_path / "s.pdf"
    f.write_bytes(b"%PDF-1.4")
    c = PayChat(tmp_path, user_id=OWNER)
    c.send_pdf(f, name="april.pdf")
    c.run(tgbot.on_text, text="nope")
    c.run(tgbot.on_text, text="pw")
    short(c.said)
    joined = "\n".join(c.said)
    assert "april.pdf" in joined and "1_april.pdf" not in joined, joined
    assert "Wrong password" in joined


def test_report_messages_are_short(tmp_path, monkeypatch):
    f = fake_reading(monkeypatch, tmp_path)
    c = PayChat(tmp_path, user_id=OWNER)
    c.run(tgbot.report)
    c.send_pdf(f)
    c.run(tgbot.report)
    c.run(tgbot.clear)
    short(c.said)


def test_limit_and_expiry_messages_are_short(tmp_path, monkeypatch):
    f = fake_reading(monkeypatch, tmp_path)
    c = PayChat(tmp_path, plans=(Plan(report_cap=0),))
    c.accounts.extend(ME, 30, tgbot.now())
    c.send_pdf(f)
    c.run(tgbot.report)
    short(c.said)
