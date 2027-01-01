# StatementSense (Analyser)

Reads Indian bank statement PDFs, checks that every balance adds up, and makes an analysis report.
Sold as a paid Telegram bot. Setup, report-making and how to add a bank are in `README.md`.

## Commands (Windows, from this folder)

- Tests, all: `.venv\Scripts\python.exe -m pytest -q` (takes 6–12 minutes; run it in the background)
- Tests, one area: `.venv\Scripts\python.exe -m pytest -q tests/test_new_bank.py tests/test_new_bank_files.py`
- Lint: `.venv\Scripts\python.exe -m ruff check .`
- One report: `.venv\Scripts\python.exe cli.py statement.pdf` (`--check-only` reads and balance-checks only)
- Bot: `.venv\Scripts\python.exe run_bot.py`. Read "The live bot" first.

Run the full suite before you say a change is done, and report the real pass/fail counts. On this laptop 3
tests are skipped, which is expected: 2 need POSIX file permissions (Linux only), and 1 needs a private
statement or password that isn't here. More skips mean private files are missing.

## The live bot: never start it from this laptop with the live token

- Live bot: AWS Lightsail, systemd service `analyser-bot` in `/home/ubuntu/Analyser`. Logs:
  `journalctl -u analyser-bot`. The local `logs/bot.log` is stale.
- The laptop `.env` holds the TEST bot (@StatementSenseTestbot). Two copies polling with one token break
  the live bot (`telegram.error.Conflict`). Check the token's bot id before running `run_bot.py`.
- A change reaches customers only after it is on the branch the server runs, then `git pull` and
  `sudo systemctl restart analyser-bot` on the server. Ask the owner to run server commands and paste
  the output.
- The server `.env` is separate from this one: a setting changed here (e.g. `CLAUDE_MODEL`) is not changed there.

## Private data

- Real statements, their passwords and reports never go into git: `tests/statements/`, `tests/expected/`,
  `tests/reports/`, `*.pdf`, `passwords.txt`, `.env`, `data/*.db`, `out/`, `logs/` (see `.gitignore`).
- Never print or paste `.env` values or `passwords.txt`. To check a setting, show only whether it is set.
- Public promises (privacy policy on telegra.ph, text in `../botfather/`): PDFs forwarded to the developer
  are deleted from that chat within 2 days (`FORWARD_KEEP`, 47 h: Telegram lets a bot delete only within
  48 h); statements are deleted once the report is sent or after 1 hour unused. A code change that breaks a promise must come with an update to the policy.

## Teams

- A plan can be shared by up to 4 people (`TEAM_INCLUDED`), ₹200 per extra person (`PERSON_PRICE_INR`). Design:
  `docs/superpowers/specs/2026-12-21-team-plans-design.md`. Bot side: `analyser/frontends/team_bot.py`.
