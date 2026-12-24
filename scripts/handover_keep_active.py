"""One-off: stop Relay's Keep active on a host whose Switchboard now keeps those sessions alive.

Turns Relay's Keep active off (enabled = 0) for that host's agents, so Relay's restore loop never
restores there alongside Switchboard. It only changes Relay's database: it never touches
Switchboard's list. Use it after ticking the same sessions in that host's Switchboard.

    uv run python scripts/handover_keep_active.py tom-ai-machine            # dry run: lists them
    uv run python scripts/handover_keep_active.py tom-ai-machine --apply
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import time
from pathlib import Path


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("host")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--db", default=os.environ.get("RELAY_DB", str(Path.home() / ".local/share/relay/relay.db")))
    args = ap.parse_args()
    conn = sqlite3.connect(args.db, timeout=10)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT participant_id, label, conversation_id FROM keep_active WHERE host = ? AND enabled = 1",
                        (args.host,)).fetchall()
    for r in rows:
        print(f"{r['participant_id']}  {r['label'] or '-'}  {r['conversation_id']}")
    if not args.apply:
        print(f"{len(rows)} kept active by Relay on {args.host}; add --apply to hand them to Switchboard")
        return
    with conn:
        conn.execute("UPDATE keep_active SET enabled = 0, state = 'pending', restore_id = NULL, detail = NULL,"
                     " updated_at = ? WHERE host = ? AND enabled = 1", (time.time(), args.host))
    print(f"{len(rows)} handed over: Relay no longer restores them on {args.host}")


if __name__ == "__main__":
    main()
