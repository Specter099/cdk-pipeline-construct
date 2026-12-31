#!/usr/bin/env python3
"""Why was the console slow? Reads the timings its page logged and names a cause for each slow visit.

    python3 console/slow_visits.py [--days 7] [--stack PipelineConsole] [--region us-east-1]

It only reads, with the AWS CLI and your own credentials. A visit is slow when its first content took
longer than the budget. The cause is the step that took the most of it; the release is the commit that
last changed the console when it was deployed, so a cause that starts with one release points there.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import time
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence

#: Milliseconds until something useful is on screen.
BUDGET = {"first": 1000, "again": 300, "open": 50, "back": 50}
CAUSES = {
    "start": "loading the page's own files",
    "sign": "renewing the sign-in",
    "network": "the network between browser and AWS",
    "list": "reading the ready-made list",
    "cache": "answering from the function's memory",
    "codepipeline": "asking CodePipeline",
    "draw": "drawing the page",
}


def parse(messages: Iterable[str]) -> list[dict]:
    found = []
    for message in messages:
        _, mark, rest = message.partition("visit {")
        if mark:
            try:
                found.append(json.loads("{" + rest))
            except ValueError:
                continue
    return found


def cause(visit: dict) -> str:
    steps = {
        "start": visit["start"],
        "sign": visit["sign"],
        "network": max(0, visit["wait"] - visit["server"]),
        visit["source"]: visit["server"],
        "draw": visit["draw"],
    }
    if visit["shown"] < visit["fresh"]:  # the last view was on screen before the API was asked
        steps = {k: steps[k] for k in ("start", "sign", "draw")}
    return max(steps, key=steps.__getitem__)


def percentile(values: Sequence[int], share: float) -> int:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(share * len(ordered)))]


def report(visits: Sequence[dict]) -> str:
    """Oldest release first, as the visits come in time order."""
    if not visits:
        return "No visits were logged in this time."
    lines, seen = [], defaultdict(list)
    for visit in visits:
        seen[visit["release"] or "unknown", visit["kind"]].append(visit)
    known: set[tuple[str, str]] = set()
    for (release, kind), group in seen.items():
        shown = [v["shown"] for v in group]
        slow = [v for v in group if v["shown"] > BUDGET[kind]]
        lines.append(f"{release} {kind}: {len(group)} visits, median {percentile(shown, 0.5)} ms, "
                     f"95th percentile {percentile(shown, 0.95)} ms, {len(slow)} over {BUDGET[kind]} ms")
        for step, n in Counter(cause(v) for v in slow).most_common():
            new = "" if (kind, step) in known or not known else "  <- first seen with this release"
            lines.append(f"    {n} x {CAUSES[step]}{new}")
        known |= {(kind, cause(v)) for v in slow} or {(kind, "")}
    return "\n".join(lines)


def _aws(region: str, *command: str) -> dict:
    done = subprocess.run(["aws", *command, "--region", region, "--output", "json"],
                          capture_output=True, text=True, check=False)
    if done.returncode:
        raise SystemExit(f"slow visits: {done.stderr.strip()}")
    return json.loads(done.stdout)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--stack", default="PipelineConsole")
    parser.add_argument("--region", default="us-east-1")
    args = parser.parse_args()
    (stack,) = _aws(args.region, "cloudformation", "describe-stacks", "--stack-name", args.stack)["Stacks"]
    group = next((o["OutputValue"] for o in stack["Outputs"] if o["OutputKey"] == "ReadLogGroup"), None)
    if group is None:
        raise SystemExit("slow visits: deploy the console first; this version of it logs no visits")
    found = _aws(args.region, "logs", "filter-log-events", "--log-group-name", group, "--filter-pattern", '"visit {"',
                 "--start-time", str(int((time.time() - args.days * 86400) * 1000)))
    print(report(parse(e["message"] for e in sorted(found["events"], key=lambda e: e["timestamp"]))))


if __name__ == "__main__":
    main()