- Every person resolves to a holder (`Accounts.holder_of`: their team's buyer, or themselves). Access, reports
  and Claude readings count by holder, so code that calls `accounts.access(user_id)` works for members as is.
  Anything that writes a plan (`extend`, `end`, payment links) must use the holder's id.

## How a statement is read

0. The first look (`safety.py`, free): a scan, a file that is no statement, or a harmful one (starts a program, opens to
   something huge) is refused: `service.WRONG_FILE`. Refuse only what is plain; in doubt the reader and Claude go on. The bot
   does it in a process of its own first (`look_apart`). Claude's "no bank statement" (`LayoutReader.said_no`) refuses too, unless
   everything adds up and the bank is named. Such files never reach the owner. Three in 24 hours pause that person's uploads for an hour, six for a
   day; a right statement starts the count again (`Accounts.wrong_file`). A copy for the owner is sent without scripts and attachments.
   Claude's cost a day is limited too: `AI_RUPEES_A_PERSON`, `AI_RUPEES_A_DAY` in `.env`.
1. Known bank: `service.read_file` → `engine.load_statement`, with a profile from
   `analyser/readers/profiles/*.yaml` (detected by IFSC/header patterns in `detect.py`).
2. Unknown bank or changed layout (`new_layout.py`):
   - 2a (free): try our generic reader, then each bank's reader settings ("the pool"). When that reads it but
     the holder's name or the bank's name is missing (`new_layout.lacks_details`), Claude is asked for them with
     the 2b call: a report should not say "NEW BANK" while Claude can name it.
   - 2b (Claude): `layout_ai.LayoutReader` sends page 1's hidden text. Claude names the columns, the bank,
     and the line and cells where the holder's name is. Our own reader then reads every page.
   - 2c (Claude, `repair.py`): a few entries that don't add up because of how they are printed. Claude moves
     printed words, never changes a number. For a new bank at least 95% of the entries must already add up.
   - Self-fix (Claude, last step before the owner; `service.self_fix` → `selffix_run.py`): Claude writes a small function
     that our code runs in a closed box (`selffix.run_code`; seccomp on Linux) and keeps only when the balances follow and
     nothing slid by one entry (`selffix.one_row_off`: the balances alone don't show that; measure with `out/selffix/pairs.py`).
     First the codes that worked for customers (`claude_memory.fixes`, the newest 15) and those in `analyser/saved_fixes/` are tried, free (measure: `out/selffix/library.py`). Then Haiku up to Rs 5, then Sonnet up to Rs 35 in total, 5 minutes (`selffix_ask.Purse`). PDFs only. Solved: the owner
     gets the PDF to cross-check (one line, no PDF, with `SEND_FOR_REVIEW=off`). Not solved: the PDF as before, with what Claude tried. `SELF_FIX=off` in `.env` stops it.
3. `verify.py` decides. Known bank: adds up = OK; the bank's own numbers don't = SUSPICIOUS; our reader missed
   something, or only the opening balance differs = "please check" (never SUSPICIOUS, never "our mistake").
   Whose mistake it is: `engine.whose_mistake` (`selffix.nothing_left`). SUSPICIOUS only when every printed figure was
   read and is in its place, and then always, however many entries are off, and never sent to Claude. In doubt it is
   ours: "please check" for a few, else refused and sent to the owner. Measure any change to it both ways:
   `out/selffix/blame.py` (good statements misread by us: 0 blamed) and `out/selffix/edited.py` (changed numbers: all found).
   Unknown bank: used when every balance adds up, or with "please check" for a few places; else refused and
   the PDF goes to the owner.

The opening balance (`verify.py`, `opening.py`): the entries prove what the account started with. A printed one that
differs is accepted for any bank when it is a balance of the first day (TMB prints it so). Otherwise, when nothing
else is off, Claude points at where it could be on the first and last page (`opening.hide_opening` hides them) and
the figure there goes through the same two checks (matches the entries, or a first-day balance). Still off: `LoadedStatement.opening_unclear`,
"Please check the opening balance", never SUSPICIOUS. Made-up cases: `tests/opening_cases.py`; live:
`tools/try_opening.py` (own ledger, Rs 5 cap).

A summary box right under the table is kept out of the last entry (`generic._leave_out_box`, only when the entry's
balance then follows). A dated row we could not read at either end of a statement (`Statement.skipped`) counts as
a break of ours in `verify`: the report says which page to check, never "every balance adds up".
A date that does not exist (31/02/2026, 2O/02/2026) still starts an entry (`generic._is_no_real_date`), which then counts the same way: `tests/test_unreadable_date.py`.

An entry cut by a page break is put back together by `generic._join_at_page_break`; the balances decide. It knows
how the statement prints its amounts (`_Printed`: rounded, or a minus for money out) and leaves out "Carried /
Brought forward" lines. A page whose last entry is cut keeps its ruled rows (`_groups_by_rules`), and one entry that is off does not switch
off the rounding fix (`_looks_rounded`). `tests/hard_statement.py` builds a 3-page PDF with any mix of the problems
banks gave us: test new fixes in combination there, since problems that are fixed one by one have still broken together.
Figures printed so far off that they sit in the neighbour's row go back (`_give_back_amounts`), only when both
balances then follow; never seen at a real bank so far.

A date printed only on the first entry of each day (`date_once_a_day`): entries without one take the last date above them.
Tried alone, after the other second readings (`engine.ALONE_METHODS`), and kept only when everything adds up; for a new bank it
is last in the pool. PDFs only so far, not Excel. Tests: `tests/test_date_once_a_day.py`.

The Telegram message (`report/message.py`) says only whose report it is and whether it adds up; for SUSPICIOUS, where
and why. Bounces, loans and money in/out are the report's job. The name on a report comes only from the
statements in it ("Statement report" when none prints one), never from an earlier one.

Excel files (.xlsx, .xls; told by their content) skip all that: `excel.py` names the columns from the heading
row and hands each row to the PDF reader's row builder. If the balances only follow with debit and credit
exchanged on every row, the headings were reversed (Axis's CSV does this) and the report says so. Claude names
the headings only when ours read nothing. `page_no` is then the sheet's row (`Statement.place`). An ".xls"
that is really a web page, XML or tabbed text is read too. An unknown bank with a few rows off gets a report with
"check row X" (never SUSPICIOUS), not a refusal. When one row an entry does not add up, or shows cut dates, `excel_spread.py` puts
entries back together that run over several rows (a PDF turned into Excel: page breaks, amounts a row higher or
lower, cut dates and amounts). An entry left unread counts as a break (`_unread`), so a part never passes as the whole. A name we are not sure of is left blank. `.csv`: not yet.

When 2a/2b works, the owner gets the PDF and a suggested profile. Profiles are never saved automatically:
the owner adds them to `readers/profiles/` by hand.

## What Claude is used for

Only when our own reader is stuck, about Rs 0.10 a call (the self-fix: more, see its limits). It never sees real amounts, account numbers or customer
names, and never gives or changes a number: our reader reads every figure and the balances must follow.

| When | What Claude does | Where |
|---|---|---|
| New bank we can't read, PDF or Excel (2b) | names the columns, the bank, and where the holder's name is | `layout_ai.py` (`LayoutReader.read`) |
| New bank read free (2a), but no bank or holder name | the same call, for the names only | `new_layout.fill_details` |
| A few entries off because of how they are printed (2c) | says which printed word belongs to which entry | `repair.py` |
| Still not read after all that (self-fix) | writes the one fix our reader is missing, as code | `selffix.py`, `selffix_run.py`, `selffix_ask.py` |
| Only the opening balance differs | points at where it could be printed | `opening.py` |

Every answer is kept on the disk (`claude_memory.py`, in `data/claude` or `AI_MEMORY`; the question only as a fingerprint), so the
same question is never paid for twice, also after a restart. Self-fix code that worked is kept there too and tried on every
later statement. To forget a bad one, delete its file in `data/claude/fixes`. Tests never touch the real folder (`conftest.py`).

A new use needs a row here and in section 3 of `../botfather/privacy_policy.txt`.

## Claude API rules

- Nothing reaches Claude unless it has gone through `layout_ai.hide_private` (or `hide_word`, `opening.hide_opening`). Only text is sent, never the
  PDF or an image. Names and addresses are hidden with or without a label. Claude points at the holder's
  name and we read it from our own copy, so a name never reaches Claude.
- Any change to what is sent needs a test showing that a real name, address and number don't get through
  (see the KOTAK_LIKE / INDIAN_LIKE pages in `tests/test_new_bank.py`).
- Model: `claude-haiku-5-5` (`layout_ai.DEFAULT_MODEL`), about Rs 0.10 a statement. Don't move to a bigger
  model unless the owner asks (they did for the self-fix: Sonnet after Haiku, 25 Dec 2026). A hidden ceiling of 30 Claude readings a day per team
  (or single buyer) guards against runaway cost (`AI_DAILY_CAP`); owners are unlimited.
- Unit tests use `FakeClaude` and cost nothing. A live test costs real money: agree a rupee budget with the
  owner first, and enforce it with one spend ledger shared by every process.
- Any script that calls the reader needs `if __name__ == "__main__":`. `readers/parallel.py` starts
  `spawn` worker processes, which re-run an unguarded script, so every paid call gets repeated.
  This once cost Rs 16 in duplicate calls.

## The owner's page on the website (`/stats`)

`numbers.py` writes the bot's numbers every 5 minutes to the folder `bot` beside `HEAVY_LOCK`; the website's report maker passes them on.
No names and only the last 4 digits of a Telegram id may be in it. What is counted by day is the table `numbers` in `accounts.py`.
The shape is `Stats` in statementsense-app's contract: change both together.

## Working style

- Write a failing test first, then the fix. Check against the real statements in `tests/statements/`.
- Work in tested steps without stopping for approval in between, and report clearly at the end.
- Say what is verified and what is not. Don't claim checks ran unless you ran them in this session.
