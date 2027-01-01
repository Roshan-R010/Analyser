"""Telegram front door: people send statement PDFs, the bot sends back the report PDF.

Chat flow
    /start            what to do, and the menu under the chat (Make report, Start over, My plan, Help)
    send PDF(s)       one or more statements of ONE borrower, all at once, or later with "Add another". Locked files are
                      queued and their passwords asked one at a time; the last password that worked is tried first
    /report           makes the report from the statements sent so far
    /clear            forget everything sent so far
    /myid             shows your Telegram id
    /privacy          public data handling notice, even without a plan
    /terms            customer agreement, billing, refunds and report limitations
    /plan, /pay       your plan: days left, reports used, pay or renew
    /grant ID DAYS [PLAN] [paid]  owner only: give someone days on a plan; with 'paid' they get the
                      payment message (for someone who paid you outside the bot)
    /revoke ID        owner only: end someone's plan now (after a refund)
    /stats            admin only: reports, customers, payments, plans and Claude readings
    /notify ID        owner only: tell someone the format of their statement now works
    /sendreport       owner only, as a reply to a statement the bot forwarded: once it reads, its report
                      goes to that customer (free: it uses none of their reports)

Statements the reader cannot handle
    * They go to the developer (ADMIN_ID, or the only owner), as an unlocked copy: never with the password.
      The bot deletes them from the developer's chat after FORWARD_KEEP (47 hours).
      The customer is told; nothing stays on the server. The welcome says so.

Paying
    * ALLOWED_USERS are owners: always free. Everyone else needs a paid plan (accounts.py, data/users.db).
    * Pay makes a Razorpay payment link for that person; the bot asks Razorpay whether it was paid, on the
      I've-paid button and every PAYMENT_CHECK_EVERY seconds, so the server needs no public address.
    * Without RAZORPAY_KEY_ID/RAZORPAY_KEY_SECRET the bot stays private: owners and /grant only.

Safety
    * Only owners and people with a running plan may use it.
    * Statements are kept in a private temp folder only until the report is sent (or Start over), then deleted.
    * A password is kept in memory for this chat only (to open the borrower's other statements), never written
      down, and the message that carried it is deleted. /clear and a sent report forget it.
    * Files are saved as 1.pdf, 2.pdf: the name the person sent stays in memory only, never on disk or in the log.
    * Statements untouched for SESSION_IDLE are deleted, and so are folders a crash left behind.
    * The log holds ids and events. Errors are logged as their type and our code's stack, never their message,
      which could quote a line of a statement.
"""
from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import shutil
import sys
import tempfile
import time
import traceback
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from html import escape
from logging.handlers import RotatingFileHandler
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.error import BadRequest, Forbidden, NetworkError, TelegramError, TimedOut
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from analyser import numbers, safety, service
from analyser.accounts import (DEFAULT_PLAN, HOUR, PERSON, PERSON_PRICE_INR, PLANS, RENEW_WINDOW_DAYS, TEAM_INCLUDED,
                               WRONG_FILES, Accounts, Plan, buyable, is_upgrade, plan_of, price_paise)
from analyser.excel import is_excel
from analyser.frontends.razorpay import Razorpay, RazorpayError
from analyser.frontends.turn import shared_turn
from analyser.report.message import fit
from analyser.selffix_ask import HAIKU, Purse, price
from analyser.unlock import save_unlocked

log = logging.getLogger("tgbot")

MAX_FILE_MB = 20  # Telegram lets bots download up to 20 MB
MAX_FILES = 6  # statements per borrower in one report
SENT_TOGETHER = 60  # seconds between two files that still count as sent at once
MAX_PASSWORD_TRIES = 3
SEND_TIMEOUT = 180  # seconds to upload a report: a 2-3 MB PDF over a slow line needs far more than the default 5-20
SEND_TRIES = 2
PROGRESS_EVERY = 60  # seconds between "still working" messages while a statement or report is made
PAYMENT_CHECK_EVERY = 60  # seconds between asking Razorpay about unpaid links (and sending reminders)
LINK_LIFETIME = 2 * 86_400  # a payment link stays payable for 2 days; Razorpay needs at least 15 minutes
REMIND_DAYS = 3
SESSION_IDLE = 3600  # seconds: statements nobody touched for an hour are deleted
# Statements forwarded to the developer are deleted from that chat after this. Telegram lets a bot delete
# its message only within 48 hours of sending it, so it must stay under that (the privacy policy says 2 days).
FORWARD_KEEP = 47 * 3600
FORWARD_GRACE = 3600  # past its time by this much, Telegram's 48 hours are over: stop trying
IST = timezone(timedelta(hours=5, minutes=30))
NUMBERS_EVERY = 300  # seconds: the owner's page on the website (numbers.py)
AI_DAILY_CAP = 30  # hidden safety ceiling on Claude readings per team (or buyer) a day; owners have no limit
AI_RUPEES_A_PERSON = 100  # the same in rupees, and for all customers together: .env can set another figure. Above it a
AI_RUPEES_A_DAY = 300  # statement is read without Claude, and one that needs Claude goes to the owner
FIXING = asyncio.Semaphore(1)  # one self-fix at a time, beside BUSY: it mostly waits for Claude, and nobody else should wait for it
BUSY = asyncio.Semaphore(1)  # reading and printing are heavy: one at a time, everyone else waits their turn


@asynccontextmanager
async def heavy():
    """Our own queue first, then our turn on the server, which Cloud's worker may be using (HEAVY_LOCK, turn.py)."""
    async with BUSY, shared_turn(os.environ.get("HEAVY_LOCK", "").strip()):
        yield


MENU_REPORT, MENU_CLEAR, MENU_PLAN, MENU_HELP = "📄 Make report", "🔄 Start over", "💳 My plan", "❓ Help"
MENU_TEAM = "👥 Team"
MENU_PRIVACY = "🔒 Privacy policy"  # not on the menu for now (25 Dec 2026); a menu already open in a chat still has it
MENU_TERMS = "📋 Terms"
MENU = ReplyKeyboardMarkup([[MENU_REPORT, MENU_CLEAR], [MENU_PLAN, MENU_TEAM], [MENU_HELP, MENU_TERMS]],
                           resize_keyboard=True,
                           is_persistent=True)  # the buttons that stay under the chat
AFTER_STATEMENT = InlineKeyboardMarkup([[InlineKeyboardButton(MENU_REPORT, callback_data="report"),
                                         InlineKeyboardButton("➕ Add another", callback_data="more")]])

HELP = (
    "Welcome to StatementSense!\n"
    f"Send up to {MAX_FILES} statements (PDF or Excel) for one borrower together, then tap {MENU_REPORT}.\n\n"
    "/report - Make a lending report\n"
    "/clear - Clear the current session\n"
    "/plan - Check usage and expiry\n"
    "/pay - View plans and renewal options\n"
    "/team - Manage your team\n"
    "/leave - Leave a team\n"
    "/myid - Show your Telegram ID\n"
    "/terms - Read the agreement and refund terms\n"
    "/privacy - Read the privacy policy\n"
    "/help - Show this guide"
)

PRIVACY = """StatementSense · Privacy policy

Before you send a statement
Use a private chat. Only share statements you have authority to share. If you act for a borrower, explain this policy to them first and obtain the permissions needed for these uses.

Your report
We read your PDF or Excel file, including names, account details, balances, transactions and information about other people, to check entries and return a lending report. Review it against the original before relying on it.

Telegram and passwords
Uploads and replies are encrypted in transit. Telegram bot chats are stored in the cloud and are not end-to-end encrypted. Statements and reports may stay in chat history and on devices.

Only send the file password when asked. Never send banking credentials, PINs or OTPs. We keep the password in session memory and may try it on other files in that session. We try to delete the password message. Check your chat in case deletion fails.

AI assistance
For unfamiliar layouts, we may send masked text from page one and sometimes the start of page two, or the top rows of an Excel sheet, to Anthropic's Claude to identify columns and labels. We do not send Claude the file or password. Dates and bank details can remain and masking may miss information.

Statement review
Statements that cannot be processed accurately or require support for unfamiliar formats may be securely accessed for troubleshooting, improving statement recognition and correcting processing errors. Working copies are targeted for deletion within 48 hours of submission. Customer financial information is never sold.

For manual review, the bot may automatically send the full unlocked PDF or Excel file, filename, your Telegram ID and diagnostic details to the StatementSense operator in a separate Telegram chat. This can happen even if you receive a report, including for new formats read with Claude. The operator may download the file. The file password is excluded.

Deletion
Chat deletion is attempted about 47 hours after forwarding. Computer cleanup is manual. Delays or errors can extend these times.

Bot working files normally clear after successful delivery, /clear or about an hour of inactivity. Failed delivery may leave files for retry. /clear does not remove chat history, manual review copies or data already sent to providers. Delete your own messages and downloads separately.

Accounts and payments
We retain Telegram IDs, visits, plan, team, usage, payment and event records beyond the session for access, billing and support. The admin may receive your name, username and ID on first use. Team buyers see member names and report counts. Razorpay receives payer and plan holder Telegram IDs, plan and payment details when we create a payment link.

Your choices
If you cannot allow these uses, do not upload. Use /clear to end your current session. For privacy questions, withdrawal, corrections or deletion requests, contact the operator. Do not include a statement or password."""


