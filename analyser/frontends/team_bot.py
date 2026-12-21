"""Teams in the Telegram bot: one plan shared by up to TEAM_INCLUDED people through an invite link.

    /team, 👥 Team    the buyer: My team (who is in, Remove), Invite link (and New link), and
                      Add a person (₹200) once the team is full; a member: whose team they are in
    /start join_CODE  what the invite link opens: joins the team (see Accounts.join for who may)
    /leave            a member leaves their team

The plan, its reports and Claude readings belong to the buyer (Accounts.holder_of); members use them.
The log holds ids only: names stay in the database, for /team.
"""
from __future__ import annotations

import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from analyser.accounts import (
    PERSON,
    PERSON_PRICE_INR,
    TEAM_INCLUDED,
    Accounts,
    price_paise,
)
from analyser.frontends import tgbot

log = logging.getLogger("analyser.bot")

ADD_PERSON = f"➕ Add a person, ₹{PERSON_PRICE_INR}"


def _name(update: Update) -> str:
    return (getattr(update.effective_user, "first_name", "") or "Someone").strip()[:40]


def _accounts(context) -> Accounts | None:
    return context.application.bot_data.get("accounts")


def invite_link(bot, code: str) -> str:
    username = getattr(bot, "username", None) or "Statementsensebot"
    return f"https://t.me/{username}?start=join_{code}"


def add_person_button() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(ADD_PERSON, callback_data="team:person")]])


def remove_button(member_id: int, name: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(f"Remove {name}", callback_data=f"team:rm:{member_id}")]])


def _drop_session(app, user_id: int) -> None:
    """A removed member's statements in progress are deleted, as with Start over."""
    data = getattr(app, "user_data", {}).get(user_id)
    s = data.pop("session", None) if data else None
    if s:
        s.close()


async def team_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    reply = update.effective_message.reply_text
    if tgbot.is_owner(user_id, context):
        await reply("You're an owner: no team needed.")
        return
    accounts = _accounts(context)
    if accounts is None:
        return
    holder = accounts.holder_of(user_id)
    if holder != user_id:
        buyer = accounts.team_of(holder, tgbot.now()).buyer_name or "your buyer"
        await reply(f"You're in a team ({buyer}). Only {buyer} can add or remove people.\n"
                    "Send /leave to leave the team.")
        return
    code = accounts.team_code(user_id, _name(update))
    if code is None:
        _, buttons = tgbot.paywall(user_id, context)
        await reply(f"Buy a plan first, then invite your team here (up to {TEAM_INCLUDED} people share one plan).",
                    reply_markup=buttons)
        return
    t = tgbot.now()
    team, acc = accounts.team_of(user_id, t), accounts.access(user_id, t)
    rows = [[InlineKeyboardButton("👥 My team", callback_data="team:list"),
             InlineKeyboardButton("🔗 Invite link", callback_data="team:link")]]
    if team.size >= team.capacity and acc.active and context.application.bot_data.get("razorpay"):
        rows.append([InlineKeyboardButton(ADD_PERSON, callback_data="team:person")])
    await reply(f"👥 Your team: {team.size} of {team.capacity} people.\n"
                f"Reports: {acc.reports_used} of {acc.allowance} used, shared by everyone.",
                reply_markup=InlineKeyboardMarkup(rows))


async def _show_members(update: Update, context) -> None:
    """My team: who is in, their reports this plan, and a Remove button each."""
    user_id = update.effective_user.id
    team = _accounts(context).team_of(user_id, tgbot.now())
    lines = [f"👥 {team.size} of {team.capacity} people", f"  You: {team.buyer_reports} reports"]
    lines += [f"  {m.name}: {m.reports} reports" for m in team.members]
    if not team.members:
        lines.append("Nobody else yet: tap 🔗 Invite link and send it to your staff.")
    rows = [[InlineKeyboardButton(f"Remove {m.name}", callback_data=f"team:rm:{m.id}")] for m in team.members]
    await update.effective_message.reply_text("\n".join(lines),
                                              reply_markup=InlineKeyboardMarkup(rows) if rows else None)


