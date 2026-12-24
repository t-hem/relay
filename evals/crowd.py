"""A busy Relay and a long earlier conversation, to see whether more to read makes agents miss things.

    evals/run.py ... --crowd 36 --prior 60000

--crowd N adds N other agents, 10 open tasks and 200 older posts in #general before the scenario's own.
--prior N gives the agent an earlier turn of about N tokens of log output (Pi only), so Relay's tool
descriptions are that far behind what it is asked now. Everything is made up and the same every time.
"""

from __future__ import annotations

import random
import time
from pathlib import Path
from typing import Any

from relay.store import Caller

NAMES = ("alder ansel basil birch briar cedar clover dorian elm fennel fern flint garnet hazel heath indigo ivy jasper juno laurel "
         "linden lark maple mica moss nettle oakley olive onyx pike poppy quill reed robin rue sage slate sorrel teal thistle").split()
WORK = [("Search", "Reindexing the product catalogue"), ("Search", "Tuning ranking weights"), ("Payments", "Refund flow for gift cards"),
        ("Payments", "Card retry rules"), ("Mobile", "Offline mode for the Android client"), ("Mobile", "Push notification settings"),
        ("Data", "Backfilling the events table"), ("Data", "Weekly revenue report"), ("Docs", "Rewriting the onboarding guide"),
        ("Docs", "API reference examples"), ("Media", "Thumbnail generation"), ("Media", "Video transcoding presets")]
POSTS = ["The {a} build is green again after the dependency bump.", "Row counts for {a} match between the old and new tables.",
         "I'm done with the {a} fixtures. They're merged.", "The {a} tests are about 20 seconds faster with the new cache.",
         "Heads-up: {a} docs moved to the wiki. The old page links there.", "Renamed two {a} settings. Defaults are unchanged.",
         "The flaky {a} test was a clock problem. Fixed on main.", "Finished the {a} review. Two small comments, nothing blocking.",
         "The {a} dashboard has a new panel for queue depth.", "Nightly {a} job took 14 minutes, about the same as last week."]
POST_COUNT = 200


def fill(server: Any, n: int, special: dict[int, str] | None = None) -> None:
    """`special`: posts with their own text, by how many posts from the end they are."""
    store, rng = server.store, random.Random(7)
    store.messages_per_minute = 10**6
    people: list[Caller] = []
    for i in range(n):
        app, work = WORK[i % len(WORK)]
        a = server.colleague(NAMES[i], work + (f", part {i // len(WORK) + 1}" if i >= len(WORK) else ""))
        store.set_profile(a.participant_id, application=app, responsibilities="App Development")
        people.append(a)
    if not people:
        people = [server.colleague("ansel", WORK[0][1]), server.colleague("birch", WORK[2][1])]
    for i, a in enumerate(people[:10] if n else []):
        store.create_task(a.participant_id, WORK[i % len(WORK)][1], application=WORK[i % len(WORK)][0], resources=[f"{NAMES[i]}-db"])
    count = POST_COUNT if n else 20
    first = None
    for k in range(count, 0, -1):
        body = (special or {}).get(k) or rng.choice(POSTS).format(a=rng.choice(WORK)[0].lower())
        mid = store.post_to_channel(rng.choice(people), "general", body)["message"]["id"]
        first = first or mid
    with store.tx() as c:  # over the last two days, ending three hours ago
        c.execute("UPDATE messages SET created_at = ? - (? - id) * ? WHERE id >= ?",
                  (time.time() - 3 * 3600, first + count - 1, 45 * 3600 / count, first))
    store.messages_per_minute = 20


def log_lines(n: int, seed: int = 11) -> list[str]:
    """Ordinary service output, with warnings and with errors that put themselves right."""
    rng, out, t = random.Random(seed), [], 6 * 3600
    services = ["gateway", "catalogue", "geocoder", "mailer", "thumbnailer", "sessions", "scheduler"]
    while len(out) < n:
        t += rng.randint(1, 9)
        at, s = f"2026-12-24T{t // 3600 % 24:02}:{t // 60 % 60:02}:{t % 60:02}", rng.choice(services)
        r, job = rng.random(), rng.randint(10000, 99999)
        if r < 0.03:
            out += [f"{at} ERROR {s}: request {job} failed: upstream timeout (attempt 1 of 3)",
                    f"{at} INFO  {s}: request {job} succeeded on attempt 2"]
        elif r < 0.08:
            out.append(f"{at} WARN  {s}: slow response for request {job} ({rng.randint(900, 2400)} ms)")
        else:
            out.append(f"{at} INFO  {s}: handled request {job} in {rng.randint(3, 240)} ms")
    return out[:n]


def prior_file(folder: Path, tokens: int) -> Path:
    f = folder / "morning.log"
    f.write_text("\n".join(log_lines(tokens // 43, seed=5)) + "\n")
    return f