async def privacy(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    contact = os.environ.get("PRIVACY_CONTACT", "").strip()
    text = PRIVACY + (f"\n\nPrivacy contact\n{contact}" if contact else "")
    await update.effective_message.reply_text(text, disable_web_page_preview=True)


async def terms(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Display the public terms without recording agreement."""
    path = Path(__file__).resolve().parents[2] / "docs" / "terms.md"
    await update.effective_message.reply_text(path.read_text(encoding="utf-8").strip(), disable_web_page_preview=True)


# ---------------------------------------------------------------- settings

def parse_allowed(text: str | None) -> set[int]:
    """'123, 456' -> {123, 456}. Anything that is not a number is ignored."""
    return {int(x) for x in (text or "").replace(";", ",").split(",") if x.strip().lstrip("-").isdigit()}


def is_allowed(user_id: int, allowed: set[int]) -> bool:
    return user_id in allowed


def load_env_file(path: Path) -> None:
    """KEY=value lines from a .env file into the environment (existing variables win)."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


# ---------------------------------------------------------------- one person's session

@dataclass
class Session:
    folder: Path
    files: list[service.FileOutcome] = field(default_factory=list)  # statements that read fine
    waiting: Path | None = None  # a password-protected file waiting for its password
    queue: list[Path] = field(default_factory=list)  # files that arrived while a password was awaited
    tries: int = 0
    password: str | None = None  # the last password that worked: statements of one borrower usually share it
    names: dict[str, str] = field(default_factory=dict)  # "2.pdf" -> the name it was sent with (memory only)
    count: int = 0
    touched: int = 0
    last_sent: float | None = None  # when the newest file was sent (Telegram's time, not when we got to it)
    album: str | None = None  # Telegram's id for files picked and sent together
    adding: bool = False  # "Add another" was tapped: the next file joins, however late it comes

    def shown(self, stored: str) -> str:
        return self.names.get(stored, stored)

    def close(self) -> None:
        shutil.rmtree(self.folder, ignore_errors=True)


def session_of(context: ContextTypes.DEFAULT_TYPE) -> Session:
    s = context.user_data.get("session")
    if s is None:
        s = context.user_data["session"] = Session(folder=Path(tempfile.mkdtemp(prefix="stmt_")))
    s.touched = now()
    return s


def session_for_file(context: ContextTypes.DEFAULT_TYPE, message) -> tuple[Session, bool]:
    """The session this file belongs to, and whether older statements were dropped for it. Files sent at once
    make one report; one sent later, by itself, starts a new report, so a statement left waiting never lends
    its name or money to the next person's."""
    s = session_of(context)
    sent = message.date.timestamp() if isinstance(message.date, datetime) else None
    album = message.media_group_id if isinstance(message.media_group_id, str) else None
    together = (s.last_sent is None or sent is None or s.adding or (album is not None and album == s.album)
                or abs(sent - s.last_sent) <= SENT_TOGETHER)
    dropped = False
    if not together:
        dropped = bool(s.files or s.waiting or s.queue)
        end_session(context)
        s = session_of(context)
    s.last_sent, s.album, s.adding = sent, album, False
    return s, dropped


def sweep(app) -> None:
    """Delete statements nobody touched for SESSION_IDLE, and stmt_ folders a crash or restart left behind."""
    t, live = now(), set()
    turns = app.bot_data.get("turns", {})
    for user_id, data in list(getattr(app, "user_data", {}).items()):
        s = data.get("session")
        if s is None:
            continue
        busy = turns.get(user_id)
        if t - s.touched > SESSION_IDLE and not (busy and busy.locked()):
            data.pop("session", None)
            s.close()
            data["expired"] = True
            log.info("idle statements of %s deleted", user_id)
        else:
            live.add(s.folder)
    for folder in Path(tempfile.gettempdir()).glob("stmt_*"):
        try:
            stale = time.time() - folder.stat().st_mtime > SESSION_IDLE
        except OSError:
            continue
        if folder.is_dir() and folder not in live and stale:
            shutil.rmtree(folder, ignore_errors=True)
            log.info("leftover statement folder removed")


def end_session(context: ContextTypes.DEFAULT_TYPE) -> None:
    s = context.user_data.pop("session", None)
    if s:
        s.close()


# ---------------------------------------------------------------- one message at a time, per person

REPORT_BUSY = "⏳ Your report is being made.\nWait for it, then try again."
# Measured on 55 test statements on 25 Dec 2026: 97 seconds on average, the longest over 4 minutes
NEW_FORMAT = "🔍 New format!\nI'm learning how this statement is laid out.\nUsually takes about 2 min."


async def _say_busy(update: Update) -> None:
    """A tap or message sent while this person's report is being made: say so at once, and drop it."""
    query = getattr(update, "callback_query", None)
    if query:
        try:
            await query.answer()
        except BadRequest:
            pass
    if update.effective_message:
        await update.effective_message.reply_text(REPORT_BUSY)


def in_turn(handler):
    """The bot answers several people at once, but one person's messages are handled in the order sent:
    two statements sent together must not share a session half-way through."""
    async def wrapped(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        locks = context.application.bot_data.setdefault("turns", {})
        user = update.effective_user.id if update.effective_user else 0
        lock = locks.setdefault(user, asyncio.Lock())
        doc = update.message.document if update.message else None
        if lock.locked() and not doc and context.user_data.get("making_report"):
            await _say_busy(update)  # not held for minutes and then done out of the blue
            return
        if lock.locked() and doc:  # a second file sent with the first: say so now, not after minutes of silence
            context.user_data.setdefault("announced", set()).add(id(doc))
            await update.message.reply_text(f"📥 Queued {doc.file_name or 'your statement'}\nI'll read it after this one.")
        async with lock:
            await handler(update, context)
    wrapped.__name__ = wrapped.__qualname__ = handler.__name__
    wrapped.__wrapped__ = handler  # to call it from a handler that already holds this person's turn
    wrapped.__doc__ = handler.__doc__
    return wrapped


# ---------------------------------------------------------------- guards

def now() -> int:
    return int(time.time())


def date_text(ts: int) -> str:
    return datetime.fromtimestamp(ts, IST).strftime("%d %b %Y").lstrip("0")


def is_owner(user_id: int, context: ContextTypes.DEFAULT_TYPE) -> bool:
    return is_allowed(user_id, context.application.bot_data["allowed"])


def _plans(data) -> tuple[Plan, ...]:
    return data.get("plans") or PLANS


def user_plan(user_id: int, data) -> Plan:
    """The plan someone is on (the default plan for /grant days and payments from before plans)."""
    accounts: Accounts | None = data.get("accounts")
    plan_id = accounts.access(user_id, now()).plan if accounts else None
    return plan_of(plan_id, _plans(data))


def plan_buttons(plans: tuple[Plan, ...], extra: int = 0) -> InlineKeyboardMarkup:
    """One button per plan: name, price (with `extra` team members) and reports a month."""
    return InlineKeyboardMarkup([[InlineKeyboardButton(
        f"{p.name} · ₹{price_paise(p, extra) // 100:,} · {p.report_cap} reports", callback_data=f"pay:{p.id}")]
        for p in plans])


def extra_for(user_id: int, data, acc=None) -> int:
    """Extra team members a plan bought now pays for: none for an upgrade, else people beyond TEAM_INCLUDED."""
    accounts: Accounts | None = data.get("accounts")
    if not accounts:
        return 0
    acc = acc or accounts.access(user_id, now())
    return 0 if is_upgrade(acc, now()) else accounts.extra_needed(accounts.holder_of(user_id))


def team_buyer_name(user_id: int, data) -> str | None:
    """The buyer's name when this person is on someone else's team; None otherwise."""
    accounts: Accounts | None = data.get("accounts")
    if not accounts:
        return None
    holder = accounts.holder_of(user_id)
    return (accounts.team_of(holder, now()).buyer_name or "your team's buyer") if holder != user_id else None


def pay_button(plan: Plan, label: str = "Pay") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(f"{label} {plan.name} ₹{plan.price_inr:,}",
                                                       callback_data=f"pay:{plan.id}")]])


def paywall(user_id: int, context) -> tuple[str, InlineKeyboardMarkup | None]:
    """What someone without a running plan is told, and the buttons that let them pay."""
    data = context.application.bot_data
    if not data.get("razorpay"):
        return f"Sorry, this bot is private. Ask its owner to add your id: {user_id}", None
    plans = _plans(data)
    acc = data["accounts"].access(user_id, now())
    buttons = plan_buttons(plans, extra_for(user_id, data, acc))
    buyer = team_buyer_name(user_id, data)
    if buyer:
        return (f"Your team's plan ({buyer}) ended on {date_text(acc.paid_until)}.\n"
                "Anyone on the team can renew it (30 days):"), buttons
    if acc.paid_until is not None:
        return f"Your plan ended on {date_text(acc.paid_until)}.\nPick a plan to renew (30 days).", buttons
    return ("StatementSense turns bank statements into a lending report.\n\n"
            "Pick a plan. Each runs 30 days."), plan_buttons(plans)


