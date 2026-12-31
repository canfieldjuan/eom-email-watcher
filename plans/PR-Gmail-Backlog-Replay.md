# Gmail backlog: each check must stay within its batch

Status: **PROPOSED CONTRACT. Not accepted. No code has been written.**
Implementation starts in a separate PR only after the operator accepts this.

Complements [#145](PR-Poll-Backlog-145.md), whose accepted text says to
reproduce and amend if provider throttling blocks progress. Its cadence, status
and error clauses (C1–C5) stay in force. Clauses here are numbered B1–B4.

## Problem

After the operator deleted a large number of emails, the installed watcher
stopped working on 2026-12-28 at about 22:50 CST. Nearly every check since has
failed with Gmail HTTP 403 `rateLimitExceeded`, so alerts are not delivered.

## Root cause

Source: `cad789c`. Two defects.

**1. The 200-email limit is not applied to replayed emails.**

- `_history_changes` (`gmail.py`) returns at most 200 new IDs. To resume, it
  replays the history from the original start and also returns a folder
  observation for every ID it has already handed out.
- `_capture_ids` (`service.py:2631`) appends all of those observed IDs to the
  batch. Any that are not stored are fetched again. That includes every deleted
  email and every email from an unwatched sender, because neither is stored.
- Check N therefore fetches up to 200 × N emails.
- Introduced by `4d3e44c` (2026-10-07, #212), so that a later folder change on an
  already-returned email is not lost. That need is real and B2 keeps it.

**2. A partial check moves the recovery start forward.**

- After every successful batch, `set_state` stamps `last_success_at` with the
  current time, even when more changes remain unread.
- If Gmail later expires the saved position, recovery searches only from
  `last_success_at` minus five minutes. Unread backlog older than that is
  skipped with no error.
- `_poll_sent_folder` stamps its own folder state the same way.

## Evidence

| Observation | Source |
|---|---|
| Deleted emails rechecked per successful check: 399, 599, 799 … 1,999, 2,199 | service journal, Dec 28–30 |
| Saved position: 2,200 IDs returned | `mailbox_state`, read-only |
| Same append and the same limit of 200 are in the installed program | bytecode of `/usr/bin/eom-mail-engine` |
| Recent failed checks stop after 297–301 rechecks, in about 60 seconds | service journal, Dec 31 |
| Gmail allows 6,000 units per user per minute; a metadata read costs 20, so about 300 reads | [Gmail quota page](https://developers.google.com/workspace/gmail/api/reference/quota) |
| A saved position is "typically valid for at least a week", sometimes only hours | [Gmail sync guide](https://developers.google.com/workspace/gmail/api/guides/sync) |

Defect 2 is established by reading the code. It has not been observed happening.
The remaining size of the live backlog is unknown.

Existing tests missed defect 1 because `test_mailbox_poll_state_real_gmail_bounded_batches`
uses history records with no folder labels, so no observations are replayed, and
it never counts metadata reads.

## Required behavior

**B1 — A check never exceeds its limit.** One Gmail incremental check makes at
most 200 metadata reads in total, counting new IDs and re-reads together. The
number does not depend on how much backlog has already been processed.

**B2 — Later changes to earlier emails are still seen.**

- An already-returned ID is re-read only if a history event *after* the point
  where the returned prefix completes could admit it. An event that adds only
  `TRASH` or `SPAM` cannot. Moving to `INBOX`, gaining `SENT`, or gaining a user
  label can.
- The Gmail adapter decides this, because only it sees event order. It names
  these IDs explicitly in `MailboxChanges`. The service fetches the batch and the
  named IDs, and nothing else.
- Every folder observation is still applied to emails already stored. That is
  local work and costs no Gmail request.
- If new IDs and re-reads would pass 200, the batch ends at an earlier new ID and
  the check reports `pending`. The next check sees the remaining events again.
- If more than 200 re-reads come before even one new ID can be returned, the
  saved position cannot express progress. The adapter raises `StaleHistoryCursor`
  and the existing bounded recovery takes over. It must not loop.

**B3 — Recovery starts from the last complete check.** `last_success_at` moves
forward only when a check drains its folder. A pending batch saves its new
position and leaves the time unchanged. This applies to the Inbox and Sent
positions of every provider that batches. Recovery may then see an email twice;
the existing duplicate check already handles that. A drained check behaves as now.

**B4 — A stuck installation recovers by itself.** The saved-position format does
not change. An existing position, such as the live one at 2,200, continues from
where it is, with no reset, migration or manual edit.

## Failure cases

- **Gmail refuses a request mid-batch:** the check fails, the position is
  unchanged, and the next check retries the same batch of at most 200. (#145 C5.)
- **Email deleted before it is read:** skipped once and not requested again unless
  B2 applies.
- **Position expired:** existing recovery, now starting from the B3 time.
- **Already past harm:** B3 cannot restore a time that an older version already
  moved forward. For the live installation, unread mail from before 2026-12-31
  01:51 UTC would be skipped if its position expires before the backlog drains.

## Concurrency

No change. The existing mailbox-operation exclusion still allows one check at a
time, and the position and its time are still written in one transaction. Other
programs using the same Gmail account share its quota, so B1 greatly reduces
throttling but cannot rule it out.

## Not changing

- The limit of 200, the check schedule, the history query and the position format.
- Database schema, settings, the AI model, notifications, and the desktop screens.
- No retry or waiting inside a check. A full batch is about 4,000 of the 6,000
  units, and a failed batch no longer grows, so the next scheduled check is enough.
- No saving of a half-finished batch. #145 C5 forbids it, and B1 removes the need.

## Expected change surface

- `gmail.py`: `_history_changes`, `changes_since`.
- `mailbox.py`: one field on `MailboxChanges` for the IDs to re-read, empty by default.
- `service.py`: `_capture_ids`, and the two places that save a position.
- `db.py`: `set_state` and `set_folder_state`, to save a position without moving the time.
- Tests. Anything else requires amending this contract first.

## Settling tests

Each must fail on current code or be a control that passes on both.

1. **B1, main regression.** 1,000 labelled changes, all deleted, through the real
   Gmail adapter, service and SQLite: five checks, each with at most 200 metadata
   reads and 1,000 in total. Current code grows by 200 per check.
2. **B1, unwatched senders.** The same, with readable emails from unwatched senders.
3. **B1 boundaries.** 0, 1, 199, 200, 201 and 401 changes.
4. **B2, must re-read.** An earlier unstored email later gains `INBOX`, `SENT` or a
   selected user label: it is re-read and admitted.
5. **B2, must not re-read.** An earlier email later gains only `TRASH` or `SPAM`, or
   has no later event.
6. **B2, mixed.** One event adding both `TRASH` and a user label is re-read.
7. **B2, stored email.** A later folder change is recorded with no metadata read.
   Existing tests for this stay unweakened.
8. **B2 limits.** New IDs plus re-reads at 199, 200 and 201; and more than 200
   re-reads before any new ID enters recovery and finishes.
9. **B3.** Two pending batches, then an expired position: recovery finds a watched
   email older than both batches. Controls: a drained check moves the time; Sent
   follows the same rule.
10. **B4.** A position saved by the current version at 2,200 resumes at ID 2,201.
11. **Throttling.** A 403 partway through leaves the position unchanged; the next
    check requests the same batch and no more.

Remove each new condition in turn and confirm a test fails. Then run the full
Python suite.

## Done means

Merged code is not a working watcher. This is finished when the installed program
includes the fix and the live watcher reports `drained`. Installing it needs the
operator's separate approval.
