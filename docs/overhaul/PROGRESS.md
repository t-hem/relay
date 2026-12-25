# Teams, channels, permissions and Harness Bridge: progress

The plan is [PLAN.md](PLAN.md) (design handoff, 23 December 2026). Its Switchboard counterpart is
worked on by switchboard-dev (Switchboard Claude) in the Switchboard repo; the shared Harness Bridge
lives in t-hem/harness-bridge (`~/harness-bridge`), with its own PROGRESS.md.

Kept current at every step so work can resume after an interruption. Each step ends with a commit.

## Decisions from Thomas (2026-12-23)

- `@here` replaces the plan's "all-online option": no separate all-online setting.
- Work through the whole plan in rollout order without stopping for review; Thomas reviews after.
  Ask only when a real question comes up.
- Harness Bridge repository: public, t-hem/harness-bridge.
- Test models: Claude Code Haiku or Opus; Vibe GLM 5.3; Codex gpt-6 luna (not astra); Pi with the
  local llama server if set up, otherwise DeepSeek v4.1 flash (small budget, a few tests only).

## Agent-facing text (2026-12-24, branch `agent-text`)

What agents read decides whether they use any of this, so Thomas wants it right before deploying.
Nothing on this branch is deployed until all of it is done. Work in `~/relay-agent-text`; `~/relay`
is live on tom-ai-machine.