async def allowed(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    user = update.effective_user
    if user and is_owner(user.id, context):
        return True
    accounts: Accounts | None = context.application.bot_data.get("accounts")
    if user and accounts and accounts.access(user.id, now()).active:
        return True
    log.info("refused user %s", user.id if user else "?")
    if update.effective_message:
        text, buttons = paywall(user.id if user else 0, context)
        await update.effective_message.reply_text(text, reply_markup=buttons)
    return False


# ---------------------------------------------------------------- "still working" messages

async def _with_progress(update: Update, doing: str, work):
    """Run `work` (an awaitable) and tell the person every minute that it is still going: a long
    statement takes minutes, and silence looks like the bot is broken."""
    async def tell():
        minutes = 0
        while True:
            await asyncio.sleep(PROGRESS_EVERY)
            minutes += PROGRESS_EVERY / 60
            try:
                await update.effective_message.reply_text(f"⏳ Still {doing}…\n{max(1, round(minutes))} min so far.")
                await update.effective_chat.send_action(ChatAction.TYPING)
            except (TimedOut, NetworkError):  # a lost "please wait" must never stop the real work
                log.warning("progress message to %s not delivered", update.effective_user.id)

    ticker = asyncio.create_task(tell())
    try:
        return await work
    finally:
        ticker.cancel()


# ---------------------------------------------------------------- commands

def who(user) -> str:
    """A person as the owner sees them: name, @username and id."""
    name, username = getattr(user, "full_name", ""), getattr(user, "username", "")
    return " ".join(p for p in (name, f"@{username}" if username else "", f"(id {user.id})") if p)


async def _tell_owner_if_new(update: Update, context: ContextTypes.DEFAULT_TYPE, how: str = "") -> None:
    """The first /start of someone who is not the admin: the admin gets one message."""
    data = context.application.bot_data
    user, admin, accounts = update.effective_user, data.get("admin"), data.get("accounts")
    if not (user and admin and accounts) or user.id == admin:
        return
    if accounts.first_visit(user.id, now()):
        await _push(context.application.bot, admin, f"👋 New user: {who(user)}{how}")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    args = getattr(context, "args", None) or []
    joining = bool(args and args[0].startswith("join_"))
    await _tell_owner_if_new(update, context, " (opened a team invite)" if joining else "")
    if args and args[0].startswith("join_"):  # an invite link to someone's team
        from analyser.frontends.team_bot import join_from_start
        await join_from_start(update, context, args[0][5:])
        return
    await update.effective_message.reply_text(HELP, reply_markup=MENU)
    await allowed(update, context)  # Show plan options too when access is inactive.


async def on_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A tap on the menu under the chat. Registered before the text handler, so a tap is never taken
    for a statement password."""
    action = {MENU_REPORT: report, MENU_CLEAR: clear, MENU_PLAN: plan_cmd, MENU_HELP: start,
              MENU_TEAM: team_cmd, MENU_PRIVACY: privacy, MENU_TERMS: terms}.get(update.message.text)
    if action:
        await action(update, context)


async def myid(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(f"Your Telegram id: {update.effective_user.id}")


async def plan_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _show_plan(update, context)


async def _show_plan(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    reply = update.effective_message.reply_text
    if is_owner(user_id, context):
        await reply("You're an owner: free, no limit.")
        return
    accounts: Accounts | None = context.application.bot_data.get("accounts")
    acc = accounts.access(user_id, now()) if accounts else None
    if not acc or not acc.active:
        text, buttons = paywall(user_id, context)
        await reply(text, reply_markup=buttons)
        return
    data = context.application.bot_data
    plan = user_plan(user_id, data)
    buyer = team_buyer_name(user_id, data)
    if buyer:  # a member: the team's plan; Pay buttons only once its reports are used up
        can_buy = tuple(_plans(data)) if data.get("razorpay") and acc.reports_left <= 0 else ()
        await reply(f"You're in a team ({buyer}).\n✓ {plan.name} plan active until {date_text(acc.paid_until)}.\n"
                    f"Reports: {acc.reports_used} of {acc.allowance} used by the team."
                    + ("\nAll used: anyone on the team can start a new plan below." if can_buy else ""),
                    reply_markup=plan_buttons(can_buy, extra_for(user_id, data, acc)) if can_buy else None)
        return
    can_buy = buyable(acc, now(), _plans(data)) if data.get("razorpay") else []
    team = accounts.team_of(user_id, now())
    team_line = (f"\n👥 Team: {team.size} of {team.capacity} people. /team" if team.members else
                 f"\n👥 /team: up to {TEAM_INCLUDED} people share this plan.")
    if not data.get("razorpay"):
        more = ""
    elif not can_buy:
        more = f"\nRenewing opens {RENEW_WINDOW_DAYS} days before the end date."
    elif len(can_buy) < len(_plans(data)):
        more = "\nUpgrade below: it starts now, and unused reports carry over."
    else:
        more = "\nRenew or change below."
    await reply(f"✓ {plan.name} plan active until {date_text(acc.paid_until)}.\n"
                f"Reports: {acc.reports_used} of {acc.allowance} used.{team_line}{more}",
                reply_markup=plan_buttons(tuple(can_buy), extra_for(user_id, data, acc)) if can_buy else None)


@in_turn
async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Pay, I've paid, and My plan: open to everyone, since people must be able to pay before they have access."""
    query = update.callback_query
    try:
        await query.answer()
    except BadRequest:  # the tap waited behind this person's long report: too old to answer, still worth doing
        log.info("late button tap from %s", update.effective_user.id)
    if query.data == "pay":
        await update.effective_message.reply_text("Pick a plan. Each runs 30 days.",
                                                  reply_markup=plan_buttons(_plans(context.application.bot_data)))
    elif query.data.startswith("pay:"):
        plan = {p.id: p for p in _plans(context.application.bot_data)}.get(query.data[4:])
        if plan:
            await _pay(update, context, plan)
    elif query.data == "check":
        await _check(update, context)
    elif query.data == "plan":
        await _show_plan(update, context)
    elif query.data == "report":
        await report.__wrapped__(update, context)  # this handler already holds the person's turn
    elif query.data == "more":
        session_of(context).adding = True
        await update.effective_message.reply_text("Send the next statement.")
    elif query.data.startswith("team:"):
        from analyser.frontends.team_bot import on_team_button
        await on_team_button(update, context, query.data)


async def _pay(update: Update, context: ContextTypes.DEFAULT_TYPE, plan: Plan) -> None:
    data = context.application.bot_data
    razorpay: Razorpay | None = data.get("razorpay")
    reply = update.effective_message.reply_text
    if not razorpay:
        await reply("Payments are not open yet. Ask the owner for access.")
        return
    accounts: Accounts = data["accounts"]
    user_id, t = update.effective_user.id, now()
    acc = accounts.access(user_id, t)
    buyer = team_buyer_name(user_id, data)
    can_buy = buyable(acc, t, _plans(data))
    if buyer and acc.active and acc.reports_left > 0:
        await reply(f"Only {buyer} can change the team's plan while it runs.")
        return
    if plan not in can_buy:
        current = user_plan(user_id, data)
        why = (f"You have {current.name} until {date_text(acc.paid_until)} with {acc.reports_left} reports left.\n"
               f"One plan at a time: upgrade now, or renew in the last {RENEW_WINDOW_DAYS} days.")
        await reply(why, reply_markup=plan_buttons(tuple(can_buy), extra_for(user_id, data, acc)) if can_buy else None)
        return
    extra = extra_for(user_id, data, acc)
    people = (f" (₹{plan.price_inr:,} + ₹{extra * PERSON_PRICE_INR:,} for {extra} extra "
              f"{'person' if extra == 1 else 'people'})" if extra else "")
    await open_payment(update, context, holder=accounts.holder_of(user_id), plan_id=plan.id, extra=extra,
                       days=plan.days, amount_paise=price_paise(plan, extra),
                       description=f"StatementSense {plan.name}, {plan.days} days" + (f", {extra} extra" if extra else ""),
                       text=f"{plan.name}: ₹{price_paise(plan, extra) // 100:,} for {plan.days} days, "
                            f"{plan.report_cap} reports{people}.")


async def open_payment(update: Update, context: ContextTypes.DEFAULT_TYPE, *, holder: int, plan_id: str, extra: int,
                       days: int, amount_paise: int, description: str, text: str) -> None:
    """A Razorpay link (this person's open one for the same thing and price, or a new one) and the buttons
    to pay and to say they paid. It pays for the holder's plan; the person who asked is told when it arrives."""
    data = context.application.bot_data
    razorpay: Razorpay = data["razorpay"]
    accounts: Accounts = data["accounts"]
    reply = update.effective_message.reply_text
    user_id, t = update.effective_user.id, now()
    link = accounts.open_link(holder, t, plan=plan_id, amount=amount_paise)
    if link is None:
        expire_by = t + LINK_LIFETIME
        try:
            made = await razorpay.create_link(amount_paise=amount_paise, description=description,
                                              reference_id=f"ss-{user_id}-{t}-{plan_id}", expire_by=expire_by,
                                              notes={"tg_id": str(holder)})
        except RazorpayError as e:
            log.warning("payment link for %s failed: %s", user_id, e)
            await reply("Couldn't open the payment page. Try again in a minute.")
            return
        accounts.add_link(made.id, holder, made.short_url, amount_paise, days, expire_by, t, plan_id,
                          extra=extra, requested_by=user_id)
        log.info("payment link %s made for %s", made.id, user_id)
        url = made.short_url
    else:
        url = link.short_url
    test = "\n(Test mode: no real money is taken.)" if razorpay.test_mode else ""
    await reply(f"{text}\nPay on the Razorpay page, then tap I've paid.{test}",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Open payment page", url=url)],
                                                   [InlineKeyboardButton("I've paid", callback_data="check")]]))


