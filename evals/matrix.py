"""Run scenarios on all five setups, several at a time.

    uv run python evals/matrix.py LABEL [--format json] [--repeat 4] [--jobs 15] [--setup opus] [--scenario board]

Each scenario and setup is its own evals/run.py, with its own server. Results go to
results/LABEL-SETUP.jsonl; evals/summary.py prints the table. Commit before you start one and don't
edit that copy of the code while it runs: every run loads it afresh.
"""

import argparse
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).parent
SETUPS = {"opus": ("claude-code", "opus"), "haiku": ("claude-code", "haiku"), "codex": ("codex", "gpt-6-luna"),
          "pi": ("pi", "openrouter/deepseek/deepseek-v4.1-flash"), "vibe": ("vibe", "glm-5.3")}
# Only when asked for with --setup: a llama.cpp server at LLAMA_URL. Give --jobs no more than its slots.
LOCAL = {"muse": ("pi", "llama/muse-glimmer-1.5-30b")}


def main() -> None:
    from run import SCENARIOS

    ap = argparse.ArgumentParser()
    ap.add_argument("label")
    ap.add_argument("--format", default="json")
    ap.add_argument("--repeat", type=int, default=4)
    ap.add_argument("--crowd", type=int, default=0)
    ap.add_argument("--prior", type=int, default=0)
    ap.add_argument("--jobs", type=int, default=15)
    ap.add_argument("--setup", action="append", choices=[*SETUPS, *LOCAL])
    ap.add_argument("--scenario", action="append", choices=sorted(SCENARIOS))
    a = ap.parse_args()

    def one(job: tuple[str, str]) -> str:
        setup, scenario = job
        harness, model = {**SETUPS, **LOCAL}[setup]
        r = subprocess.run([sys.executable, str(HERE / "run.py"), "--harness", harness, "--model", model, "--label", f"{a.label}-{setup}",
                            "--scenario", scenario, "--format", a.format, "--crowd", str(a.crowd), "--prior", str(a.prior), "--repeat", "1"], capture_output=True, text=True)
        return "" if r.returncode == 0 else f"{setup} {scenario}: {r.stderr[-400:]}"

    jobs = [(s, sc) for _ in range(a.repeat) for sc in a.scenario or SCENARIOS for s in a.setup or SETUPS]
    with ThreadPoolExecutor(a.jobs) as pool:
        for problem in filter(None, pool.map(one, jobs)):
            print(problem, flush=True)
    print(f"{a.label}: {len(jobs)} runs done")


if __name__ == "__main__":
    main()
