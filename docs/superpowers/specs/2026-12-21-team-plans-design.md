# Team plans: one plan, many people

Date: 2026-12-21. Status: waiting for the owner's approval.

## Why

A plan belongs to one Telegram account today. A small finance office has several loan officers, each on their
own phone with their own Telegram account. Asking them to buy one plan each puts them off. What a customer
pays for is the report allowance, so the number of people should not cost more.

## What the customer sees

- The person who buys the plan (the **buyer**) sends `/team` (or taps a "👥 Team" button on `/plan`).
  The bot replies with an invite link, `https://t.me/<bot>?start=join_<code>`, a list of members
  (name, reports this period), a **Remove** button per member and a **New link** button.
- The buyer forwards the link on WhatsApp. A staff member taps it, Telegram opens the bot, and they are on
  the team: "You're in a team now (<buyer's name>). Essential plan: 41 of 60 reports left, ends 20 Jan 2027."
- The buyer gets a message each time someone joins: "<name> joined your team." with a **Remove** button.
- Every report by anyone on the team comes out of the buyer's plan allowance (20 / 60 / 120).
- `/plan` for a member: "You're in a team (<buyer's name>)", the plan, reports left and the end date.
  While the plan runs there are no Pay buttons. A member can send `/leave`.
- The buyer keeps every plan button they have today: **Upgrade** at any time (it starts now, unused reports
  carry over), renew in the last 3 days, and buy again once the reports are used up. An upgrade applies to
  the whole team at once.
- When the plan ends, or its reports are used up, everyone on the team sees the plan buttons, members too. Whoever pays renews the
  team's plan (the same as the buyer renewing): the team stays together and the payer is told
  "Paid: your team's plan runs until <date>." Renewal reminders before the end go to the buyer only.

## Rules

- No member limit and no extra charge. The shared allowance is the only limit.
- Claude readings: no daily limit a customer would notice. The 5-a-day limit per customer goes, for everyone
  (teams and single buyers): when Claude cannot help, the PDF reaches the developer anyway, so a limit only
  blocks customers. A hidden safety ceiling of 30 a day per team (or single buyer) stays, against runaway
  cost; past it a file is treated as unreadable and forwarded to the developer, as today.
- One team at a time. Someone with their own running plan cannot join a team: "You have your own plan
  until <date>. Join when it ends, or keep using yours." Someone already on a team is told to `/leave` first.
- The buyer cannot join their own team. Owners (`ALLOWED_USERS`) never need a team: a join link does
  nothing for them except say so.
- A join link works while the buyer has a plan record (running or ended). Joining an ended team is
  allowed; using it waits for renewal.
- **New link** replaces the code: the old link stops working at once. Members already in stay.
- Removing a member: they are told "You were removed from <buyer's name>'s team." and see the paywall
  from then on. Their statements in progress are dropped as with Start over.
- Privacy between members: each person's statements and reports stay in their own chat. The buyer sees
  only members' names and report counts, never their statements or reports.
- `/grant ID ...` and `/revoke ID` act on the buyer (given a member's id, on their team's buyer);
  members follow the buyer's plan.
- Refunds: "made no more than 1 report on that plan" counts the whole team's reports.
- `/stats` counts reports per person as today, plus the number of teams and members.

## Approaches considered

1. **Invite link** (chosen by the owner): the buyer shares a link, staff tap it. Easy for customers who
   share everything on WhatsApp; misuse limited by join notices, Remove and New link.
2. Add by id: each member sends `/myid`, the buyer types `/team add ID`. Simpler, but clumsy for customers.
3. Owner adds teams by hand with owner commands. No customer feature, but every change goes through the owner.

## Constraints

- Telegram deep-link start parameters: up to 64 characters of `A-Z a-z 0-9 _ -`. The code is random
  (`secrets.token_urlsafe`, about 10 characters), never derived from an id.
- A database from before teams must keep working (the existing `alter table` pattern in `Accounts`).
- Payments, reminders and the paywall keep working unchanged for people with no team.
- The log keeps ids only, never names (names come from Telegram and stay in the database for `/team`).

## Public text to update

- Terms: a plan may be shared with a team through an invite link; the buyer is responsible for who they
  invite, and all reports count against the one plan.
- Privacy policy: the buyer sees members' Telegram first names and report counts.
- Refund policy: the "1 report" rule counts the whole team.
- Welcome/help text: one line on `/team`.

## Not doing

- Per-member pricing or member limits.
- The buyer seeing members' statements or reports.
- Several admins per team, or handing the team to another buyer.
- Teams for owners.

## Left to the builder

- How reports and Claude readings are counted per team in SQLite (e.g. a `team_members` table and counting
  reports by the buyer's id plus who made them), and where the invite code is stored.
- Exact wording of messages, in the bot's existing plain style.