async def _settle(app, link) -> int | None:
    """Ask Razorpay about one of our links. Paid in full: credit it (once), then cancel the person's other
    open links so a second plan can't be paid. A payment that would be a second plan is not added: the
    person and the owner are told, and the owner refunds it. Closed: stop asking.
    Returns the Credit when this call credited the payment."""
    data = app.bot_data
    try:
        remote = await data["razorpay"].fetch_link(link.id)
    except RazorpayError as e:
        log.warning("payment check %s failed: %s", link.id, e)
        return None
    if remote.closed:
        data["accounts"].close_link(link.id, remote.status)
        return None
    if not (remote.paid and remote.amount_paid >= link.amount):  # our own record of the price, not Razorpay's
        return None
    credit = data["accounts"].settle_link(link.id, now())
    if credit is None:
        return None
    if credit.refused:
        log.warning("payment %s from %s refused; refund it", link.id, link.payer)
        why = ("the team's plan had ended" if credit.plan == PERSON else "you already have a plan running")
        await _push(app.bot, link.payer, f"This payment of ₹{link.amount // 100:,} was not added: {why}.\n"
                    "It will be refunded within 2 working days.")
        if data.get("admin"):
            await _push(app.bot, data["admin"], f"Refund needed: payment link {link.id}, ₹{link.amount // 100:,}, "
                        f"from {link.payer}. It could not be added ({why}).")
        return None
    log.info("payment %s credited to %s", link.id, link.tg_id)
    if data.get("admin") and link.payer != data["admin"]:
        what = "Extra people" if credit.plan == PERSON else plan_of(credit.plan, _plans(data)).name
        team = f" for team of {link.tg_id}" if link.payer != link.tg_id else ""
        await _push(app.bot, data["admin"], f"💰 Payment: ₹{link.amount // 100:,}, {what}, from id {link.payer}"
                    f"{team}." + (f" Plan until {date_text(credit.until)}." if credit.until else ""))
    for other in data["accounts"].links_of(link.tg_id):
        if (other.plan == PERSON) != (link.plan == PERSON):
            continue  # a plan payment leaves an open extra-person link alone, and the other way round
        try:
            await data["razorpay"].cancel_link(other.id)
            data["accounts"].close_link(other.id, "cancelled")
        except RazorpayError as e:  # paid meanwhile: the next check settles (and refuses) it
            log.warning("could not cancel %s: %s", other.id, e)
    return credit


def paid_text(until: int, plan: Plan) -> str:
    return (f"✓ Payment received. {plan.name} plan active until {date_text(until)}.\n"
            "Send your statements to start.")


def invite_text(bot, accounts: Accounts | None, buyer_id: int) -> str:
    """The message with the buyer's invite link, sent after every plan they pay for ("" when they have none)."""
    from analyser.frontends.team_bot import invite_link
    code = accounts.team_code(buyer_id, "") if accounts else None
    if not code:
        return ""
    return (f"👥 Up to {TEAM_INCLUDED} people share your plan. Send this link to your staff:\n"
            f"{invite_link(bot, code)}\nAny time: tap {MENU_TEAM}.")


def credit_text(credit, data) -> str:
    """What the payer is told when their payment arrived."""
    if credit.plan == PERSON:
        return f"✓ Payment received. One more person can join your team, until {date_text(credit.until)}."
    return paid_text(credit.until, plan_of(credit.plan, _plans(data)))


def gets_invite(link, credit) -> bool:
    """The buyer paid for a plan themselves: the invite link follows the payment message."""
    return credit.plan != PERSON and link.payer == link.tg_id


async def _tell_paid(app, link, credit, payer_told: bool = False) -> None:
    """The payer gets the payment message (unless already told) and, for their own plan, the invite link;
    a team's buyer is told when a member paid."""
    if not payer_told:
        await _push(app.bot, link.payer, credit_text(credit, app.bot_data), MENU)
        if gets_invite(link, credit) and (invite := invite_text(app.bot, app.bot_data.get("accounts"), link.tg_id)):
            await _push(app.bot, link.payer, invite)
    if link.payer != link.tg_id:
        await _push(app.bot, link.tg_id, f"A team member renewed your team's plan, until {date_text(credit.until)}.")


