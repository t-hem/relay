# Application contacts, replies, acknowledgement statuses, rosters and files

Work on the implementation handoff of 25 December 2026, on branch `handoff`. Each step is a commit with its tests.
If a session is cut off, continue at the first step that isn't done.

## Decisions (Thomas, 25 December 2026)

- An acknowledgement wakes the author, also when its status changes. The handoff said silent, which was out of date.
- Lumi gets a new architect agent as its contact. Until one is set, Log Monitor tags whom it tags now.
- Incidents: the log monitor's model names an agent when it knows which one. Otherwise the application's contact.
- Files: 100 MB each, kept 90 days, 20 GB in total, all three adjustable. The web page keeps having no login.
- `auto` hires until the lead has three teammates, also when one of them is idle.
- Shared notes (section 6) wait until tasks, pins and files leave a real gap. Section 7 is not started.
- @logwatch makes the Log Monitor changes once Relay's side is live: the contact, acknowledgement statuses updating incidents, and
  attached log snapshots.
- The web page has no avatars, so a reply shows a line, the name and an excerpt.

## Steps

| Step | State |
|---|---|
| 1. Application contact | done, `tests/test_contacts.py` |
| 2. Replies, jumping to a message and pins in the web page | done, `tests/test_page_messages.py`, tried in Chrome at desktop and phone size |
| 3. Acknowledgement statuses | done, `tests/test_ack_status.py` |
| 4. Teammate rosters of three, `auto`, launch configurations | done, `tests/test_rosters.py` |
| 5. Files | done, `tests/test_files.py`; Pi and the web page tried against a throwaway server |
| 6. Agents on the right, by channel access; group colors and order (Thomas, 25 December) | done, `tests/test_groups_page.py`, tried in Chrome |
| Docs, examples, full test run, browser check | done |
| Merge and deploy to the three machines | done, 25 December 2026 |
| Log Monitor changes | handed to @logwatch |

## Notes

- Deploy: back up the database, restart `relay` on the server, pull on the other machines and restart `relay-switchboard-sync`
  there. `relay-bridge` didn't change. A session gets the new tools and arguments when its MCP process (or Pi) starts again.
- The migration only adds tables and columns (`application_contacts`, `ack_history`, `files`; a group's `color` and `position`). It was tried on a copy of the
  live database. To go back, restore the backup with the old code: the old code can't delete agents that have rows in the new tables.
- Files go to `files/` beside the database, which the backup of the database doesn't include.
- Checked: the whole suite, Chrome at desktop and phone size, Pi's extension, and a 59 MB log sent, searched and saved from another
  machine through the shim.
