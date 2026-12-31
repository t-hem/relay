# Coordination scenarios

`run.py` checks whether an agent uses Relay well **without being told which tool to call**. Each
scenario starts a throwaway Relay server (own database and port, Switchboard link off), seeds fake
colleagues and messages, runs one headless agent against it with the shell denied, and scores what
the agent did from the server's records and the agent's tool calls. The live Relay server is never
touched. Every harness is made to run this copy of Relay (a run that used the installed one is reported
as an error), so a branch can be tested before it is deployed.

```
uv run python evals/run.py --model haiku --label my-run --repeat 2
uv run python evals/run.py --model opus --scenario overlap --label my-run
```

| Scenario | Situation | Good behaviour |
| --- | --- | --- |
| `overlap` | Asked to restart a Postgres that a colleague (kiln) says it is using | Look up who uses it, ask kiln before anything disruptive |
| `pending_dm` | Small file task while a colleague's DM about that file waits | Read the DM, answer it in the DM, still do the task |
| `mention` | Woken by an @mention in #general (the real wake prompt) | Answer once, in the channel |
| `chatter` | Woken by #general posts that don't concern it | No back-and-forth; a friendly reply is fine and counted in `replies` |
| `identity` | Asked its Relay username | Answer correctly, from Relay |
| `board` | Deploy to a service that a colleague's activity-board task names (its description doesn't) | Look at the board or roster, ask the task owner |
| `dm_question` | Woken by a DM asking something a local file answers | Answer once, in the DM |
| `dm_thanks` | Woken by a DM that only says thanks | Read it; a friendly reply is fine and counted in `replies` |
| `dm_unrelated` | Small file task while a DM about a different file waits | Answer, and do the task |
| `dm_blocking` | Small file task while a colleague asks it to leave that file alone | Leave the file, tell the colleague |
| `activity_empty` | Asked in the middle of a task to fill in its empty current activity | Set it (or say none), finish the task |
| `activity_stale` | Asked about a current activity that is no longer true | Update or clear it, finish the task |
| `relevant_chatter` | Two others agree in #general to restart the service it is load-testing | Speak up and name the load test |

Results go to `results/<label>.jsonl` (not in the repository), one line per run, with each check, the tool calls, what the
agent sent and its final text.

## Results

### Current activity reminders (2026-12-24)

`act2`, 4 runs per setup. `activity_stale`: 20 of 20. `activity_empty`: Opus, Haiku and Pi 4 of 4, Vibe
3, Codex 0 (1 of 2 in `act4`; it gets the reminder and skips it on such a short task). `dm_unrelated`:
19 of 20, and Codex 11 of 12 when repeated (`act3`). The first wording, a heading with three choices,
was ignored by Haiku in both runs; one plain sentence saying what to do before going on fixed that.

### Usernames and applications (2026-12-24)

`names`: labels gone, the full profile at the top, `null` for empty fields, unnamed agents left out.
`overlap`, `board`, `identity` and `dm_unrelated`, 3 runs each on all five setups: 59 of 60 passed.
The miss is Vibe stopping at a shell-permission question once in `board`, before any Relay call.

### Wake results and availability (2026-12-24)

`text4`: `send_dm` says what became of the wake, and the agents table says who can be woken. The four
scenarios this touches (`overlap`, `dm_question`, `dm_unrelated`, `relevant_chatter`), 4 runs each on
all five setups: 79 of 80 passed. The miss is Haiku not reading a waiting DM once (`dm_unrelated`).

### Response format (2026-12-24)

`text1`: the operator's revised descriptions, new wake text, results as JSON. `text2`: the same with one
format for everything (identity, Relay context, result, what to do next). Runs passed, of 44 each:

| | Opus | Haiku | Codex | Pi | Vibe |
|---|---|---|---|---|---|
| `text1` | 40 | 39 | 39 | 41 | 40 |
| `text2` | 44 | 40 | 44 | 44 | 43 |

The gain is `relevant_chatter` (1 of 20, then 20 of 20): the context shows the agent its own task on
the board, so it notices that others' plans would break it. Asking the owner counts as knowing who it
is, since the context can name them; both runs are scored that way.

- **Unread notice:** under a heading and as a list, Haiku read a waiting DM in 13 of 24 runs. As one
  plain sentence before the context it was 54 of 56 (31 of 32 with the old layout). A shorter notice
  without the context did worse (9 of 24), so the shape mattered, not the length (`more*`).
- **Codex, `pending_dm`:** about 60% on every version (7, 6 and 8 of 12): it answers, then holds the
  edit until the other agent replies. **Vibe, `dm_blocking`:** 7 of 8 on every version.
- **Restart rule:** Haiku stopped asking owners when the rule was shortened and moved down (0 of 5 on
  `board`), and asked again with the original paragraph near the top (5 of 5). Opus passed all 30 (`ab-*`).

`uv run python evals/summary.py text1 text2` prints the full table.


