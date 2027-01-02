"""Which Lambda builds can run smaller: read the usage lines from CloudWatch Logs. Read-only.

    python3 scripts/fit_memory.py                       # every check that reports, last 14 days
    python3 scripts/fit_memory.py --match tesla-site-pr --days 7
    python3 scripts/fit_memory.py --aws "cloud-aws run -- aws"

A build prints a ``SPECTER_USAGE`` line when its pipeline has ``usage_report=True`` (see
``specter_pipeline/usage.py``). For each CodeBuild project this lists the builds seen, the size
they ran on, the highest peak, the cores in use, and the size that would hold the peak with room
to spare. "now" is read from the memory the build saw, so it needs no access to the project.

A smaller size is suggested only when the builds stay near one core: Lambda gives CPU in
proportion to memory, so a build that uses several cores would only run longer for the same money.
The saving assumes the smaller size is as fast, which holds for one-core work at 2 GB and above.
Change one step, watch a few builds, then change the rest.

Standard library and the AWS CLI only. It needs logs:DescribeLogGroups and logs:FilterLogEvents.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import shlex
import statistics
import subprocess
import sys
import time
from pathlib import Path

# Loaded by path: importing the specter_pipeline package would need aws-cdk-lib, and this script
# must run with nothing installed.
_spec = importlib.util.spec_from_file_location(
    "specter_usage", Path(__file__).resolve().parent.parent / "specter_pipeline" / "usage.py"
)
_usage = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_usage)
LAMBDA_SIZES_GB, ONE_CORE, TIGHT = _usage.LAMBDA_SIZES_GB, _usage.ONE_CORE, _usage.TIGHT
USAGE_MARK, fitted_size, parse_usage = _usage.USAGE_MARK, _usage.fitted_size, _usage.parse_usage

#: ARM Lambda compute in us-east-1, per GB-second (x86 is twice this).
USD_PER_GB_SECOND = 0.00001


def size_of(total_mb: int) -> int:
    """The Lambda size a build ran on, from the memory it saw. A build sees a little more than
    its nominal size (measured January 2027: 2,231 MB on 2 GB, 4,404 MB on 4 GB), so this is the
    largest size that is not more than what it saw."""
    return max((s for s in LAMBDA_SIZES_GB if s * 1024 <= total_mb), default=LAMBDA_SIZES_GB[0])


def summarize(project: str, builds: list[dict[str, int]]) -> dict:
    """One project's builds as a row: what it runs on, what it used, what would fit."""
    now = max(size_of(b["total_mb"]) for b in builds)
    peak = max(b["peak_mb"] for b in builds)
    cores = statistics.median(b["cpu_s"] / b["wall_s"] if b["wall_s"] else 0.0 for b in builds)
    seconds = statistics.mean(b["wall_s"] for b in builds)
    fit, note = min(fitted_size(peak), now), ""
    if peak > now * 1024 * TIGHT:
        fit = next((x for x in LAMBDA_SIZES_GB if x > now), now)
        note = f"peak is {peak} MB of {now} GB: {fit} GB is safer" if fit > now else "at Lambda's largest size"
    elif fit < now and cores > ONE_CORE:
        fit, note = now, f"uses {cores:.1f} cores: smaller would be slower"
    elif fit < now:
        note = f"try {fit} GB"
    saved = max(0, now - fit) * seconds * USD_PER_GB_SECOND * 100
    return {"project": project, "builds": len(builds), "now_gb": now, "peak_mb": peak,
            "cores": round(cores, 2), "seconds": round(seconds), "fit_gb": fit,
            "usd_saved_per_100_builds": round(saved, 2), "note": note}


def read(aws: list[str], match: str, days: int) -> dict[str, list[dict[str, int]]]:
    def call(*args: str) -> dict:
        done = subprocess.run([*aws, *args, "--output", "json"], capture_output=True, text=True, check=False)
        if done.returncode:
            raise SystemExit(f"{' '.join(args[:2])} failed: {done.stderr.strip()[-300:]}")
        return json.loads(done.stdout or "{}")

    groups, token = [], None
    while True:
        page = call("logs", "describe-log-groups", "--log-group-name-prefix", "/aws/codebuild/",
                    *(["--next-token", token] if token else []))
        groups += [g["logGroupName"] for g in page.get("logGroups", []) if match in g["logGroupName"]]
        token = page.get("nextToken")
        if not token:
            break
    start = str(int((time.time() - days * 86400) * 1000))
    found: dict[str, list[dict[str, int]]] = {}
    for group in groups:
        token = None
        while True:
            page = call("logs", "filter-log-events", "--log-group-name", group, "--start-time", start,
                        "--filter-pattern", f'"{USAGE_MARK}"', *(["--next-token", token] if token else []))
            for event in page.get("events", []):
                usage = parse_usage(event["message"])
                if usage:
                    project = group.removeprefix("/aws/codebuild/").removesuffix("/builds")
                    found.setdefault(project, []).append(usage)
            token = page.get("nextToken")
            if not token:
                break
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--match", default="", help="only log groups whose name contains this")
    parser.add_argument("--days", type=int, default=14)
    parser.add_argument("--aws", default="aws", help='the AWS CLI command, such as "cloud-aws run -- aws"')
    parser.add_argument("--json", action="store_true", help="print the rows as JSON")
    args = parser.parse_args()
    rows = [summarize(p, b) for p, b in sorted(read(shlex.split(args.aws), args.match, args.days).items())]
    rows.sort(key=lambda r: -r["usd_saved_per_100_builds"])
    if args.json:
        print(json.dumps(rows, indent=1))
        return 0
    if not rows:
        print("No usage lines found. Builds print one when their pipeline has usage_report=True.")
        return 0
    print(f"{'project':44} {'builds':>6} {'now':>5} {'peak':>8} {'cores':>5} {'time':>6} {'fit':>5} {'$/100':>6}  note")
    for r in rows:
        print(f"{r['project'][:44]:44} {r['builds']:>6} {r['now_gb']:>3}GB {r['peak_mb']:>6}MB {r['cores']:>5} "
              f"{r['seconds']:>5}s {r['fit_gb']:>3}GB {r['usd_saved_per_100_builds']:>6}  {r['note']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
