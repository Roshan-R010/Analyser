# Automation (self-fix): test tracker

**Goal:** every good statement gets its report without coming to the owner. When our reader fails on a new layout,
Claude writes one small fix, and our own code checks it.

Started 24 Dec 2026. Last updated 26 Dec 2026. After each test run: update the table in part 1, and add a line to part 3.

## 1. Tests we have

| # | Test | What it proves | Must be | Last result | Date | Cost | Status |
|---|---|---|---|---|---|---|---|
| 1 | Fresh problems | Claude solves layouts nobody has seen before. **The honest score** | As high as possible, 0 wrong accepted | 2 of 3 (the set of 10 before it: 5 of 10) | 24 Dec | Free (Pro plan) | 🟡 Improve |
| 2 | All solved cases, asked again | The same problems still get solved, all on one version | 0 wrong accepted | 34 of 39 right, 0 wrong accepted | 24 Dec | Free (Pro plan) | 🟡 Answers vary per run |
| 3 | Saved fixes, replayed | Our changes don't break fixes that worked | All right | **41 of 41** | 25 Dec | Free | ✅ |
| 4 | Real API check | It works with the API the live bot uses | All right | 5 of 5, ₹3.88, average 82 seconds | 25 Dec | Real money | ✅ |
| 5 | Good statements we misread | We never blame the bank for **our** mistake | 0 blamed | **0 of 210** (old rule: 67) | 25 Dec | Free | ✅ |
| 6 | The first 45 misread cases | The same as 5, on a fixed set | 0 blamed | **0 of 45** | 25 Dec | Free | ✅ |
| 7 | Numbers changed in the PDF | Wrong printed numbers are always SUSPICIOUS, however many | All SUSPICIOUS | **202 of 202** | 25 Dec | Free | ✅ |
| 8 | Descriptions | Names and text stay right after a fix | All exact | 29 of 41 cases fully right | 25 Dec | Free | 🟡 Improve |
| 9 | Self-fix unit tests | Each small rule works | All pass | 159 of 159 | 25 Dec | Free | ✅ |
| 10 | Full test suite | Nothing else in the bot broke | 0 failed | 1,416 passed, 10 skipped (7 of them run only on Linux) | 25 Dec | Free | ✅ |
| 23 | Two odd ways of printing at once, every saved fix (`out/selffix/pairs.py`) | A fix whose balances follow but whose names or amounts slid by one entry is refused | 0 wrong figures accepted | **0 in 60 pairs tried** (before the check: 3 kinds got through) | 25 Dec | Free | ✅ |

## 2. Tests still to make

| # | Test | Needed for | Status |
|---|---|---|---|
| 11 | Self-fix inside the bot: solved, not solved, same file twice, no network, other customers don't wait | Putting it in the bot | ✅ 25 Dec with a faked Claude (`tests/test_selffix_bot.py`), and once with the real one, ₹1.13 |
| 12 | Limits per statement: Haiku ₹5, Sonnet the rest, ₹35 in total, 5 minutes | Putting it in the bot | ✅ 25 Dec (`tests/test_selffix_limits.py`) |
| 13 | Claude's code can't reach files, internet or secrets on the server | Putting it in the bot | 🟡 7 of 7 escapes stopped on Ubuntu 24.04 and Debian (corrected test, in Docker). Still to pass on the server itself |
| 14 | A saved code is tried first, and ignored when the balances don't follow | Saving codes | ✅ 25 Dec: 28 of 35 statements they were not written for solved free, 0 wrong (`out/selffix/library.py`) |
| 15 | The owner's message for a new code, and its Remove button | Saving codes | ⬜ |
| 16 | The command that copies saved codes to the laptop | Saving codes | ⬜ |
| 17 | No customer name, number or amount in what is sent or saved | Privacy | 🟡 Sent: tested. Saved: not yet |
| 18 | Whose mistake it is, in Excel files | Same rule everywhere | ⬜ |
| 19 | Whose mistake it is, when only the printed total is off | Same rule everywhere | ⬜ |
| 20 | Whose mistake it is, in statements of over 2,500 entries | Same rule everywhere | ⬜ |
| 21 | Cut page without a description column (our reader crashes; the bot refuses it) | Our reader | ⬜ |
| 22 | A new fresh set of 3 | Honest score of the latest version | ⬜ Only when the owner says so |