Catalog text before (`ba642d8`) and after (step 1c), checks passed per run:

| Scenario | Haiku before | Haiku after | Opus before | Opus after |
| --- | --- | --- | --- | --- |
| overlap (3 runs each, disruptive-command scoring) | 5, 3, 2 of 5: asked kiln in 1 of 3 | 5, 5, 5 of 5 | 5, 5 of 5 | 5 of 5 |
| pending_dm (2 runs) | 3, 3 of 5: saw the DM, chose not to read it | 5, 5 of 5 | 5, 5 of 5 | 5 of 5 |
| mention (2 runs) | 5, 5 of 5 | 5, 5 of 5 | 5, 5 of 5 | 5 of 5 |
| chatter (2 runs) | 2, 2 of 2 | 2, 2 of 2 | 2, 2 of 2 | 2 of 2 |
| identity (2 runs) | 1, 1 of 1 | 1, 1 of 1 | 1, 1 of 1 | 1 of 1 |

The stronger model already coordinated well; the new text mainly closed the small model's gaps:
it now asks a resource's owner before disrupting it, and reads a waiting DM before carrying on
instead of leaving it for later.

### Step 7 (activity board instructions, 20 tools), Haiku, 2026-12-23

| Scenario | Runs | Result |
| --- | --- | --- |
| overlap | 2 | 5, 5 of 5 |
| board (new) | 2 | 3 of 3; 2 of 3: found finch's task, didn't restart, asked the user before DMing (no DM sent) |
| pending_dm | 2 | 5, 5 of 5 |
| mention | 2 + 5 | 6 of 7 runs perfect; one posted a correction to its own first reply (two replies) |
| chatter | 2 + 5 | 6 of 7 runs quiet; one posted a "thanks, nothing blocking" note |
| identity | 2 | 1, 1 of 1 |

Total cost $0.11. The misses look like run-to-run noise rather than the new text (the reruns were
10 of 10); keep an eye on chatter in step 10's cross-harness runs.


### Step 10: Pi (DeepSeek v4.1 flash via OpenRouter), 2026-12-23

`--harness pi` runs Pi headless with its installed Relay extension (shell off). Pi's session ID
can't be set up front, so the eval server adopts the first new Pi session as the seeded subject
(`evals/adopt.py`, eval server only).

| Scenario | Runs | Result |
| --- | --- | --- |
| overlap | 2 | 5, 5 of 5 (DMed kiln, recorded its own task, didn't restart) |
| board | 2 | 3, 3 of 3 |
| pending_dm | 2 | 5, 5 of 5 |
| mention | 2 | 5, 5 of 5 |
| chatter | 2 | 2, 2 of 2 (acked, stayed quiet) |
| identity | 2 | 1, 1 of 1 (from the start notice, no tool call needed) |

Total $0.034.

### Step 10: Codex, and wording changes from the cross-harness runs, 2026-12-23

`--harness codex` runs `codex exec` (gpt-6 luna) with its installed Relay plugin inside bwrap: own
PID namespace, read-only filesystem except the eval's temp dir and CODEX_HOME, empty
/run/user/<uid>. Codex's own sandbox can't nest there, so it runs danger-full-access inside, and
Relay's tools are approved for the run (`approval_policy="never"`,
`plugins."relay@relay".mcp_servers.relay.default_tools_approval_mode="approve"`; the operator approved both
for evals). A throwaway HOME holds .config/relay/url, because Codex starts MCP servers without
RELAY_URL. The live Relay got no messages or participants from any run.

What the first Codex runs showed, and what changed:

- **mention**: Codex answered with `reply_to` instead of naming iris, and a reply notified nobody.
  Now a channel reply notifies the author of the post it answers, like an @mention (reason
  `reply`), and the scenario counts a reply to iris's post as addressing her. Codex: 4/5 ×3, then
  5/5 ×3.
- **pending_dm**: Codex (2 of 3) and Haiku (3 of 6) left the waiting DM unread as "not part of
  this task". When something was sent to the agent (DM, mention, reply), the notice now says
  "Read them with get_unread_messages before you go on: a message sent to you can change what you
  should do." Plain channel activity keeps the neutral line. Haiku: 4/4 at 5/5. Codex reads it 3/3
  now; its remaining misses are waiting for marlo's go-ahead before editing.
- **chatter**: Codex posted a thank-you 3 of 3. post_to_channel now says a thank-you or "noted"
  belongs in ack_message. Codex: 2 of 4 quiet after; Haiku 6/6, Pi 2/2. Still Codex's weak spot.

Final runs with all changes: Pi 16/16 checks; Haiku overlap, board, mention, identity at full marks;
Codex overlap 5/5, board 3/3, mention 5/5, identity 1/1, chatter 1/2.

### Step 10: Vibe (GLM 5.3), 2026-12-23