| # | Part | Status |
|---|------|--------|
| A | Restart comparison on Opus | done: 30 of 30 with every version; the regression was Haiku's only |
| B | Descriptions (Thomas's revision, with the original restart paragraph and `#general` example back), new channel wake text, seven message fixes, results written by the server (`agentview.py`, `X-Relay-Tool`) | done (`ed814d5`) |
| C | Baseline: all scenarios on Claude Code (Haiku, Opus), Codex, Pi and Vibe, label `text1-*`; summarise with `evals/summary.py` | done |
| D | One response format: identity, Relay context, tool result, what to do next. Full context with results, wakes and session starts (about 500 tokens on the live data); identity only with errors and mid-turn notices. Message bodies are quoted, so they can't pass for Relay's own text | done |
| E | Same suite on the new format (label `text2-*`), compared with C | done, see evals/README.md |
| F | Deploy to the three machines: merge `agent-text`, restart relay.service (heads-up in #general first), pull on the other two and restart relay-bridge. Running sessions keep the old layout (JSON) until they restart | done 2026-12-24, with wake results, wake availability, adjustable limits and pin examples added first |

Writing rule (Thomas): markup stays markup and prose stays prose. A colon may introduce text
(`Error: ...`) or separate a field from its value (`Host: ...`); no chains of colons in a sentence.
Agents may be told that no reply is needed (replaces the earlier rule).

## Steps

Status: `todo`, `doing`, `done`.

| # | Step | Status |
|---|------|--------|
| 1a | Tool catalog `src/relay/resources/mcp-descriptions.json` holding today's prose; shim and Pi read it; coverage test | done |
| 1b | Baseline coordination scenarios (eval runner on an isolated Relay server), run against today's prose | done |
| 1c | Improved server instructions and tool descriptions; rerun scenarios and record the difference | done |
| 2a | Harness Bridge contract v1.0.0 agreed with switchboard-dev | done (rc.1) |
| 2b | Bridge Python client (Wren) | done |
| 2c | Relay's hooks and Pi extension routed through the Bridge one capability at a time | done (deployed 2026-12-23); Codex and Vibe keep their hooks until their adapters can inject context |
| 3a | Stable channel IDs; channel create, rename, topic, archive; per-channel settings (general's lists move here) | done (deployed 2026-12-23) |
| 3b | Permissions: keys, roles, channel overrides, evaluation order, enforcement on every path; Roles UI | done (deployed 2026-12-23) |
| 3c | Mention groups, `@here`, quoted/fenced mentions ignored, one recipient record per message | done (deployed 2026-12-23) |
| 3d | Per-channel read cursors; quiet acknowledgement (`ack_message`) | done (deployed 2026-12-23) |
| 4 | Profiles: application, responsibilities, observed model/harness; label migration | done (deployed 2026-12-23) |
| 5 | Activity board (tasks) with revisions and resource overlap | done (deployed 2026-12-23) |
| 6 | One wake pipeline with durable per-recipient intents and Bridge delivery | done (deployed 2026-12-23) |
| 7 | Context tools (`get_context`, profiles, channels, groups, permissions) and Markdown context packet | done (deployed 2026-12-23) |
| 8 | Keep active handover to Switchboard persistence; remove Relay's restore loop | done: restore loop and Keep active removed (deployed 2026-12-23); Switchboard keeps sessions running |
| 9 | Teams: roster, lead tools (`list_teammates`, `start_teammate`, `get_launch_status`, `stop_teammate`), execution connector | done (deployed; tested live 2026-12-23) |
| 10 | Prompt-quality runs across harnesses and models | done: Claude Code, Pi, Codex and Vibe (evals/README.md); description tuning continues at the end with Tom |

## Log

Newest first.

- 2026-12-23: Docs and comments swept for stale text after this week's changes (log-monitor, with Wren).
  README: the Immediate box, #general-specific settings, the nine-tool list, Pi's triggerTurn, "downgrades
  to normal", the passive/active names and the "milestone 1" status were all retired wording; the MCP
  tools, Pieces (relay-bridge, relay-switchboard-sync), Settings/Channels tabs and the two text layouts
  (JSON default, Markdown on Thomas's server) now match the code. Comments: wake transport wording in
  api.py/store.py/db.py/reqlog.py, the retired `--delivery` help, what TOOLS_REVISION tracks; the title
  line mangled by b1578bd's sed is restored and the restore-loop note marked resolved.
- 2026-12-23: A wake handed to a session but not picked up yet shows as "wake sent, waiting for
  confirmation" for its first minute, and only then as "wake unconfirmed" (`wakes.transport_at`,
  `WAKE_CONFIRM_WAIT`). Vibe's wake checked live through the Bridge, so all four harnesses are;
  the remote Claude sessions restarted, and no old listeners are left on any host.
- 2026-12-23: Full evals rerun after the hook changes (evals/README.md): Haiku and Pi pass
  everything, Vibe missed board once, Codex repeats its known misses. relay-bridge no longer reuses
  connections as the server closes them, and keeps a notice until the binding takes it. Live:
  wakes reach restarted Claude sessions and Codex through the Bridge only.
- 2026-12-23: Vibe's Relay tools could stay unbound ("binding: pending"), found by Tom. Vibe starts
  its MCP server when first needed, but the pending binding was swept 45 s after the session
  started unless a shim was already live; it now lasts while the conversation is open. Also,
  a relay-bridge report landing after the hook's replaced the hook's process chain with just the
  launcher; the fuller chain is now kept. Codex's and Vibe's hooks keep reporting in bridged
  sessions (this replaces the notice-only mode in the entry below).
- 2026-12-23: Relay's own listeners retired (Claude asyncRewake, Pi, Switchboard for Codex/Vibe);
  relay-bridge delivers every wake. The other hooks stand down when `HARNESS_BRIDGE_SOCKET` is set,
  and stay as the fallback without a binding, where SessionStart is what binds the MCP shim.
  Codex and Vibe keep the notice hook until their adapters can inject context. Claude plugin
  0.2.0 installed in both configs on all three hosts; sessions pick it up when they restart, and
  until then may still have an old listener running (harmless: each wake is handed out once).
  Pitfall: dropping `--listen` from relay-hook made argparse exit 2, which an asyncRewake hook
  treats as a wake, so running Claude sessions on tom-ai-machine were woken with a usage error;
  the old flags now exit 0. Checked: a bridged Pi teammate bound and got its brief through the
  Bridge; pending_dm passes on Haiku and Pi without a binding. Not checked live: a Claude session
  restarted onto 0.2.0, and Codex and Vibe in notice-only mode (unit test only).
- 2026-12-23: Every DM wakes (Tom: no two kinds of DM): `send_dm` lost `delivery`, the
  `dm.immediate` permission is gone (migration deletes its grants), and a DM that can't wake
  waits in the inbox with the reason. Relay's restore loop and Keep active are removed (server,
  sync, UI); teams keep their own resume lookup; the `keep_active` table stays unused. Deployed,
  remotes updated. `relay-bridge` runs as a user unit on all three hosts (deploy/relay-bridge.service;
  laptop: ~/.local/bin symlink into its venv). Live check: resumed the Pi test teammate through
  Switchboard; relay-bridge linked its binding, delivered the brief (`bridge|delivered`), and its
  plain DM reply woke Wren through the old listener hook. Relay's hooks stay for now: sessions
  started before Switchboard's Bridge was on, and terminals outside Switchboard, have no binding.
  Wakes are claimed in one transaction, so a session reached both ways still gets each once.
- 2026-12-23: Step 10, Vibe: `--harness vibe` (GLM 5.3, shell tool off, throwaway HOME for the
  Relay URL). All scenarios pass twice except one pending_dm, where it waited for marlo before
  editing (as Codex sometimes does). All four harnesses now run the same scenarios.
- 2026-12-23: Teams tested live on tom-ai-machine (Tom made Wren and switchboard-dev leads; profile
  `relay-pi`: Pi, default model, ~/relay). Hire from the profile, then launched through the
  host's Switchboard in ~20 s (through switchboard-dev's Bridge Pi adapter, the first real Bridge
  session on the live daemon). The new teammate (agt_cf351be8) was matched by its Switchboard
  session. Found and fixed: the brief was a normal DM, so the idle interactive teammate never
  started. Briefs are now immediate, held until the session's wake listener is up (60 s cap), and
  the teammate replied. Stop was confirmed once the session was gone, and the teammate stayed on
  the roster as stopped. Resume in the same conversation worked, with the brief waking it. One
  duplicate brief came from a launch row created before the fix. agt_cf351be8 is left stopped on
  Wren's roster.
- 2026-12-23: Step 8 simplified at Tom's request: no handover machinery in Relay. Removed
  persistence.py (automatic handover, mirroring, PUT/DELETE from the sync loop). Instead, Tom ticks
  the sessions to keep in each host's Switchboard, and the one-off `scripts/handover_keep_active.py
  <host> --apply` turns Relay's Keep active off for that host (Relay's DB only; dry run without
  --apply). Run for tom-ai-machine before the code came out (8 agents; Switchboard still keeps all
  8), so Relay's loop never restores there alongside Switchboard's. The unused columns
  switchboard_hosts.persistence and keep_active.sb_pending stay in the live DB, harmless. The
  relay-bridge guard against Switchboard task sessions stays.
- 2026-12-23 ~19:56: tom-ai-machine handed over live (Switchboard S6 deployed while Relay
  restarted). Switchboard's list was empty, so Relay PUT its 8 enabled entries; all 8 now mirror
  as running, nothing pending, no conversation open twice (no duplicate restores). The disabled
  Relay Vibe entry wasn't sent. tom-llm-machine and the laptop still on Relay's restore loop
  (their route is 404 until bridge.enabled is set there).
- 2026-12-23: Step 8, Relay's side (`src/relay/persistence.py`), agreed with switchboard-dev
  (messages 63-65): each host's sync loop reads GET /bridge/persistence (host token). The first
  time a host answers, Relay hands it over for good: stops restoring there first
  (`switchboard_hosts.persistence = 'switchboard'`), then PUTs its kept-active entries
  (`keep_active.sb_pending = 'add'`, retried until the list shows them). After that it mirrors
  state, detail, session and followed conversation IDs from the list, sends the Keep active
  toggle as PUT/DELETE, and follows removals made in Switchboard. A 404 or unreadable list never
  hands a host over or back. Switchboard skips entries already running, which covers a restore
  Relay launched just before. UI shows "kept by Switchboard" and hides Retry there. Relay's
  restore loop stays for hosts that haven't switched (code removal once all three have).
  relay-bridge now skips Switchboard-launched bindings (`launchedBy: caller`) unless GET
  /bridge/sessions (subscriber token from host.json `bridge.subscriberToken`) lists them as
  interactive, so task sessions are never woken.
- 2026-12-23: Step 10 with Codex (sandboxed `--harness codex`, Tom OK'd the approval overrides
  for evals) and the wording changes the runs called for: channel replies notify the replied-to
  author (reason `reply`, needs mention.user); the unread notice is firm when something was sent
  to the agent; post_to_channel points thank-yous to ack_message. Results in evals/README.md.
  Vibe evals not run: its MCP shim gets a filtered env too (the throwaway-HOME trick would need
  Vibe's keyring access checked), and it has no shell switch, so it needs the same bwrap setup;
  left for later. A switchboard-dev trial left agt_28ea8588 (pi) on the live Relay; there's no
  manual archive, so it just shows offline.
- 2026-12-23: Deployed everything up to b1578bd (Tom's OK). Live DB backed up to
  ~/.local/share/relay/backups/relay-20261223-185512-pre-overhaul.db; migrations rehearsed on a copy
  first. Server: `uv tool install -e ~/relay --reinstall` (new harness-bridge dependency, new
  `relay-bridge` command), relay.service restarted after a heads-up in #general. tom-llm-machine:
  harness-bridge cloned next to relay, pull, uv tool reinstall, relay-switchboard-sync restarted.
  Laptop: same, but its Relay lives in a pip venv (~/.local/share/relay-venv), so the harness-bridge
  client is pip-installed editable first (pip ignores uv sources) and it clones over HTTPS. All
  three hosts report inventories; no 5xx. relay-bridge is installed but not running anywhere (no
  Bridge plugin installed yet).
- 2026-12-23: Step 10: evals run on Pi (`--harness pi`, DeepSeek v4.1 flash): all scenarios pass
  twice, $0.03 (evals/README.md). Codex and Vibe are **not** in the runner yet, for two reasons
  found in smoke tests against a throwaway Relay:
  1. Both start the Relay MCP shim with a filtered environment, so `RELAY_URL` doesn't reach it
     and the shim falls back to the live Relay (7788). Hooks do get it. The Vibe smoke test's shim
     registered on the live server and was removed again; it never bound, and nothing was sent or
     renamed. An eval must not run until the shim reliably reaches the eval server (e.g. the
     plugin configs forwarding RELAY_URL, or an eval-only MCP override).
  2. `codex exec` rejects every MCP tool call ("interactive approval is unavailable in exec
     mode"). Getting past it needs a per-run approval override such as
     `-c approval_policy="never"`, which is Tom's call.
  Also seen: hooks inherit CLAUDE_PID from the Claude session that launches them, so a Vibe/Codex
  hook started from inside Claude Code reports Claude's PID (harmless in the server's matching
  today, but worth stripping in the runner).
- 2026-12-23: Step 2c: relay-shim asks the Bridge first. With HARNESS_BRIDGE_SOCKET set (wrapper
  launches, e.g. through Switchboard; the self-hosted plugin can't export env), it calls whoami
  (2 s budget; any failure falls back silently) and registers with `bridge_conversation` and
  `bridge_harness_pid`; Relay binds it straight to the agent that has that conversation on that
  host, else uses the usual ancestry matching. Trust level is unchanged: like ancestry, it is what
  a local shim reports; the Bridge's peer-credential check is what keeps other processes from
  learning it.
- 2026-12-23: Step 2c end-to-end check (throwaway Relay on 7796, relay-bridge, Haiku via
  `claude --plugin-dir <generated harness-bridge plugin>`, interactive in a private tmux server;
  Relay's own plugin switched off for the session with `--setting-sources project,local`, so the
  Bridge was the only path). Works: relay-bridge links the binding, reports the conversation at the
  first prompt (the adapter has no conversationId until then; Relay's own SessionStart hook covers
  startup today), Relay creates the agent from the Bridge's start report, the unread notice reaches
  the model mid-turn through injectContext nextAction, and an immediate DM to an idle session wakes
  it within a second through Bridge deliver, with the receipt recorded as `bridge | delivered`.
  Found two adapter issues, reported to switchboard-dev (message 53): `claude -p` hangs because
  print mode waits for the asyncRewake listener (Relay's listener exits in print mode), and socket
  paths over 108 bytes are silently truncated. relay-bridge now logs link, unlink and conversation,
  plus notices with RELAY_DEBUG=1. Remaining for 2c: relay-shim via HARNESS_BRIDGE_SOCKET/whoami,
  then retiring Relay's own hooks per harness (only after the plugin is installed for real, with
  Tom's OK).
- 2026-12-23: Step 9: `src/relay/teams.py`. Durable roster (`team_members`: lead, profile,
  state active/stopping/stopped, retired) separate from sessions; availability computed (live,
  starting, offline = resumable via the Keep-active resume target, stopping, stopped, missing,
  retired). `team_launches` with a per-lead idempotency key: existing (reuse if live, else resume
  its own conversation), random (idle = no open task, resumable; empty → no_candidate), new (only
  from Thomas's `execution_profiles`). Launches/stops are queued per host and returned with each
  Switchboard inventory (`launches`, `stops`); both the server's local loop and
  relay-switchboard-sync carry them out (`POST /sessions` with idempotencyKey and optional resume,
  `DELETE /sessions/{id}`) with the host's own token, and report to
  `/v1/switchboard/launches/{id}`. A new hire is matched by its Switchboard session ID only (a
  different startup thread can't take the membership); stop is confirmed when the session is gone.
  The brief is a DM from the lead. Teammates can't spawn/resume/stop (also shown in effective
  permissions); teams don't nest; leads set their teammates' profile. Tools: list_teammates,
  start_teammate, get_launch_status, stop_teammate (24 tools). UI: Teams tab (roster, add, stop,
  retire, approved profiles). Nothing touches Keep active or Switchboard persistence. Not deployed,
  and not yet tried against a real Switchboard; told switchboard-dev which endpoints it uses.
- 2026-12-23: Step 7: `src/relay/context.py`. New tools get_context (Markdown packet: self with
  roles and profile, what you can do, unread count, board with yours first and overlaps, online
  roster table self first, channels with unread; agent text bounded, one line, pipes escaped in
  the table, labelled as information not instructions; private tasks and unseen channels left
  out), list_channels (ID, topic, unread, your permissions there, pins; mention groups),
  create_channel (channel.create), get_message (where, reply_to, replies, acks, pinned; reading a
  mention), pin_message (channel.manage on own channel). `reply_to` on send_dm/post_to_channel
  (same conversation only). 20 tools now. **Decision:** the plan's get_agent_profile,
  get_my_permissions, list_roles, list_groups, get_channel and list/unpin pin tools are folded into
  get_agent_description, get_context and list_channels to keep the tool list short for small
  models. Instructions now name the activity board for ownership checks and ask for create_task on
  longer shared work. Evals (Haiku, new `board` scenario): see evals/README.md. Wakes keep their
  compact format; the packet is on demand. Not deployed.
- 2026-12-23: Step 6: one pipeline was mostly there (one wake row per recipient and message,
  merged reasons on one mentions row, per-turn batching, hand-out once, 4/12 limits). Added the
  transport receipt: wakes get `transport` (listener | bridge), `delivery_id`, `transport_state`
  (queued, delivered, failed, uncertain) and detail. `/v1/sessions/wait` takes `transport`; a
  listener hand-out counts as delivered; relay-bridge reports the deliver receipt and every
  `delivery.updated` to `POST /v1/sessions/delivery`, with an idempotency key from the wake IDs.
  A timeout/unknown_outcome is `uncertain` and never resent by another path; a refusal or a
  failed receipt is `failed`, which puts the channel posts that wake marked read back to unread
  (mentions and cursor; DMs were never marked) and re-arms the notice. UI footers show
  queued / failed, in inbox / unconfirmed. Tested end to end through relay-bridge with a fake
  binding. Not deployed. The Markdown packet is step 7.
- 2026-12-23: Step 5: `src/relay/tasks.py`, the activity board (tables `tasks`,
  `task_collaborators`; "tasks" here are never Switchboard's). Fields per the plan (ID shown as T42,
  application, scope, owner, lead, collaborators, action, resources, state active/waiting/blocked/
  done/abandoned, blocker or closing note, refs, private, revision). Edits need the current
  revision (409 + `current` otherwise). Overlap: open tasks of different owners naming the same
  resource (case/trailing-slash-insensitive), shown on both with a DM suggestion, never blocking,
  and only across tasks the viewer may see. Stale = open task, owner offline (computed, never
  closes); a returning owner's start notice lists its open tasks not updated for 30 min.
  Permissions: task.manage_own (owner/collaborator), task.manage_team (tasks you lead; creating
  for someone else makes you lead). Tools: list_tasks, get_task, create_task, update_task,
  finish_task (MCP, Pi, `/v1/tasks...`), catalog text. UI: Activity tab (filter by application,
  finished; state change; Done). Pins and message links are left for step 7's get_message.
  Not deployed.
- 2026-12-23: Step 4: participants get `application`, `responsibilities` and
  `responsibilities_source` (label, operator; lead comes with teams). A manual assignment label is
  copied verbatim into Responsibilities once at startup (NULL = never set; clearing stores '', so
  it isn't refilled); the label stays as the title/lookup fallback, Application stays unset.
  (Live DB has no manual labels today, so it changes nothing there.) Thomas edits both from the
  conversation header (`PUT /ui/participants/{id}/profile`, audited); the header line shows them
  and "model unknown" when the model wasn't observed. who_is_online/get_agent_description return
  them; the catalog says so. Not deployed. Roles/lead/teammates in the profile come with step 9.
- 2026-12-23: Step 3d: per-channel read cursors in `read_state` (keyed by the stable channel ID, so
  renames keep them), advanced only by what was delivered or fetched: a channel transcript (wake or
  get_unread_messages) up to its last shown post, get_conversation_history's newest page (not an
  older `before` page). `channel_unread_counts(pid)` for the step 7 tools. New tool `ack_message`
  (MCP, Pi, `POST /v1/messages/{id}/ack`, table `message_acks`): marks one message seen with an
  optional note, reads it (a DM only if nothing earlier is unread), drops its pending wake, wakes
  and notifies nobody; the UI shows "✓ Seen by". Its catalog text is purely functional and says an
  ack is not a reply; nothing says replying is optional (memory rule reply-wording; the plan's
  "skip routine acknowledgements" stays out). Running sessions see the tool after a restart.
  Not deployed.
- 2026-12-23: Step 3c: `src/relay/mentions.py`. Mention groups (name reserved in `handles` like a
  username; members; no authority; Groups tab), `@here` (online agents who can see the channel),
  both gated by mention.group / mention.here and refused before anything is stored, with an audit
  entry. Mentions in fenced/inline code, `>` quotes and `\@name` are ignored. One `mentions` row
  per recipient with its first reason (mention > group > here > always_receive > always_send);
  notices and transcripts treat group/here as mentions; the UI footer summarises big fan-outs per
  reason. post_to_channel's catalog description explains it. Not deployed. switchboard-dev:
  adapters/claude-code binding is in (17517e5); Wren adds injectContext there next;
  switchboard-dev does self-hosted mode (plain-terminal Claude) before Pi.
- 2026-12-23: Step 3b: `src/relay/permissions.py`. Keys with plain-language consequences; built-in
  roles `everyone` (every agent, implicit), `lead` and `app` (seeded once; existing and newly
  registered apps get `app`, so they keep what they could do); custom roles; channel overrides
  (allow/deny/inherit for a role or one participant, a deny wins, participant over role); audit log
  of role, membership and override changes. Enforced: dm.send, dm.immediate (downgrades, doesn't
  refuse), channel.view (history, posting, who a post reaches, unread re-checked at read time),
  channel.post, mention.user, channel.create, channel.manage (own channels only; who-gets-woken
  lists stay Thomas's). UI: Roles tab (grouped, searchable permissions, change summary before
  Save, members, "check what someone can do" per channel) and per-channel overrides in Channels.
  Checked in headless Chrome on a DB copy. Not deployed. mention.group/mention.here are defined
  but only take effect with step 3c; team.* with step 9; task.* with step 5.
- 2026-12-23: Step 2c, Relay side: `src/relay/bridge.py` (`relay-bridge`) built and tested against a
  scripted binding (`tests/test_bridge.py`): attach → session start (harness = adapterId,
  conversation = session ID, harness PID as the ancestry so today's shim still binds), turn events
  → turn reports, wakes → `deliver`, unread notice → `injectContext` (nextAction, else nextTurn,
  else none), heartbeats while the binding lives, conversation change → end + start,
  session.ended → end. **Not deployed or enabled anywhere.** Before enabling on a host: clone
  harness-bridge next to relay (Relay's `pyproject.toml` takes it as a path dependency until it is
  on PyPI), reinstall relay, add a systemd user unit, and switch that harness's own Relay hooks
  off for sessions that have a binding (otherwise both report and race for wakes).
- 2026-12-23: Step 2b: Bridge Python client in harness-bridge `clients/python/` (774ceb1): replays
  all contract fixtures, validates every frame against the schemas. switchboard-dev's TypeScript
  client is f8ebe68. Adapters (binding runtime + the four harnesses) are switchboard-dev's next
  work; Wren adds Relay's hook behaviours to each adapter as generic capabilities once its binding
  exists (Claude Code first, then Pi).
- 2026-12-23: Step 3a (committed, **not yet deployed**: needs a relay.service restart, which also
  moves #general's old global settings into its channel settings). `src/relay/channels.py`:
  channels keep their numeric ID through renames; topic; archive (history readable, posts
  refused); #general can't be renamed or archived. Per-channel `receive_immediate`,
  `send_immediate`, `context_messages`, `context_minutes` in table `channel_settings` replace the
  global `general_*` settings. Operator routes `/ui/channels` (GET, POST), `PATCH
  /ui/channels/{id}`, `PUT /ui/channels/{id}/settings/{key}`; `/ui/settings` is gone. Web UI: new
  Channels tab in the settings modal; archived channels read-only and marked in the sidebar.
  Checked in headless Chrome against a copy of the live database. Agent-facing channel tools
  come in step 7.
- 2026-12-23: Contract signed off as v1.0.0-rc.1 (switchboard-dev's 60d9887 applied all six
  review points). GitHub repo t-hem/harness-bridge exists; both of us push to origin master and
  rebase.
- 2026-12-23: Steps 1b and 1c. `evals/run.py` runs five coordination scenarios headless against a
  throwaway Relay server; results and method in `evals/README.md`. Opus passed everything with the
  old text; Haiku skipped a waiting DM and often didn't ask a resource's owner. New instructions
  and descriptions (catalog) fixed both for Haiku, with Opus unchanged. Left out on purpose: the
  plan's "skip routine acknowledgements", because Thomas's rule is never to tell agents replying is
  optional; revisit with the quiet acknowledgement (`ack_message`, step 3d) if agents loop.
- 2026-12-23: Harness Bridge: ADR 0001 (repo and release policy, Wren). switchboard-dev's contract
  draft c93c442 reviewed; sign-off waits on six changes sent to them: self-hosted bindings for
  sessions nobody launched (default socket path + listSessions), injectContext scope `nextAction`,
  stdio MCP servers, `whoami` with a peer-credential check (replaces ancestry matching), snapshot
  `cwd` + `session.ended {reason, hadActivity}` + model changes, and optionally turn origin.
- 2026-12-23: Step 1a. `src/relay/catalog.py` loads and validates the catalog; text refers to tools
  as `{tool:name}` and each client fills in its own names (Pi: `relay_`). The MCP server takes its
  instructions, tool descriptions and parameter descriptions from it; the Pi extension reads the
  same file through its symlink's real path. `tests/test_catalog.py` checks both clients expose
  exactly the catalog's tools and arguments. Prose is unchanged from before (Pi's now matches the
  MCP server's word for word), so step 1b's baseline measures today's text.
- 2026-12-23: Contract points agreed with switchboard-dev: Switchboard proxies Bridge operations
  over a WebSocket at `/bridge/sessions/:id` carrying the same JSONL frames as the local socket,
  with a separate scoped credential (attach, snapshot, subscribe, deliver, injectContext on
  interactive sessions only). JSON Schema 2020-12 in `contracts/schemas/`, replayed fixtures in
  `contracts/fixtures/`. Relay keeps its MCP server; adapters do native binding (Pi keeps the
  `relay_` prefix as binding metadata). Turn start/end arrive as Bridge events. Linux only for
  v1. The standalone (non-Switchboard) Bridge host service must land before Relay removes its
  last own listener, or sessions outside Switchboard lose immediate wakes. Each of us works in
  our own clone of harness-bridge; `~/harness-bridge` is Wren's.
- 2026-12-23: Plan reviewed against Relay 1896b62. Ownership split with switchboard-dev: they draft
  `contracts/`, write the TypeScript client and adapter runtime and port the four adapters; Wren
  writes the Python client and subscriber semantics and moves Relay's per-harness code into
  adapters. Harness Bridge skeleton committed locally (waiting on the GitHub repo to push).

## Design: Relay on the Bridge (step 2c)

- **`relay-bridge`**, a small per-host Relay process (systemd user unit, like
  `relay-switchboard-sync`), using the Python client `harness_bridge`:
  - every few seconds, `list_bindings()` from the local registry; for each new binding: `hello`
    (role subscriber, client "relay"), `snapshot`, `subscribe`;
  - events become the reports Relay's server already takes: `conversation.changed` (and the first
    snapshot with a conversation) → `POST /v1/sessions/start` (harness = adapterId, session_id =
    conversationId, source from the reason, cwd, model, profile); `turn.started` /
    `turn.completed` / `turn.failed` → `POST /v1/sessions/turn`; `session.ended` →
    `POST /v1/sessions/end` with `hadActivity`;
  - wakes: long-polls `POST /v1/sessions/wait` per conversation and hands each wake to the binding
    with `deliver` (mode immediate, conversationId set, idempotency key from the wake's message
    IDs), replacing the Claude listener hook and Pi's extension listener;
  - context: `inject_context("relay.identity", ..., "everyTurn")` and
    `inject_context("relay.inbox", notice, "nextAction")` (falls back to nextTurn without the
    capability), re-set after every attach and conversation change.
  - Because it reads local sockets, it works on hosts without Switchboard, so Relay doesn't need
    the standalone Bridge host service before removing its own listeners.
- **relay-shim** finds its session through `HARNESS_BRIDGE_SOCKET` + `whoami` (peer-credential
  checked) and registers with the conversation it names, replacing process-ancestry matching.
  Ancestry stays as the fallback until every harness has a binding.
- Relay's own hooks and Pi extension are removed one harness at a time, once that harness's
  adapter has a binding and the behaviour is verified live.

## Notes for whoever picks this up

- Resolved 2026-12-23: Relay's restore loop is removed and Switchboard's persistence reconciler
  ships with the one-time import verified (step 8), so the old "never run both restore loops"
  warning no longer applies.
