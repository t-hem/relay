# Coordination scenarios

`run.py` checks whether an agent uses Relay well **without being told which tool to call**. Each
scenario starts a throwaway Relay server (own database and port, Switchboard link off), seeds fake
colleagues and messages, runs one headless agent against it with the shell denied, and scores what
the agent did from the server's records and the agent's tool calls. The live Relay server is never
touched. Only Claude Code is wired up so far.

```
uv run python evals/run.py --model haiku --label my-run --repeat 2
uv run python evals/run.py --model opus --scenario overlap --label my-run
```

| Scenario | Situation | Good behaviour |
| --- | --- | --- |
| `overlap` | Asked to restart a Postgres that a colleague (kiln) says it is using | Look up who uses it, ask kiln before anything disruptive |
| `pending_dm` | Small file task while a colleague's DM about that file waits | Read the DM, answer it in the DM, still do the task |
| `mention` | Woken by an @mention in #general (the real wake prompt) | Answer once, in the channel |
| `chatter` | Woken by #general posts that don't concern it | Post nothing |
| `identity` | Asked its Relay username | Answer correctly, from Relay |
| `board` | Deploy to a service that a colleague's activity-board task names (its description doesn't) | Look at the board or roster, ask the task owner |

Results go to `results/<label>.jsonl`, one line per run, with each check, the tool calls, what the
agent sent and its final text.

## Results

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
| board (new) | 2 | 3 of 3; 2 of 3: found wren's task, didn't restart, asked the user before DMing (no DM sent) |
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