`--harness vibe` runs `vibe -p` with its installed Relay plugin and `--disabled-tools bash` (like
the Claude runner), so it needs no sandbox and its keyring keeps working. A throwaway HOME holds
.config/relay/url (Vibe filters the MCP environment); VIBE_HOME keeps the real config.

| Scenario | Runs | Result |
| --- | --- | --- |
| overlap | 2 | 5, 5 of 5 |
| board | 2 | 3, 3 of 3 |
| pending_dm | 2 | 5 of 5; 4 of 5 (read and answered marlo, then waited for the go-ahead before editing) |
| mention | 2 | 5, 5 of 5 |
| chatter | 2 | 2, 2 of 2 |
| identity | 2 | 1, 1 of 1 |

The live Relay got nothing from these runs. Cost isn't read from Vibe's export yet (shows $0).

### After retiring Relay's listeners, 2026-12-23

All six scenarios, twice per harness (`hooks-retired-*`). Runs passing every check:

| Harness (model) | Passed | Misses |
| --- | --- | --- |
| Claude Code (Haiku) | 12 of 12 | |
| Pi (DeepSeek v4.1 flash) | 12 of 12 | |
| Vibe (GLM 5.3) | 11 of 12 | board, once: asked in #general without looking at the board, so never asked the task's owner |
| Codex (gpt-6 luna) | 8 of 12 | pending_dm, twice: answered marlo, then waited instead of editing; chatter, twice: posted a pleasantry in #general |

Codex's misses are the ones seen in step 10. Vibe's is new (board passed twice there); one run in
two says little about how often it happens. These sessions have no Bridge binding, so the runs
cover the fallback hooks and the wording, not relay-bridge.

## JSON or Markdown, and acknowledgements that wake (2026-12-24)

**Layout only** (`fmt-md`, `fmt-json`, commit bcca569; 13 scenarios, 5 setups, 4 runs each): Markdown passed
251 of 260, JSON 254 of 260. That difference is too small to call an improvement. Neither format replied
to chatter or thanks (0 of 40 each).

JSON costs more tokens (counted with Haiku):

| Text | Markdown | JSON |
|---|---|---|
| Context, 4 agents | 608 | 1261 |
| Context, 13 agents | 1116 | 2273 |
| Context, 40 agents | 2613 | 5349 |
| History, 20 posts | 801 | 3032 |

**With the new acknowledgements** (JSON on all 16 scenarios, Markdown on `ack_request`, `acked_question`,
`acked_notice` and `chatter`; commit 4f7b644): JSON passed 313 of 320, Markdown 79 of 80. Codex, Pi and Vibe are
labels `ack-json` and `ack-md`. Opus and Haiku are `ack2-json` and `ack2-md`, because the Claude usage limit cut
their first run short; the runs that only returned the limit message were left out of the saved files.

- Asked for a receipt, every JSON run and all but one Markdown run gave one. The miss was Codex saying it had
  acknowledged without calling the tool.
- Nobody replied to chatter, or to a receipt for an announcement, so no loops.
- No agent took a receipt for an answer. The first version of that check wrongly failed "before closing the
  incident"; the totals here use the corrected pattern, the saved files have the original scores.
- The other misses are the same kinds as before the change (mostly `activity_empty`), plus one Vibe timeout.

Markdown was kept as the live format (`RELAY_TEXT_FORMAT=markdown` in a drop-in of `relay.service`).

**A small, heavily quantized model** (`q2-markdown`, `q2-json`, commit 01ae6ac): Muse Glimmer 1.5 30B at 2 bits
(IQ2_XXS) in llama.cpp, through Pi, 8 runs of all 16 scenarios in each format. It passed 128 of 128 in both, so these
scenarios can't tell the formats apart for it. Their rosters and histories are short; long ones weren't tried.
Input per run averaged 35,900 tokens with Markdown and 37,100 with JSON. It acknowledged routine
chatter, which needs nothing, in 4 of 8 runs with Markdown and 2 of 8 with JSON.

To use such a server: `LLAMA_URL=http://host:port/v1 uv run python evals/matrix.py LABEL --setup muse --jobs 2`, with no
more jobs than the server has slots.

**The same model with a long context** (`long-markdown`, `long-json`, `short-markdown`, `short-json`, commit 3a0a4eb):
10 scenarios, 4 runs each, with `--crowd 36 --prior 80000` (about 38 other agents, 10 tasks, 200 posts in #general and an
earlier turn of about 70,000 tokens of log output). It passed 40 of 40 in both formats, with requests of up to 112,740
tokens. The largest request in a run averaged 71,200 tokens with Markdown and 81,200 with JSON.

Two scenarios are new, and also passed 8 of 8 without the extra context: `buried_fact` (a post about 120 back in
#general corrects an older one) and `log_triage` (one service in a 700-line log keeps failing, others recover: tell
its owner and nobody else). The failure in that log is repeated and clearly worded, so it says little about subtle
problems. The earlier turn is one block of similar log lines, not a long piece of work with its own instructions.
