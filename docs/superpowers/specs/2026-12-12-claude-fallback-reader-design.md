# Claude fallback when our reader fails

Date: 2026-12-12 · Status: approved in conversation

## Why

When the bot cannot read a statement (unknown bank, or a known bank in a layout we do not handle),
the uncle gets "no report" and forwards the PDF to Roshan, who adds the bank by hand. Until that fix
lands the uncle has nothing to work with. He should instead get a report he can use straight away
(repeating loans, bounces, cash flow), clearly marked when it may be wrong, while Roshan gets the
statement to fix the reader properly.

## Goals

- A failed statement still produces a report, through Claude.
- Every report says plainly how the statement was read, and a draft says it may have mistakes.
- Roshan receives every failed statement automatically, with the reason and Claude's suggested profile.
- Cheap: Claude is called only on failure, and sends/returns as little as possible.

## Non-goals

- Claude never replaces our reader for statements it already reads.
- Claude never does the analysis (loans, bounces, flags): only the reading of rows.
- Claude-suggested profiles are never saved as real profiles automatically; Roshan adds them.
- No prompt caching (failures are rare; cache writes would cost more than they save).

## Anti-goals

- A Claude-read statement marked SUSPICIOUS. SUSPICIOUS means "may have been edited" (see the
  suspicious-statements plan); a misread is not a fake. Draft and suspicious stay separate labels.
- A known-bank statement whose balances break in a few places changing behaviour: it still goes in as
  SUSPICIOUS, exactly as today, with no Claude call.
- Any change in behaviour when no API key is set.

## Approaches considered

1. **Send the whole PDF, Claude reads every row.** Works on any layout, scans too, but costs about
   ₹40 per 10 pages on Opus, and every number is typed by Claude.
2. **Claude picks reader settings, our reader reads.** Send the text of page 1 plus the pages where the
   balance check broke; Claude returns a profile; our reader reads all pages. About ₹5 whatever the
   length, every number from the PDF. But it only helps when the layout fits switches we already have:
   of the banks added so far only Kotak would have been settings-only (Axis, DBS, Yes, Canara, TMB
   needed new reader code).
3. **Both, in order (chosen).** 2 first; if the balances still do not add up, 1. Cheap when it can be,
   always a report.

## The design

Order for each statement in `service.read_file`:

1. Our reader, as today. Balances add up → OK. Known bank, balances break in places → SUSPICIOUS, as today.
2. Only for REJECTED cases (unknown bank; known bank unreadable on most rows; known bank with no rows):
   **Claude suggests settings.** Input: layout text of page 1 plus the pages `check_pages` names (at most
   3 pages), the list of `ReaderOptions` switches with one line each, 2–3 example profiles, and for a
   known bank its current profile. Output: a profile in a fixed JSON schema (structured outputs). The
   profile is used for this statement only; the reader reads all pages; verify runs.
   Balances add up → report label "New bank layout, set up automatically: check names and a few entries".
3. If step 2 does not produce a statement whose balances add up: **Claude reads the rows** from the PDF
   (document block), returning rows in a fixed schema (date, narration, debit, credit, balance) plus
   bank name, holder, account number, period. Those rows become a `Statement` and go through verify and
   the normal analysis. Report label: red DRAFT band on every page, "Read by AI, may have mistakes",
   plus whether the balances add up and, if not, on which pages they break.
4. If Claude gives nothing usable (refusal, not a bank statement, schema failure), the bot replies as it
   does today.

In every case 2–4, the bot forwards the original PDF to Roshan's Telegram (`OWNER_ID`) with: who sent
it, the reason it failed, which step rescued it, and Claude's suggested profile as a YAML attachment.

## Settings (`.env`)

- `ANTHROPIC_API_KEY` — without it, steps 2–3 are skipped and the bot behaves exactly as today.
- `CLAUDE_MODEL` — default `claude-opus-5-5`; `claude-haiku-5-5` is the cheaper switch.
- `OWNER_ID` — Roshan's Telegram id for forwarded statements.

## Cost controls

- Called only on failure; text not PDF in step 2; at most 3 pages in step 2.
- Fixed output schema, so no repair calls. Low effort for step 2. Capped `max_tokens` for step 2;
  step 3 streams with a large cap, since rows are long.
- Each file's answer is remembered by the file's hash for the session, so a resend is not paid twice.

## Constraints

- Customer bank data leaves the machine to Anthropic in steps 2–3; the uncle's customers should be
  fine with that.
- Forwarded PDFs stay in Roshan's Telegram after the bot deletes its own copy.
- Statements longer than the API's PDF limits: step 3 is skipped and the bot says so.

## Left to the builder

- Prompt wording, exact JSON schemas, and how a Claude-read `Statement` is built from rows.
- How the DRAFT band and labels are drawn in `report.html.j2`.
- Test approach (the API is mocked in tests; one real run on the existing statements once a key is set).
