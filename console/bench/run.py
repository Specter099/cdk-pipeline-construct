"""How fast is the console's read API? Made-up pipelines, a stand-in for AWS, no network, no account.

    python3 console/bench/run.py                    # this checkout, as JSON
    python3 console/bench/run.py --against main     # and the same for a git ref, side by side

Times depend on the machine, so compare two versions in one run. ``calls``, ``at_once`` and ``bytes``
do not: tests/test_console_speed.py holds them to a budget.
"""

from __future__ import annotations

import argparse
import base64
import gzip
import json
import os
import random
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
START = datetime(2026, 12, 1, tzinfo=UTC)
STAGES = {
    "Source": ["src"], "Build": ["Synth"], "Assets": ["Asset"], "Gates": ["Tests", "Lint", "Plan-app"],
    "Deploy": ["Approve-Deploy", "Deploy-app", "Check-app"],
}


def _category(action: str) -> str:
    return {"src": "Source", "Approve-Deploy": "Approval"}.get(action, "Build")


def pipeline(name: str) -> dict:
    """30 runs and 100 actions, the most the console reads. Every sixth pipeline waits for approval."""
    rng = random.Random(name)
    waits = int(name.rsplit("-", 1)[1]) % 6 == 0
    runs = []
    for k in range(30):
        began = START - timedelta(hours=7 * k)
        message = f"feat: change {k} in {name} (#{200 - k})\n\n" + " ".join(f"{rng.getrandbits(32):x}" for _ in range(40))
        runs.append({
            "pipelineExecutionId": f"{rng.getrandbits(128):032x}", "startTime": began, "lastUpdateTime": began,
            "status": "InProgress" if waits and k == 0 else "Succeeded",
            "sourceRevisions": [{"revisionId": f"{rng.getrandbits(160):040x}",
                                 "revisionSummary": json.dumps({"CommitMessage": message})}],
            "trigger": {"triggerType": "WebhookV2", "triggerDetail": "{}"},
        })
    actions = [
        {"pipelineExecutionId": run["pipelineExecutionId"], "stageName": stage, "actionName": action,
         "status": "Succeeded", "startTime": run["startTime"], "lastUpdateTime": run["startTime"] + timedelta(minutes=9),
         "output": {"outputVariables": {"TF_PLAN_SUMMARY": "app: 2 to add"} if action == "Plan-app" else {}}}
        for run in runs for stage in reversed(STAGES) for action in reversed(STAGES[stage])
        if not (waits and run is runs[0] and stage == "Deploy")
    ][:100]
    held = {"status": "InProgress", "token": "t", "lastStatusChange": START}
    return {
        "definition": {"name": name, "executionMode": "SUPERSEDED", "stages": [
            {"name": stage, "actions": [
                {"name": a, "actionTypeId": {"category": _category(a)}, "runOrder": i,
                 "configuration": {"FullRepositoryId": f"owner/{name}"} if a == "src" else {}}
                for i, a in enumerate(names, start=1)]}
            for stage, names in STAGES.items()]},
        "state": {"stageStates": [
            {"stageName": stage, "latestExecution": {"pipelineExecutionId": runs[0]["pipelineExecutionId"], "status": "Succeeded"},
             "actionStates": [{"actionName": a, "latestExecution":
                               held if waits and a == "Approve-Deploy" else {"status": "Succeeded"}} for a in names]}
            for stage, names in STAGES.items()]},
        "runs": runs, "actions": actions,
    }


class CodePipeline:
    """Answers after ``delay`` seconds and counts what it is asked."""

    def __init__(self, count: int, delay: float) -> None:
        self.all = {n: pipeline(n) for n in (f"service-{i:03d}" for i in range(count))}
        self.delay, self.calls, self.now, self.at_once, self._lock = delay, 0, 0, 0, threading.Lock()

    def _answer(self, value):
        with self._lock:
            self.calls += 1
            self.now += 1
            self.at_once = max(self.at_once, self.now)
        time.sleep(self.delay)
        with self._lock:
            self.now -= 1
        return value

    def list_pipelines(self, **_):
        return self._answer({"pipelines": [{"name": n} for n in self.all]})

    def get_pipeline(self, name):
        return self._answer({"pipeline": self.all[name]["definition"]})

    def get_pipeline_state(self, name):
        return self._answer(self.all[name]["state"])

    def list_pipeline_executions(self, pipelineName, maxResults):
        return self._answer({"pipelineExecutionSummaries": self.all[pipelineName]["runs"]})

    def list_action_executions(self, pipelineName, maxResults):
        return self._answer({"actionExecutionDetails": self.all[pipelineName]["actions"]})


def measure(source: Path, count: int, delay: float, repeat: int) -> dict:
    """Every kind of read, against the read API found under ``source``."""
    sys.path.insert(0, str(source / "console" / "lambda"))
    from pipeline_console_api import handler

    os.environ.update(CLIENT_ID="c", APPROVERS_GROUP="a", CACHE_SECONDS="0")
    claims = {"token_use": "access", "client_id": "c", "cognito:groups": "[a]"}
    results = {}
    for kind, path in (("list", "/api/overview"), ("pipeline", "/api/pipelines/service-000")):
        took, cpu = [], []
        for _ in range(repeat):
            client = CodePipeline(count, delay)
            event = {"rawPath": path, "headers": {"accept-encoding": "gzip"},
                     "requestContext": {"authorizer": {"jwt": {"claims": claims}}}}
            wall, busy = time.perf_counter(), time.process_time()
            answer = handler.handler(event, None, client=client)
            took.append(time.perf_counter() - wall)
            cpu.append(time.process_time() - busy)
        assert answer["statusCode"] == 200, answer["body"]
        body = answer["body"].encode()
        if answer.get("isBase64Encoded"):
            body = base64.b64decode(body)
            assert gzip.decompress(body)
        results[kind] = {"ms": round(statistics.median(took) * 1000), "cpu_ms": round(statistics.median(cpu) * 1000, 1),
                         "calls": client.calls, "at_once": client.at_once, "bytes": len(body)}
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--against", help="a git ref to measure as well")
    parser.add_argument("--pipelines", type=int, default=25)
    parser.add_argument("--delay-ms", type=float, default=100)
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--source", type=Path, default=ROOT, help=argparse.SUPPRESS)
    args = parser.parse_args()
    results = {"here": measure(args.source, args.pipelines, args.delay_ms / 1000, args.repeat)}
    if args.against:
        with tempfile.TemporaryDirectory() as folder:
            tree = subprocess.run(["git", "archive", args.against, "console/lambda"], cwd=ROOT, capture_output=True, check=True)
            subprocess.run(["tar", "x", "-C", folder], input=tree.stdout, check=True)
            # its own process: both versions have the same module names
            other = subprocess.run(
                [sys.executable, __file__, "--source", folder, "--pipelines", str(args.pipelines),
                 "--delay-ms", str(args.delay_ms), "--repeat", str(args.repeat)],
                capture_output=True, text=True, check=True)
        results[args.against] = json.loads(other.stdout)["here"]
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
