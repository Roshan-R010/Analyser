"""The message sent with a report: whose it is, and what matters, in a few plain words with space between them.

Bold is Telegram HTML, so every name is escaped. The SUSPICIOUS part uses the same sentences as page 1
(sections/suspicion.py writes them once for both).
"""
from __future__ import annotations

from html import escape as _escape

from analyser.profiles import load_profiles
from analyser.sections.suspicion import CHECK_OPENING, FRESH_COPY, MARKED

LIMIT = 1000  # Telegram takes 1,024 characters under a file


def escape(text: str) -> str:
    return _escape(text, quote=False)


MAX_LINES = 10  # pages listed in the message; the report lists all


def fit(text: str, limit: int = LIMIT) -> str:
    """Whole paragraphs only, so bold never loses its end."""
    parts = text.split("\n\n")
    while len(parts) > 1 and len("\n\n".join(parts)) > limit:
        parts.pop()
    return "\n\n".join(parts)


def _bank(bank: str) -> str:
    return {p.id: p.name for p in load_profiles()}.get(bank, bank.upper())


def _heading(r) -> str:
    starts = [s.statement.period_from for s in r.statements if s.statement.period_from]
    ends = [s.statement.period_to for s in r.statements if s.statement.period_to]
    what = _bank(r.statements[0].statement.bank) if len(r.statements) == 1 else f"{len(r.statements)} statements"
    when = f" · {min(starts):%d %b %Y} to {max(ends):%d %b %Y}" if starts and ends else ""
    return f"<b>{escape(r.borrower or 'Statement report')}</b>\n{escape(what + when)}"


def _suspicious(r) -> list[str]:
    parts = ["⚠️ <b>SUSPICIOUS</b>"]
    several = len(r.statements) > 1
    for s in r.suspicious:
        whose = f"{_bank(s.bank)} {s.account_end}".strip() if several else ""
        for p in s.places:
            where = f"{whose} · {p.where}" if whose else p.where
            parts.append("\n".join([f"<b>{escape(where)}</b>", *map(escape, p.lines), f"<b>{escape(p.gap)}</b>"]
                                   if p.gap else [f"<b>{escape(where)}</b>", *map(escape, p.lines)]))
        if s.more_places:
            shown, rest = s.lines[:MAX_LINES], len(s.lines) - MAX_LINES
            parts.append("\n".join([f"<b>{s.breaks} entries don't add up in all:</b>", *map(escape, shown),
                                    *([f"+{rest} more {'page' if rest == 1 else 'pages'}, listed in the report"] if rest > 0 else [])]))
        if not s.places:
            parts.append("\n".join(([f"<b>{escape(whose)}</b>"] if whose else []) + [escape(t) for t in s.totals]))
    parts.append(f"{MARKED}\n{FRESH_COPY}")
    return parts


def _good(r) -> str:
    """Bounces, loans and the rest are the report's job, not the message's."""
    if r.to_check:
        return "\n".join(escape(f"{s['opening']}\n{CHECK_OPENING}") if "opening" in s else
                         f"Please check {s['place']}{'s' if s['many_pages'] else ''} {s['pages']} "
                         "with the original statement." for s in r.to_check)
    if r.all_checks_ok and r.missing:
        return "\n\n".join(["✓ Every balance in these statements adds up.", *(f"⚠️ {escape(line)}" for line in r.missing_lines)])
    return "✓ Every balance adds up." if r.all_checks_ok else "Some checks failed. They are listed in the report."


def report_message(r) -> str:
    return fit("\n\n".join([_heading(r), *(_suspicious(r) if r.suspicious else [_good(r)])]))