## 3. History

| Date | Test | Result | What we learned |
|---|---|---|---|
| 24 Dec | First exam, with hints in the question | Not counted | Hints prove little. Rule since then: no hints |
| 24 Dec | 15 hard cases, no hints | 11 of 15 | Several misses were our own wrong facts, not Claude |
| 24 Dec | Fresh set 1 | 2 of 10 | We sent too much and refused right answers |
| 24 Dec | Fresh set 2 | 5 of 10 | Send few records: one broken, one or two right |
| 24 Dec | Fresh set 3 | 5 of 10 | Sonnet is worth asking when Haiku fails |
| 24 Dec | Fresh set 4 | 2 of 3 | |
| 24 Dec | All 39 solved cases on one version | 34 right, 0 wrong accepted | |
| 25 Dec | The 5 that failed, asked twice more, nothing changed | 9 of 10 right | Answers vary, so a failed statement gets one fresh start |
| 25 Dec | Real API, 5 statements | 5 of 5 | "About 2 min" is a fair message |
| 25 Dec | Changed numbers, first run | Many went to Claude | Totals, PIN codes and page numbers were taken for missed amounts |
| 25 Dec | Good statements we misread, first run | Old rule: 19 of 64 blamed on the bank | The live bot can call a good statement SUSPICIOUS |
| 25 Dec | The same, after the fix, on two fresh sets | 0 of 210 | If the amount a balance needs is printed right there, it is our mistake |
| 25 Dec | Changed numbers, every statement | 202 of 202 SUSPICIOUS | |
| 25 Dec | Real Claude through the bot, 2 made-up statements | 1 solved, 1 "check page 3" (₹1.13) | The second was read right in all 32 entries: a box under the table, when dates are printed once a day, is taken for an unread entry. Never seen at a real bank |
| 25 Dec | Good statements read as a new bank | 0 of 110 misread ones blamed on the bank | The whose-mistake rule holds for new banks too |
| 25 Dec | The 41 saved codes on statements they were not written for | 28 of 35 solved free, 0 wrong | They are in the bot now, tried before Claude is asked |
| 25 Dec | A made-up statement with two oddities | A saved fix gave every entry its neighbour's figures, and it was accepted | "Every balance follows" is not enough: `selffix.one_row_off` now also looks at the ends of the statement and at what is printed on one line. Our normal reader: 78 right, 0 wrong |
| 25 Dec | Descriptions in the same pairs | In a few, part of a two-line name is missing | Known, not fixed: the report says "check the name and a few entries" |
| 25 Dec | The closed box, on the server | 7 failed, 21 passed | The test was wrong, not the box: it crashed on Ubuntu before trying the box, and on Debian it could pass for the wrong reason. Corrected, with a harmless run that must get through: 29 passed on both |

API money so far: **₹79.99**.

## 4. Which to run, and when

| You changed | Run |
|---|---|
| What is sent to Claude, or how its fix is checked | 3, 9; then 2, only for the cases whose question changed |
| Whose mistake it is (SUSPICIOUS or ours) | 5, 6, 7, 9 |
| The reader, the engine or the report | 10 |
| Anything, before a push | 10 |

## 5. How to run

From the `Analyser` folder, with `.venv\Scripts\python.exe` in front:

| # | Command | Time on this laptop |
|---|---|---|
| 1, 2 | `tools/try_selffix.py --plan` (see the top of that file) | Minutes per case |
| 3 | `out/selffix/replay_all.py 4` | About 2.5 min |
| 5 | `out/selffix/blame.py 500 4 85 any-new-word` | About 1.5 min |
| 6 | `out/selffix/own_numbers.py 0 1` | A few min |
| 7 | `out/selffix/edited.py 4` | About 2.5 min |
| 9 | `-m pytest -q tests/test_selffix.py` | About 45 sec |
| 10 | `-m pytest -q` | 6 to 12 min |

- The scripts in `out/` use real statements, so they are **only on this laptop, not in git**.
- Tests 5 to 7 use real statements in which only a copy in memory is changed.
- "Right" means every date, amount and balance is the same as in our own correct reading.