async def _show_link(update: Update, context, code: str, new: bool = False) -> None:
    head = "New link made. The old one no longer works." if new else \
        "Send this link to your staff (on WhatsApp, for example). They tap it and they're in:"
    await update.effective_message.reply_text(
        f"{head}\n{invite_link(context.bot, code)}\n\nUp to {TEAM_INCLUDED} people are included. "
        f"Each extra person is ₹{PERSON_PRICE_INR} until the plan's end date.",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔗 New link", callback_data="team:new")]]))


async def join_from_start(update: Update, context: ContextTypes.DEFAULT_TYPE, code: str) -> None:
    """What the invite link does when a staff member taps it."""
    user_id = update.effective_user.id
    reply = update.effective_message.reply_text
    if tgbot.is_owner(user_id, context):
        await reply("You're an owner: no team needed.", reply_markup=tgbot.MENU)
        return
    accounts = _accounts(context)
    if accounts is None:
        return
    name, t = _name(update), tgbot.now()
    j = accounts.join(code, user_id, name, t)
    log.info("join by %s: %s", user_id, j.status)
    if j.status == "joined":
        acc = accounts.access(user_id, t)
        await tgbot._push(context.bot, j.buyer_id, f"{name} joined your team.", remove_button(user_id, name))
        if not acc.active:
            text, buttons = tgbot.paywall(user_id, context)
            await reply(f"You're in a team now ({j.buyer_name}).\n{text}", reply_markup=buttons)
            return
        plan = tgbot.user_plan(user_id, context.application.bot_data)
        await reply(f"✓ You're in a team now ({j.buyer_name}). {plan.name} plan: {acc.reports_left} of "
                    f"{acc.allowance} reports left, ends {tgbot.date_text(acc.paid_until)}.\n\n{tgbot.HELP}",
                    reply_markup=tgbot.MENU)
    elif j.status == "full":
        await reply("The team is full.")
        buttons = add_person_button() if context.application.bot_data.get("razorpay") else None
        await tgbot._push(context.bot, j.buyer_id, f"{name} tried to join, but your team is full.", buttons)
    else:
        await reply({
            "bad_code": "This invite link doesn't work any more. Ask for a new one.",
            "own_team_link": "That's your own team's link. Send it to the people you want in your team.",
            "already_in": "You're already in this team.",
            "other_team": "You're in another team. Send /leave first, then tap the link again.",
            "has_team": "You have your own team. Remove its people in /team first, then tap the link again.",
            "own_plan": f"You have your own plan until {tgbot.date_text(j.until or t)}. "
                        "Join when it ends, or keep using yours.",
        }[j.status])


async def leave_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    accounts = _accounts(context)
    if accounts is None:
        return
    user_id = update.effective_user.id
    buyer = accounts.leave(user_id)
    if buyer is None:
        await update.effective_message.reply_text("You're not in a team.")
        return
    tgbot.end_session(context)
    log.info("%s left the team of %s", user_id, buyer)
    await update.effective_message.reply_text("You left the team.")
    await tgbot._push(context.bot, buyer, f"{_name(update)} left your team.")


async def on_team_button(update: Update, context: ContextTypes.DEFAULT_TYPE, data: str) -> None:
    """team:list (My team), team:link (Invite link), team:rm:<id> (Remove), team:new (New link),
    team:person (Add a person). The buyer's only."""
    accounts = _accounts(context)
    user_id = update.effective_user.id
    reply = update.effective_message.reply_text
    if accounts is None or accounts.holder_of(user_id) != user_id:
        return
    if data in ("team:list", "team:link") and accounts.team_code(user_id, _name(update)) is None:
        text, buttons = tgbot.paywall(user_id, context)
        await reply(text, reply_markup=buttons)
    elif data == "team:list":
        await _show_members(update, context)
    elif data == "team:link":
        await _show_link(update, context, accounts.team_code(user_id, _name(update)))
    elif data.startswith("team:rm:") and data[8:].isdigit():
        member = int(data[8:])
        team = accounts.team_of(user_id, tgbot.now())
        name = next((m.name for m in team.members if m.id == member), "")
        if not accounts.remove(user_id, member):
            await reply("They're not in your team any more.")
            return
        _drop_session(context.application, member)
        log.info("%s removed %s from their team", user_id, member)
        await reply(f"Removed {name}.")
        await tgbot._push(context.bot, member, f"You were removed from {team.buyer_name}'s team."
                          if team.buyer_name else "You were removed from your team.")
    elif data == "team:new":
        code = accounts.team_code(user_id, _name(update), new=True)
        if code:
            await _show_link(update, context, code, new=True)
    elif data == "team:person":
        acc = accounts.access(user_id, tgbot.now())
        if not acc.active:
            text, buttons = tgbot.paywall(user_id, context)
            await reply(text, reply_markup=buttons)
            return
        await tgbot.open_payment(update, context, holder=user_id, plan_id=PERSON, extra=1, days=0,
                                 amount_paise=price_paise(None, 1),
                                 description="StatementSense: one more team member",
                                 text=f"One more person: ₹{PERSON_PRICE_INR}, until "
                                      f"{tgbot.date_text(acc.paid_until)}.")
