"""Pass counts per scenario for one or more labels: uv run python evals/summary.py text1 text2"""

import collections
import json
import sys
from pathlib import Path

SETUPS = ("opus", "haiku", "codex", "pi", "vibe", "muse")
got: dict = collections.defaultdict(lambda: [0, 0])
scenarios: list[str] = []
for label in sys.argv[1:]:
    for setup in SETUPS:
        f = Path(__file__).parent / "results" / f"{label}-{setup}.jsonl"
        for line in f.read_text().splitlines() if f.exists() else []:
            d = json.loads(line)
            cell = got[label, setup, d["scenario"]]
            cell[0] += d["passed"] == d["of"]
            cell[1] += 1
            if d["scenario"] not in scenarios:
                scenarios.append(d["scenario"])
cols = [(label, s) for s in SETUPS for label in sys.argv[1:]]
print("| Scenario | " + " | ".join(f"{s} {label}" for label, s in cols) + " |")
print("|---|" + "---|" * len(cols))
for sc in scenarios:
    print(f"| `{sc}` | " + " | ".join("/".join(map(str, got[label, s, sc])) if (label, s, sc) in got else "" for label, s in cols) + " |")