async def _check(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    data = context.application.bot_data
    reply = update.effective_message.reply_text
    user_id = update.effective_user.id
    if not data.get("razorpay"):
        await reply("Payments are not open yet. Ask the owner for access.")
        return
    credited = None
    for link in data["accounts"].links_of(user_id):  # this person's own links, and their team's
        credit = await _settle(context.application, link)
        if credit:
            mine = link.payer == user_id
            credited = (credit, link) if mine else credited
            await _tell_paid(context.application, link, credit, payer_told=mine)  # mine: the reply below
    if credited:
        credit, link = credited
        await reply(credit_text(credit, data), reply_markup=MENU)
        if gets_invite(link, credit) and (invite := invite_text(context.bot, data["accounts"], link.tg_id)):
            await reply(invite)
        return
    acc = data["accounts"].access(user_id, now())
    if acc.active and data["accounts"].links_of(user_id):  # a payment is open: say it hasn't come yet
        await reply("Payment not received yet.\nJust paid? Give it a minute. I'll message you when it arrives.\n"
                    f"Your current plan runs until {date_text(acc.paid_until)}"
                    + ("; an upgrade starts as soon as it's paid." if is_upgrade(acc, now())
                       else "; the new one starts after that."))
    elif acc.active:
        await reply(f"✓ Plan active until {date_text(acc.paid_until)}.")
    else:
        await reply("Payment not received yet.\nJust paid? Give it a minute. I'll message you when it arrives.")


async def _push(bot, user_id: int, text: str, buttons=None) -> None:
    """A message the person did not ask for (payment arrived, plan ending). Never breaks the caller."""
    try:
        await bot.send_message(chat_id=user_id, text=text, reply_markup=buttons)
    except Forbidden:
        log.info("user %s has blocked the bot", user_id)
    except (TimedOut, NetworkError):
        log.warning("message to %s not delivered", user_id)


async def check_payments(app) -> None:
    """Credit every unpaid link Razorpay now says is paid, and tell its owner."""
    data = app.bot_data
    if not (data.get("razorpay") and data.get("accounts")):
        return
    for link in data["accounts"].pending_links():
        credit = await _settle(app, link)
        if credit:
            await _tell_paid(app, link, credit)


async def send_reminders(app) -> None:
    data = app.bot_data
    accounts: Accounts | None = data.get("accounts")
    if not accounts:
        return
    for user_id, until in accounts.due_reminders(now(), REMIND_DAYS):
        plan = user_plan(user_id, data)
        buttons = pay_button(plan, "Renew") if data.get("razorpay") else None
        await _push(app.bot, user_id, f"Your {plan.name} plan ends on {date_text(until)}.\n"
                    f"Renew now: {plan.days} days are added after that date.", buttons)
        accounts.mark_reminded(user_id, until)


async def _billing_loop(app) -> None:
    """Every minute: payments and reminders (when payments are on), deleting idle statements and old forwards."""
    while True:
        for job in (check_payments, send_reminders, delete_forwards, write_numbers):
            try:
                await job(app)
            except Exception as e:
                log.error("%s failed\n%s", job.__name__, stack_only(e))
        try:
            sweep(app)
        except Exception as e:
            log.error("sweep failed\n%s", stack_only(e))
        await asyncio.sleep(PAYMENT_CHECK_EVERY)


async def grant(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner only: /grant ID DAYS [PLAN] [paid] gives someone days on a plan (starter, pro or business;
    pro when not named): free days (a demo, a goodwill gift), or, with "paid", days they paid the
    owner for outside the bot, announced with the same message as a payment."""
    user_id = update.effective_user.id
    if not is_owner(user_id, context):
        log.info("refused /grant from %s", user_id)
        return
    accounts: Accounts | None = context.application.bot_data.get("accounts")
    args = list(context.args or [])
    paid = bool(args) and args[-1].lower() == "paid"
    if paid:
        args.pop()
    plans = {p.id: p for p in _plans(context.application.bot_data)}
    called = args[2].lower() if len(args) == 3 else DEFAULT_PLAN
    plan_id = next((p.id for p in plans.values() if p.name.lower() == called), called)
    if (not accounts or len(args) not in (2, 3) or not args[0].isdigit() or not args[1].isdigit()
            or not 0 < int(args[1]) <= 366 or plan_id not in plans):
        await update.message.reply_text("Use: /grant ID DAYS [PLAN] [paid]   for example /grant 12345678 30 pro\n"
                                        "Add paid if they paid you outside the bot: they get the payment message.\n"
                                        f"Plans: {', '.join(p.name.lower() for p in plans.values())}")
        return
    who, days = accounts.holder_of(int(args[0])), int(args[1])  # a team member's id: their team's buyer
    until = accounts.extend(who, days, now(), plan=plan_id)
    log.info("owner %s granted %s days to %s%s", user_id, days, who, " (paid)" if paid else "")
    text = (paid_text(until, plans[plan_id]) if paid else
            f"✓ You've been given {days} days of StatementSense, until {date_text(until)}.\n"
            "Send your statements to start.")
    await _push(context.bot, who, text, MENU)
    if paid and (invite := invite_text(context.bot, accounts, who)):
        await _push(context.bot, who, invite)
    await update.message.reply_text(f"Done: {who} now has access until {date_text(until)}.")


STATS_CUSTOMERS = 40  # customers listed in /stats (a Telegram message holds about 4,000 characters)
CLAUDE_INR_EACH = 0.10  # about what one Claude reading costs on Haiku (CLAUDE.md)


def stats_text(s, plans: tuple[Plan, ...], at: int | None = None) -> str:
    """The /stats message for the owner: payments by plan, reports, and Claude."""
    name = {p.id: p.name for p in plans} | {PERSON: "Extra people"}
    order = [p.id for p in plans] + [PERSON]
    money = lambda n: f"₹{n:,}"
    count = lambda n, one, many: f"{n} {one if n == 1 else many}"
    by_plan = sorted(s.money_all_by_plan.items(), key=lambda kv: order.index(kv[0]) if kv[0] in order else 99)
    when = datetime.fromtimestamp(at or now(), IST).strftime("%d %b %Y, %I:%M %p").lstrip("0")
    lines = [f"📊 StatementSense · {when}", "", "💰 Money"]
    lines += [f"  {name.get(k, k)}: {n} ({money(r)})" for k, (n, r) in by_plan] or ["  No payments yet"]
    if by_plan:
        lines.append(f"  Total: {count(s.paid_all, 'payment', 'payments')} ({money(s.paid_all_inr)})")
    lines += [
        "",
        "📄 Reports",
        f"  Today: {s.reports_today}",
        f"  7 days: {s.reports_7d}",
        f"  All time: {s.reports_all}",
        "",
        "🤖 Claude",
        f"  Times: {s.ai_all}",
        f"  Cost: about ₹{cost:,.2f}" if (cost := s.ai_all * CLAUDE_INR_EACH) < 100 else f"  Cost: about ₹{cost:,.0f}",
    ]
    lines += ["", "👥 Reports by customer (today · 7 days · all time)"]
    shown = s.reports_by_customer[:STATS_CUSTOMERS]
    three = lambda n: f"{n[0]} · {n[1]} · {n[2]}"
    for buyer, people in shown:
        if len(people) == 1:
            lines.append(f"  {buyer}: {three(people[0][1])}")
        else:
            total = tuple(sum(n[k] for _, n in people) for k in range(3))
            lines.append(f"  {buyer} (team of {len(people)}): {three(total)}")
            lines += [f"     {who}: {three(n)}" for who, n in people]
    if not shown:
        lines.append("  None yet")
    if len(s.reports_by_customer) > len(shown):
        lines.append(f"  …and {len(s.reports_by_customer) - len(shown)} more")
    if s.refunds_needed:
        lines += ["", f"⚠ Refunds to do: {s.refunds_needed}. Refund them in the Razorpay dashboard."]
    return "\n".join(lines)


async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin only (ADMIN_ID, or every owner when it is not set): /stats shows the numbers."""
    user_id = update.effective_user.id
    data = context.application.bot_data
    admin = data.get("admin")
    if (admin and user_id != admin) or not is_owner(user_id, context):
        log.info("refused /stats from %s", user_id)
        return
    accounts: Accounts | None = data.get("accounts")
    if not accounts:
        await update.message.reply_text("No accounts yet.")
        return
    t = now()
    midnight = datetime.fromtimestamp(t, IST).replace(hour=0, minute=0, second=0, microsecond=0)
    await update.message.reply_text(stats_text(accounts.stats(t, int(midnight.timestamp())), _plans(data), t))


async def revoke(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner only: /revoke ID ends someone's plan now, for example after refunding them. They are not
    messaged; the next time they use the bot they see the plans."""
    user_id = update.effective_user.id
    if not is_owner(user_id, context):
        log.info("refused /revoke from %s", user_id)
        return
    accounts: Accounts | None = context.application.bot_data.get("accounts")
    args = context.args or []
    if not accounts or len(args) != 1 or not args[0].isdigit():
        await update.message.reply_text("Use: /revoke ID   for example /revoke 12345678")
        return
    who = accounts.holder_of(int(args[0]))  # a team member's id: their team's buyer
    if accounts.end(who, now()):
        log.info("owner %s ended the plan of %s", user_id, who)
        await update.message.reply_text(f"Done: {who}'s plan has ended. Refund them in the Razorpay dashboard "
                                        "if you haven't yet.")
    else:
        await update.message.reply_text(f"{who} has no active plan.")


@in_turn
async def clear(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await allowed(update, context):
        end_session(context)
        await update.effective_message.reply_text("Cleared. Send statements when ready.")


@in_turn
async def report(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await allowed(update, context):
        return
    expired = context.user_data.pop("expired", False)
    s = session_of(context)
    if s.waiting:
        await update.effective_message.reply_text("Still waiting for the password of the last statement.")
        return
    if not s.files and expired:
        await update.effective_message.reply_text(
            f"Your statements were deleted after {SESSION_IDLE // 3600} hour unused, for privacy.\nSend them again.")
        return
    if not s.files:
        await update.effective_message.reply_text("Send at least one statement first.")
        return
    user_id = update.effective_user.id
    accounts: Accounts | None = context.application.bot_data.get("accounts")
    acc = accounts.access(user_id, now()) if accounts else None
    if acc and not is_owner(user_id, context) and acc.reports_left <= 0:
        data = context.application.bot_data
        plan = user_plan(user_id, data)
        can_buy = tuple(buyable(acc, now(), _plans(data))) if data.get("razorpay") else ()
        await update.effective_message.reply_text(
            f"You've used all {acc.allowance} reports on {plan.name}.\n"
            + ("Pick a plan to keep going: it starts now with fresh reports." if can_buy else ""),
            reply_markup=plan_buttons(can_buy, extra_for(user_id, data, acc)) if can_buy else None)
        return
    await update.effective_message.reply_text(f"📊 Making your report from {len(s.files)} statement{'s' if len(s.files) > 1 else ''}\nUsually takes 1 to 2 min.")
    await update.effective_chat.send_action(ChatAction.UPLOAD_DOCUMENT)
    out = s.folder / "report.pdf"
    delivered = False
    context.user_data["making_report"] = True
    try:
        async with heavy():
            result = await _with_progress(update, "making the report",
                                          asyncio.to_thread(service.make_report, [f.loaded for f in s.files], out))
        delivered = await _send_report(update, result)
        if delivered and accounts:
            accounts.record_report(user_id, now())
        if not delivered:
            await update.effective_message.reply_text(
                f"The report is ready, but the upload failed (slow connection).\n"
                f"Tap {MENU_REPORT} to try again. Your statements are kept.")
    except Exception:
        log.error("report failed for %s\n%s", update.effective_user.id, stack_only(sys.exc_info()[1]))
        await update.effective_message.reply_text(f"Something went wrong making the report. Nothing was saved.\nTap {MENU_CLEAR} and send the statements again.")
        delivered = True  # nothing to retry: start clean
    finally:
        context.user_data.pop("making_report", None)
        if delivered:
            end_session(context)  # the statements are deleted as soon as the report is sent


async def _send_report(update: Update, result: service.ReportResult) -> bool:
    """Upload the report, patiently. False if Telegram still would not take it."""
    for attempt in range(1, SEND_TRIES + 1):
        try:
            with result.pdf.open("rb") as fh:
                await update.effective_message.reply_document(
                    fh, filename="Statement analysis.pdf", caption=result.summary, parse_mode="HTML",
                    read_timeout=SEND_TIMEOUT, write_timeout=SEND_TIMEOUT, connect_timeout=30, pool_timeout=30)
            log.info("report sent to %s", update.effective_user.id)
            return True
        except (TimedOut, NetworkError):
            log.warning("upload to %s timed out (try %d of %d)", update.effective_user.id, attempt, SEND_TRIES)
    return False


# ---------------------------------------------------------------- statements and passwords

def _layout_reader_for(user_id: int, context: ContextTypes.DEFAULT_TYPE):
    """Claude for this person's next statement, or None: no key set, or today's Claude readings used up."""
    reader = context.application.bot_data.get("layout_reader")
    accounts: Accounts | None = context.application.bot_data.get("accounts")
    if reader is None or is_owner(user_id, context):
        return reader
    if accounts is None or accounts.ai_reads(user_id, now()) >= AI_DAILY_CAP:
        return None
    if accounts.ai_cost(now(), user_id) >= _rupees("AI_RUPEES_A_PERSON", AI_RUPEES_A_PERSON):
        return None
    if accounts.ai_cost(now()) >= _rupees("AI_RUPEES_A_DAY", AI_RUPEES_A_DAY):
        log.warning("Claude's rupees for today are used up")
        return None
    return reader


def _rupees(setting: str, usual: float) -> float:
    try:
        return float(os.environ.get(setting, "").strip() or usual)
    except ValueError:
        return usual


SMALL_HELP_SECONDS = 60  # the most of the customer's 5 minutes that what came before the self-fix takes from it


def _tokens(reader) -> tuple[int, int]:
    return getattr(reader, "tokens_in", 0), getattr(reader, "tokens_out", 0)


def _count_ai_read(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> None:
    accounts: Accounts | None = context.application.bot_data.get("accounts")
    if accounts is not None:
        accounts.record_ai_read(user_id, now())


async def _tell_solved(context: ContextTypes.DEFAULT_TYPE, user_id: int, outcome: service.FileOutcome) -> None:
    """The self-fix solved it: the owner gets one line and no statement, there is nothing to do."""
    admin = context.application.bot_data.get("admin")
    if not admin or admin == user_id:
        return
    try:
        await context.bot.send_message(admin, f"✓ Solved by itself for {user_id} ({outcome.loaded.statement.bank}).\n"
                                              f"{outcome.self_fixed[:300]}\nThe report can be made. Nothing for you to do.")
    except TelegramError as e:
        log.warning("solved message not delivered: %s", type(e).__name__)


def _say_new_format(update: Update, loop):
    """What the reader calls, from its own thread, when it asks Claude: the person is told once per statement."""
    told = False

    async def say():
        try:
            await update.effective_message.reply_text(NEW_FORMAT)
        except (TimedOut, NetworkError):
            log.warning("new-format message to %s not delivered", update.effective_user.id)

    def on_call():
        nonlocal told
        if not told:
            told = True
            asyncio.run_coroutine_threadsafe(say(), loop)
    return on_call


def _count_reading(context: ContextTypes.DEFAULT_TYPE, outcome: service.FileOutcome) -> None:
    """For the owner's page (numbers.py). One waiting for its password is not counted yet."""
    accounts: Accounts | None = context.application.bot_data.get("accounts")
    if accounts is None or outcome.status in (service.NEEDS_PASSWORD, service.WRONG_PASSWORD):
        return
    try:
        bank = outcome.loaded.statement.bank if outcome.loaded else None
        accounts.record_reading(outcome.status, None if bank == service.UNKNOWN else bank, outcome.self_fixed, now(), bool(outcome.notes))
    except Exception as e:  # noqa: BLE001 - a number must never cost anyone their report
        log.error("reading not counted: %s", type(e).__name__)


async def write_numbers(app) -> None:
    accounts = app.bot_data.get("accounts")
    if accounts is not None and now() - app.bot_data.get("numbers_at", 0) >= NUMBERS_EVERY:
        app.bot_data["numbers_at"] = now()
        await asyncio.to_thread(numbers.write, accounts, now(), _rupees("AI_RUPEES_A_DAY", AI_RUPEES_A_DAY))


async def _read(update: Update, context: ContextTypes.DEFAULT_TYPE, path: Path, password: str | None,
                remembered: bool = False) -> None:
    s = session_of(context)
    user_id = update.effective_user.id

    async def read():
        # First in a process of its own: a file made to break us breaks only that
        if not is_excel(path) and (found := await asyncio.to_thread(safety.look_apart, path, password)):
            return service.refused(path.name, found)
        async with heavy():  # another person's statement may be ahead in the queue: the messages cover that wait too
            reader = _layout_reader_for(user_id, context)
            if reader is None:
                return await asyncio.to_thread(service.read_file, path, password)
            before = reader.calls  # one statement at a time (BUSY), so the difference is this one's
            tokens = _tokens(reader)
            say = reader.on_call = _say_new_format(update, asyncio.get_running_loop())
            purse = Purse(getattr(reader, "client", None), started=time.monotonic(), on_call=say)
            try:
                outcome = await asyncio.to_thread(service.read_file, path, password, layout_reader=reader)
            finally:
                reader.on_call = None
                asked = reader.calls > before
                if asked:
                    _count_ai_read(context, user_id)
            purse.inr = price(getattr(reader, "model", HAIKU), *(b - a for a, b in zip(tokens, _tokens(reader), strict=True)))
        if service.wants_self_fix(path, outcome, reader):
            async with FIXING:
                purse.started = max(purse.started, time.monotonic() - SMALL_HELP_SECONDS)  # not the wait for another's
                outcome = await asyncio.to_thread(service.self_fix, path, password, outcome, reader, purse)
            if purse.calls and not asked:
                _count_ai_read(context, user_id)
        if purse.inr and (accounts := context.application.bot_data.get("accounts")) is not None:
            accounts.record_ai_cost(user_id, purse.inr, now())
        return outcome
    outcome = await _with_progress(update, "reading the statement", read())
    _count_reading(context, outcome)
    name = s.shown(outcome.name)
    number = Path(outcome.name).stem
    pos = f" ({number} of {s.count})" if s.count > 1 and number.isdigit() else ""
    if outcome.status == service.NEEDS_PASSWORD:
        s.waiting, s.tries = path, 0
        await update.effective_message.reply_text(f"🔒 {name}{pos} is locked.\nSend only its password. I'll try to delete your message.")
    elif outcome.status == service.WRONG_PASSWORD and remembered:
        s.password, s.waiting, s.tries = None, path, 0  # its own password, and all three tries for it
        await update.effective_message.reply_text(f"🔒 {name}{pos} has a different password.\nSend only its password. I'll try to delete your message.")
    elif outcome.status == service.WRONG_PASSWORD:
        s.tries += 1
        if s.tries >= MAX_PASSWORD_TRIES:
            s.waiting = None
            path.unlink(missing_ok=True)
            await update.effective_message.reply_text(f"{name}: too many wrong passwords, so I dropped it.\nSend the file again to retry.")
        else:
            await update.effective_message.reply_text("Wrong password. Try again.")
    else:
        s.waiting = None
        if outcome.status in service.WRONG_FILE:
            path.unlink(missing_ok=True)
            await update.effective_message.reply_text(f"✕ {name}\n{outcome.message}{_count_wrong_file(update, context)}")
        elif outcome.ok:
            _count_right_file(context, user_id)
            if password:
                s.password = password  # the next statement of this borrower is probably locked with it too
            s.files.append(outcome)
            if outcome.self_fixed:
                if not (_for_review(outcome) and await _send_to_developer(update, context, path, password, outcome)):
                    await _tell_solved(context, user_id, outcome)
            elif getattr(outcome.loaded, "new_layout", "") or outcome.status == service.CHECK or _for_review(outcome):
                await _send_to_developer(update, context, path, password, outcome)  # so the layout gets fixed
            mark = "⚠" if outcome.status in (service.SUSPICIOUS, service.CHECK) else "✓"
            await update.effective_message.reply_text(f"{mark} {name}\n{outcome.message}", reply_markup=AFTER_STATEMENT)
        else:
            sent = await _send_to_developer(update, context, path, password, outcome)
            path.unlink(missing_ok=True)
            await update.effective_message.reply_text(
                f"✕ {name}\nThis format isn't supported currently. You'll get the report soon."
                if sent else f"✕ {name}\n{outcome.message}")
    if s.waiting is None and s.queue:  # this one is settled: on to the next file that arrived meanwhile
        nxt = s.queue.pop(0)
        await update.effective_message.reply_text(f"📄 Reading {s.shown(nxt.name)}…")
        await _read(update, context, nxt, s.password, remembered=s.password is not None)


def _count_wrong_file(update: Update, context: ContextTypes.DEFAULT_TYPE) -> str:
    """What to add to the refusal: a warning before the third, and then that uploads stop for a while."""
    accounts: Accounts | None = context.application.bot_data.get("accounts")
    user_id = update.effective_user.id
    if accounts is None or is_owner(user_id, context):
        return ""
    sent = getattr(update.effective_message, "date", None)
    count, until = accounts.wrong_file(user_id, now(), int(sent.timestamp()) if isinstance(sent, datetime) else None)
    if until:
        return f"\n\n⛔ {count} wrong files. Uploads are stopped for {'24 hours' if until - now() > HOUR else '1 hour'}."
    return f"\n\n⚠ One more wrong file and uploads stop for {'24 hours' if count > WRONG_FILES else '1 hour'}." if count % WRONG_FILES == WRONG_FILES - 1 else ""


def _count_right_file(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> None:
    accounts: Accounts | None = context.application.bot_data.get("accounts")
    if accounts is not None:
        accounts.right_file(user_id)


async def _paused(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    accounts: Accounts | None = context.application.bot_data.get("accounts")
    user_id = update.effective_user.id
    until = accounts.uploads_paused_until(user_id, now()) if accounts and not is_owner(user_id, context) else 0
    if until:
        when = datetime.fromtimestamp(until, IST).strftime("%d %b, %I:%M %p").lstrip("0")
        await update.effective_message.reply_text(f"⛔ Uploads are paused until {when}: too many files that were not bank statements.")
    return bool(until)


def _for_review(outcome: service.FileOutcome) -> bool:
    """While the readers are new, the owner also sees what was marked SUSPICIOUS (is it our reader?) and what
    step 2c or the self-fix put right. SEND_FOR_REVIEW=off in .env stops these; statements we cannot read always come."""
    return (os.environ.get("SEND_FOR_REVIEW", "").strip().lower() != "off"
            and (outcome.status == service.SUSPICIOUS or outcome.repaired or bool(outcome.self_fixed)))


async def _send_to_developer(update: Update, context: ContextTypes.DEFAULT_TYPE, path: Path,
                             password: str | None, outcome: service.FileOutcome) -> bool:
    """Pass a statement we cannot read, or one read only by a new-layout step, to the developer, unlocked
    so the password never travels. True when it was delivered."""
    admin = context.application.bot_data.get("admin")
    user_id = update.effective_user.id
    new_layout = getattr(outcome.loaded, "new_layout", "") if outcome.status == service.OK and not outcome.self_fixed else ""
    wanted = (service.REJECTED, service.UNREADABLE, service.CHECK)
    if not admin or admin == user_id or not (new_layout or outcome.status in wanted or _for_review(outcome)):
        return False
    with path.open("rb") as fh:
        if fh.read(5) != b"%PDF-" and not is_excel(path):  # not a statement at all: nothing to add support for
            return False
    s = session_of(context)
    copy = path.with_name(f"{path.stem}_open{path.suffix}") if password else None
    clean: Path | None = None
    try:
        if copy:
            await asyncio.to_thread(save_unlocked, path, password, copy)
        if await asyncio.to_thread(safety.extras, copy or path):  # a script or an attachment: the owner's PDF program would open it
            clean = path.with_name(f"{path.stem}_clean{path.suffix}")
            if not await asyncio.to_thread(safety.clean_copy, copy or path, None, clean):
                log.warning("statement from %s not sent to the developer: it could not be cleaned", user_id)
                return False
        with (clean or copy or path).open("rb") as fh:
            caption = (f"Opening balance to check for {user_id}: the report was made. Is it printed in a new place?\n"
                       f"{outcome.message[:300]}"
                       if getattr(outcome.loaded, "opening_unclear", False) else
                       f"Read automatically ({new_layout}) for {user_id}: every balance adds up.\n"
                       "Check it and add the attached file to analyser/readers/profiles/, so it reads at step 1."
                       if new_layout else
                       f"Read with gaps for {user_id}: the report was made. Some amounts sit off their rows or "
                       f"could not be read.\n{outcome.message[:300]}"
                       if outcome.status == service.CHECK else
                       f"Marked SUSPICIOUS for {user_id}: the report was made. Check it is the statement and not our "
                       f"reader.\n{outcome.message[:300]}"
                       if outcome.status == service.SUSPICIOUS else
                       f"✓ Solved by Claude's own fix for {user_id}: the report was made, every balance adds up. "
                       f"Please cross-check it.\n{outcome.self_fixed[:300]}\n{outcome.message[:200]}"
                       if outcome.self_fixed else
                       f"Misplaced entries repaired for {user_id}: the report was made. The layout needs a look.\n"
                       f"{outcome.message[:300]}"
                       if outcome.repaired else
                       f"Unsupported statement from {user_id}\n{outcome.status}: {outcome.message[:300]}\n"
                       f"When it works, reply /sendreport to this message (or send /notify {user_id} to "
                       "ask them to send it again).") + (f"\n\nClaude tried:\n{outcome.notes}" if outcome.notes and not outcome.self_fixed else "") + FORWARD_NOTE
            sent = [await context.bot.send_document(chat_id=admin, document=fh, filename=s.shown(path.name),
                                                    caption=caption)]
        if new_layout:
            profile = yaml.safe_dump(outcome.loaded.suggested_profile, allow_unicode=True, sort_keys=False)
            name = str(outcome.loaded.suggested_profile.get("id") or "new_bank")
            sent.append(await context.bot.send_document(chat_id=admin, document=io.BytesIO(profile.encode()),
                                                        filename=f"{name}.yaml"))
        _mark_for_deletion(context.application, admin, sent, customer_id=user_id)
        log.info("%s statement from %s sent to the developer", "new-layout" if new_layout else "unsupported", user_id)
        return True
    except (TelegramError, OSError) as e:
        log.warning("statement from %s not sent to the developer: %s", user_id, type(e).__name__)
        return False
    except Exception as e:  # e.g. the unlocked copy could not be made
        log.error("statement from %s not sent to the developer\n%s", user_id, stack_only(e))
        return False
    finally:
        for made in (copy, clean):
            if made:
                made.unlink(missing_ok=True)


FORWARD_NOTE = "\n\nThis will be deleted from this chat in 2 days: save what you need to your laptop."


def _mark_for_deletion(app, chat_id: int, messages, customer_id: int | None = None) -> None:
    """Remember the forwarded messages, so delete_forwards removes them after FORWARD_KEEP, even after a restart."""
    accounts: Accounts | None = app.bot_data.get("accounts")
    if not accounts:
        log.warning("no database: forwarded statements will not be deleted automatically")
        return
    for m in messages:
        if getattr(m, "message_id", None) is not None:
            accounts.add_forward(chat_id, m.message_id, now() + FORWARD_KEEP, customer_id)


async def delete_forwards(app) -> None:
    """Delete forwarded statements whose FORWARD_KEEP is over. One that is already gone is forgotten; on a
    network error it is tried again next minute, until Telegram's 48 hours are over."""
    accounts: Accounts | None = app.bot_data.get("accounts")
    if not accounts:
        return
    t = now()
    too_late = set(accounts.due_forwards(t - FORWARD_GRACE))
    for chat_id, message_id in accounts.due_forwards(t):
        try:
            await app.bot.delete_message(chat_id=chat_id, message_id=message_id)
            log.info("forwarded statement %s deleted from the developer's chat", message_id)
        except BadRequest:  # already deleted by hand, or too old to delete
            log.warning("forwarded statement %s was not deleted (already gone, or too old): check by hand", message_id)
        except (TelegramError, OSError) as e:
            if (chat_id, message_id) not in too_late:
                continue  # try again next minute
            log.warning("forwarded statement %s could not be deleted (%s): delete it by hand",
                        message_id, type(e).__name__)
        accounts.forget_forward(chat_id, message_id)


async def notify(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner only: /notify ID tells someone the format of their statement now works."""
    user_id = update.effective_user.id
    if not is_owner(user_id, context):
        log.info("refused /notify from %s", user_id)
        return
    args = context.args or []
    if len(args) != 1 or not args[0].isdigit():
        await update.message.reply_text("Use: /notify ID   for example /notify 12345678")
        return
    who = int(args[0])
    await _push(context.bot, who, "✓ Your bank's statement format now works.\nSend the statement again to get the report.",
                MENU)
    log.info("owner %s told %s their format works", user_id, who)
    await update.message.reply_text(f"Told {who}.")


CUSTOMER_IN_CAPTION = re.compile(r"\b(?:from|for) (\d+)\b")


async def sendreport(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner only, as a reply to a statement the bot forwarded: read it again (with the reader as it is
    now) and, if it reads, send its report to the customer. Free: it uses none of their reports. The copy
    and the report are deleted straight after."""
    user_id = update.effective_user.id
    if not is_owner(user_id, context):
        log.info("refused /sendreport from %s", user_id)
        return
    reply = update.message.reply_text
    replied = getattr(update.message, "reply_to_message", None)
    doc = getattr(replied, "document", None)
    if doc is None:
        await reply("Reply /sendreport to the statement PDF the bot sent you.")
        return
    args = context.args or []
    typed = int(args[0]) if args and args[0].isdigit() else None
    accounts: Accounts | None = context.application.bot_data.get("accounts")
    sender = accounts.forward_customer(user_id, getattr(replied, "message_id", None)) \
        if accounts else None
    if sender is not None and typed is not None and typed != sender:
        await reply(f"That PDF came from {sender}, not {typed}. Nothing was sent.")
        return
    who = sender if sender is not None else typed
    if who is None:  # forwarded before senders were kept: the caption names them, but it must be typed
        found = CUSTOMER_IN_CAPTION.search(getattr(replied, "caption", "") or "")
        await reply("I don't know who sent that PDF. Check the id in its caption and reply with: "
                    + (f"/sendreport {found.group(1)}" if found else "/sendreport ID"))
        return
    folder = Path(tempfile.mkdtemp(prefix="sendreport_"))
    try:
        path = folder / f"statement{file_kind(doc) or '.pdf'}"  # some banks' ".xls" is told by its name
        await (await doc.get_file()).download_to_drive(path)
        reader = context.application.bot_data.get("layout_reader")
        async with heavy():
            outcome = await asyncio.to_thread(service.read_file, path, None, layout_reader=reader)
            if not outcome.ok:
                await reply(f"It still doesn't read ({outcome.status}): {outcome.message[:300]}\n"
                            f"Nothing was sent to {who}.")
                return
            result = await asyncio.to_thread(service.make_report, [outcome.loaded], folder / "report.pdf")
        caption = fit(f"✓ Here's the report for {escape(getattr(doc, 'file_name', '') or 'your statement')}.\n\n"
                      f"{result.summary}")
        if await _send_report_to(context.bot, who, result, caption):
            log.info("owner %s sent the report of a fixed statement to %s", user_id, who)
            await reply(f"✓ Sent the report to {who}.\n{outcome.message[:300]}")
        else:
            await reply(f"Could not send the report to {who} (they blocked the bot, or Telegram timed out).")
    except Exception as e:  # a failed download or report must not take the bot down
        log.error("/sendreport for %s failed\n%s", who, stack_only(e))
        await reply(f"Something went wrong; nothing was sent to {who}.")
    finally:
        shutil.rmtree(folder, ignore_errors=True)


async def _send_report_to(bot, chat_id: int, result: service.ReportResult, caption: str) -> bool:
    """Upload a report into someone else's chat, patiently. False if they blocked the bot or it timed out."""
    for attempt in range(1, SEND_TRIES + 1):
        try:
            with result.pdf.open("rb") as fh:
                await bot.send_document(chat_id=chat_id, document=fh, filename="Statement analysis.pdf",
                                        caption=caption, parse_mode="HTML", read_timeout=SEND_TIMEOUT, write_timeout=SEND_TIMEOUT,
                                        connect_timeout=30, pool_timeout=30)
            return True
        except Forbidden:
            return False
        except (TimedOut, NetworkError):
            log.warning("report upload to %s timed out (try %d of %d)", chat_id, attempt, SEND_TRIES)
    return False


EXCEL_TYPES = {"application/vnd.ms-excel": ".xls",
               "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx"}


def file_kind(doc) -> str:
    """".pdf", ".xlsx" or ".xls" for a file we take, by its name, else its type; "" for any other."""
    suffix = Path(doc.file_name or "").suffix.lower()
    if suffix in (".pdf", ".xlsx", ".xls"):
        return suffix
    if suffix == ".csv":  # Windows gives a CSV Excel's type
        return ""
    return ".pdf" if doc.mime_type == "application/pdf" else EXCEL_TYPES.get(doc.mime_type or "", "")


@in_turn
async def on_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await allowed(update, context):
        return
    if await _paused(update, context):
        return
    doc = update.message.document
    announced = id(doc) in context.user_data.get("announced", set())
    context.user_data.get("announced", set()).discard(id(doc))
    suffix = file_kind(doc)
    if not suffix:
        csv = (doc.file_name or "").lower().endswith(".csv")
        await update.message.reply_text("CSV files aren't supported yet. Send the PDF, or the Excel file (.xlsx, .xls)."
                                        if csv else "Send the statement as a PDF or Excel file (.xlsx, .xls).")
        return
    if doc.file_size and doc.file_size > MAX_FILE_MB * 1024 * 1024:
        await update.message.reply_text(f"That file is over {MAX_FILE_MB} MB, too big for a Telegram bot.")
        return
    s, dropped = session_for_file(context, update.message)
    if dropped:
        await update.message.reply_text("Started a new report. The statement you sent earlier was removed.\n"
                                        "To put several in one report, send them together or tap ➕ Add another.")
    if len(s.files) + len(s.queue) + (1 if s.waiting else 0) >= MAX_FILES:
        await update.message.reply_text(f"That's {MAX_FILES} statements already.\nTap {MENU_REPORT}.")
        return
    await update.effective_chat.send_action(ChatAction.TYPING)
    context.user_data.pop("expired", None)
    s.count += 1
    path = s.folder / f"{s.count}{suffix}"  # never the client's file name: it could reach a log in a traceback
    s.names[path.name] = Path(doc.file_name or f"statement{suffix}").name
    if s.waiting:  # read it once the password for the one before it has come
        await (await doc.get_file()).download_to_drive(path)
        s.queue.append(path)
        if not announced:
            await update.message.reply_text(f"📥 Queued {s.shown(path.name)}\n"
                                            f"I'll read it after the password for {s.shown(s.waiting.name)}.")
        return
    await (await doc.get_file()).download_to_drive(path)
    # Reading a long statement takes minutes and "typing…" fades after 5 s: say so, or it looks like no reply
    await update.message.reply_text(f"📄 Got {s.shown(path.name)}\nReading it now. A long one takes 1 to 3 min.")
    await _read(update, context, path, s.password, remembered=s.password is not None)


@in_turn
async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await allowed(update, context):
        return
    s = session_of(context)
    if not s.waiting:
        await update.message.reply_text(HELP)
        return
    password = update.message.text.strip()
    try:
        await update.message.delete()  # do not leave the password in the chat
    except Exception:
        pass
    await _read(update, context, s.waiting, password)


def stack_only(error: BaseException | None) -> str:
    """Where it failed (our code's stack) and what kind of error, but never its message: a reader's error
    can quote a line of the statement, or a path with the client's file name."""
    if error is None:
        return "(no error)"
    frames = "".join(traceback.format_tb(error.__traceback__))
    return f"{frames}{type(error).__module__}.{type(error).__name__} (message withheld)"


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("unhandled error\n%s", stack_only(context.error))


# ---------------------------------------------------------------- start-up

async def _start_billing(app: Application) -> None:
    app.bot_data["billing_task"] = asyncio.create_task(_billing_loop(app))


async def _stop_billing(app: Application) -> None:
    task = app.bot_data.pop("billing_task", None)
    if task:
        task.cancel()


def layout_reader_from_env():
    """Claude for new bank layouts when ANTHROPIC_API_KEY is set; None keeps the bot exactly as before."""
    if not os.environ.get("ANTHROPIC_API_KEY", "").strip():
        return None
    from analyser.layout_ai import DEFAULT_MODEL, LayoutReader
    return LayoutReader(model=os.environ.get("CLAUDE_MODEL", "").strip() or DEFAULT_MODEL)


def build_app(token: str, allowed_ids: set[int], accounts: Accounts | None = None,
              razorpay: Razorpay | None = None, plans: tuple[Plan, ...] | None = None, admin: int | None = None,
              layout_reader=None) -> Application:
    app = (Application.builder().token(token)
           .post_init(_start_billing).post_shutdown(_stop_billing)
           .read_timeout(60).write_timeout(60).connect_timeout(30).pool_timeout(30)  # downloads of statements
           # Several people at once: otherwise one long statement leaves everyone else unanswered. Reading
           # itself still goes one at a time (BUSY), and each person's messages in order (in_turn).
           .concurrent_updates(True)
           .build())
    app.bot_data.update(allowed=allowed_ids, accounts=accounts, razorpay=razorpay, plans=plans or PLANS, admin=admin,
                        layout_reader=layout_reader)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", start))
    app.add_handler(CommandHandler("privacy", privacy))
    app.add_handler(CommandHandler("terms", terms))
    app.add_handler(CommandHandler("myid", myid))
    app.add_handler(CommandHandler("clear", clear))
    app.add_handler(CommandHandler("report", report))
    app.add_handler(CommandHandler(["plan", "pay"], plan_cmd))
    app.add_handler(CommandHandler("grant", grant))
    app.add_handler(CommandHandler("revoke", revoke))
    app.add_handler(CommandHandler("stats", stats))
    app.add_handler(CommandHandler("notify", notify))
    app.add_handler(CommandHandler("sendreport", sendreport))
    app.add_handler(CommandHandler("team", team_cmd))
    app.add_handler(CommandHandler("leave", leave_cmd))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.Document.ALL, on_document))
    app.add_handler(MessageHandler(filters.Text([MENU_PRIVACY, *[button.text for row in MENU.keyboard for button in row]]), on_menu))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))  # after the menu: passwords
    app.add_error_handler(on_error)
    return app


def main() -> int:
    root = Path(__file__).resolve().parents[2]
    load_env_file(root / ".env")
    (root / "logs").mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(name)s %(message)s",
        handlers=[logging.StreamHandler(),  # the terminal, and a file others can read:
                  RotatingFileHandler(root / "logs" / "bot.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8")])
    logging.getLogger("httpx").setLevel(logging.WARNING)  # its URLs contain the bot token
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        print("Set TELEGRAM_BOT_TOKEN (in .env). Make a bot with @BotFather on Telegram to get one.")
        return 2
    ids = parse_allowed(os.environ.get("ALLOWED_USERS"))
    accounts = Accounts(root / "data" / "users.db")
    key_id, key_secret = os.environ.get("RAZORPAY_KEY_ID", "").strip(), os.environ.get("RAZORPAY_KEY_SECRET", "").strip()
    razorpay = Razorpay(key_id, key_secret) if key_id and key_secret else None
    if razorpay:
        mode = "TEST mode" if razorpay.test_mode else "LIVE"
        # console lines stay plain ASCII: a Windows console cannot print the rupee sign
        print(f"Payments on ({mode}): " + ", ".join(f"{p.name} Rs {p.price_inr:,} ({p.report_cap} reports)"
                                                   for p in PLANS) + f", each {PLANS[0].days} days.")
    else:
        print("Payments off (no RAZORPAY_KEY_ID/RAZORPAY_KEY_SECRET): owners and /grant only.")
        if not ids:
            print("ALLOWED_USERS is empty, so nobody can use the bot. Send /myid to it, then put that number "
                  "in .env as ALLOWED_USERS=...")
    admin_id = os.environ.get("ADMIN_ID", "").strip()
    admin = int(admin_id) if admin_id.isdigit() else (next(iter(ids)) if len(ids) == 1 else None)
    print(f"Unreadable statements go to {admin}." if admin else
          "Unreadable statements are not passed on (set ADMIN_ID to your Telegram id).")
    reader = layout_reader_from_env()
    print(f"New bank layouts: our banks' settings, then Claude ({reader.model}, {AI_DAILY_CAP} a day per customer)."
          if reader else "New bank layouts: our banks' settings only (set ANTHROPIC_API_KEY to add Claude).")
    print(f"Bot running. {len(ids)} owner(s). Press Ctrl+C to stop.")
    build_app(token, ids, accounts, razorpay, PLANS, admin, reader).run_polling(drop_pending_updates=True)
    return 0


from analyser.frontends.team_bot import leave_cmd, team_cmd  # last: team_bot imports this module
