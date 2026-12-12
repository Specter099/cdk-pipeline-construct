"""Turns CodePipeline API responses into what the console shows. Pure functions, no AWS calls.

Every output dict is built field by field. The waiting approval's token is in the state response
and must never leave this module.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta

#: CodePipeline's own timeout for an approval that sets none.
DEFAULT_APPROVAL_MINUTES = 7 * 24 * 60

_SQUASH_PR = re.compile(r"\(#(\d+)\)\s*$")
_MERGE_PR = re.compile(r"^Merge pull request #(\d+)\b")


def pr_number(message: str) -> int | None:
    """The PR behind a commit, from GitHub's squash or merge message. Never guessed."""
    first = message.split("\n", 1)[0]
    match = _MERGE_PR.search(first) or _SQUASH_PR.search(first)
    return int(match.group(1)) if match else None


def _message(summary: str) -> str:
    """A GitHub source summary is a JSON string holding the commit message."""
    try:
        parsed = json.loads(summary)
        return str(parsed["CommitMessage"])
    except (ValueError, KeyError, TypeError):
        return summary


def commit_of(execution: Mapping, repo: str | None) -> dict | None:
    """The commit of an execution, from a ListPipelineExecutions or GetPipelineExecution item."""
    revisions = execution.get("sourceRevisions") or execution.get("artifactRevisions") or []
    if not revisions or not revisions[0].get("revisionId"):
        return None
    sha = revisions[0]["revisionId"]
    message = _message(revisions[0].get("revisionSummary") or "")
    number = pr_number(message)
    base = f"https://github.com/{repo}" if repo else None
    title, _, body = message.partition("\n")
    return {
        "sha": sha,
        "short": sha[:7],
        "title": title,
        "body": body.strip()[:2000],
        "repo": repo,
        "pr": number,
        "url": None if base is None else f"{base}/pull/{number}" if number else f"{base}/commit/{sha}",
    }


def repo_of(definition: Mapping) -> str | None:
    for stage in definition["stages"]:
        for action in stage["actions"]:
            if action["actionTypeId"]["category"] == "Source":
                return action.get("configuration", {}).get("FullRepositoryId")
    return None


def approval_actions(definition: Mapping) -> list[tuple[str, Mapping]]:
    """(stage name, action) for every approval, found by category and never by name."""
    return [
        (stage["name"], action)
        for stage in definition["stages"]
        for action in stage["actions"]
        if action["actionTypeId"]["category"] == "Approval"
    ]


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def inbound_ids(stage_state: Mapping) -> list[str]:
    """Runs held at a stage's entrance, waiting for it to free up."""
    return _inbound(stage_state)


def _inbound(stage_state: Mapping) -> list[str]:
    items = stage_state.get("inboundExecutions") or (
        [stage_state["inboundExecution"]] if stage_state.get("inboundExecution") else []
    )
    return [i["pipelineExecutionId"] for i in items]


def build_view(
    definition: Mapping,
    state: Mapping,
    executions: Sequence[Mapping],
    action_executions: Sequence[Mapping],
    get_execution: Callable[[str], Mapping],
) -> dict:
    """Everything shown for one pipeline.

    ``executions`` is newest first, as ListPipelineExecutions returns it. ``get_execution`` fetches
    one that has aged out of that page (a parked or waiting execution can be old).
    """
    repo = repo_of(definition)
    listed = {e["pipelineExecutionId"]: e for e in executions}
    fetched: dict[str, Mapping] = {}

    def commit(execution_id: str | None) -> dict | None:
        if not execution_id:
            return None
        if execution_id not in listed and execution_id not in fetched:
            fetched[execution_id] = get_execution(execution_id)
        return commit_of(listed.get(execution_id) or fetched[execution_id], repo)

    def newer_than(execution_id: str, sha: str | None) -> tuple[list[dict], bool]:
        """Other commits that started after this execution. The flag is "cannot tell"."""
        if execution_id not in listed:
            return [], True
        started = listed[execution_id]["startTime"]
        found: dict[str, dict] = {}
        for other in executions:
            if other["startTime"] <= started:
                continue
            c = commit_of(other, repo)
            if c and c["sha"] != sha and c["sha"] not in found:
                found[c["sha"]] = {**c, "status": other["status"]}
        return list(found.values()), False

    states = {s["stageName"]: s for s in state["stageStates"]}
    merges = _merges(executions, repo)
    live = _live(definition, action_executions, commit)

    waiting = []
    for stage_name, action in approval_actions(definition):
        stage = states.get(stage_name, {})
        for action_state in stage.get("actionStates", []):
            latest = action_state.get("latestExecution") or {}
            if action_state["actionName"] != action["name"] or latest.get("status") != "InProgress":
                continue
            execution_id = (stage.get("latestExecution") or {}).get("pipelineExecutionId")
            c = commit(execution_id)
            newer, unknown = newer_than(execution_id, c and c["sha"])
            # what is live behind this approval: with several approval stages, each has its own
            stage_live = _live(definition, action_executions, commit, stage_name)
            included, included_unknown = (
                _included(merges, stage_live and stage_live["sha"], c, newer[0]["sha"] if newer else c["sha"])
                if c
                else ([], True)
            )
            since = latest.get("lastStatusChange")
            minutes = action.get("timeoutInMinutes") or DEFAULT_APPROVAL_MINUTES
            queued = []
            for queued_id in _inbound(stage):
                qc = commit(queued_id)
                if qc and qc["sha"] != (c and c["sha"]):
                    queued.append(
                        {
                            **qc,
                            "execution": queued_id,
                            "plans": _plans(action_executions, queued_id),
                            "briefs": _briefs(action_executions, queued_id),
                        }
                    )
            waiting.append(
                {
                    # runs of other commits held at this stage's entrance: next in line once
                    # this approval is answered (SUPERSEDED mode keeps only the newest)
                    "queued": queued,
                    "plans": _plans(action_executions, execution_id),
                    # advice only: Claude's reading of each plan, when the pipeline asks for one
                    "briefs": _briefs(action_executions, execution_id),
                    "stage": stage_name,
                    "action": action["name"],
                    "execution": execution_id,
                    "commit": c,
                    "newer": newer,
                    "newerUnknown": unknown,
                    # the release: every commit approving would make live, newest first
                    "included": included,
                    "includedUnknown": included_unknown,
                    "live": stage_live,
                    "since": _iso(since),
                    "expires": _iso(since + timedelta(minutes=minutes)) if since else None,
                }
            )

    stages = []
    for declared in definition["stages"]:
        stage = states.get(declared["name"], {})
        latest = stage.get("latestExecution") or {}
        transition = stage.get("inboundTransitionState") or {}
        closed = transition.get("enabled") is False
        stages.append(
            {
                "name": declared["name"],
                "status": latest.get("status"),
                "commit": commit(latest.get("pipelineExecutionId")),
                "closed": closed,
                "closedReason": transition.get("disabledReason") if closed else None,
                # held before this stage: behind a closed transition, or behind a busy stage
                "queued": [c for c in (commit(i) for i in _inbound(stage)) if c],
                "failedActions": [
                    {
                        "name": a["actionName"],
                        "url": (a.get("latestExecution") or {}).get("externalExecutionUrl"),
                    }
                    for a in stage.get("actionStates", [])
                    if (a.get("latestExecution") or {}).get("status") == "Failed"
                ],
            }
        )

    return {
        "name": definition["name"],
        "repo": repo,
        "mode": definition.get("executionMode", "SUPERSEDED"),
        "status": _headline(waiting, stages),
        "waiting": waiting,
        "live": live,
        "stages": stages,
        "history": _history(
            executions, repo, merges, live, {i["sha"] for w in waiting for i in w["included"]}
        ),
        # pushes that change only filtered paths start no run, so they are missing from lists
        "pathFilters": _path_filtered(definition),
    }


def _merges(executions: Sequence[Mapping], repo: str | None) -> list[tuple[dict, Mapping]]:
    """Every listed commit once, oldest merge first, with its newest run.

    A commit's first run is its push, so ordering by it follows the branch's history even when the
    commit runs again later (the pipeline restarting itself after an update, a retry).
    """
    first: dict[str, datetime] = {}
    newest: dict[str, tuple[dict, Mapping]] = {}
    for execution in executions:  # newest first
        c = commit_of(execution, repo)
        if c is None:
            continue
        newest.setdefault(c["sha"], (c, execution))
        started = execution["startTime"]
        first[c["sha"]] = min(first.get(c["sha"], started), started)
    return [newest[sha] for sha in sorted(newest, key=first.__getitem__)]


def _included(
    merges: Sequence[tuple[dict, Mapping]], live_sha: str | None, waiting: dict, newest_sha: str
) -> tuple[list[dict], bool]:
    """What approving makes live: every commit after the live one, up to the newest, newest first.

    The branch is cumulative, so the newest commit contains every commit merged before it: closing
    an older run never drops its code, and rejecting a run does not keep its code out. The flag is
    "cannot tell": the list then starts at the waiting commit, and there may be more before it.
    """
    order = [c["sha"] for c, _ in merges]
    if waiting["sha"] not in order:
        return [{**waiting, "status": None, "role": "waiting"}], True
    at = order.index(waiting["sha"])
    end = max(at, order.index(newest_sha) if newest_sha in order else at)
    if live_sha in order and order.index(live_sha) < at:
        start, unknown = order.index(live_sha) + 1, False
    else:
        # live is the waiting commit itself (a re-run), or unknown, unlisted, or newer (a rollback)
        start, unknown = at, live_sha != waiting["sha"]
    rows = []
    for i in range(end, start - 1, -1):
        c, run = merges[i]
        role = "waiting" if i == at else "newest" if i == end else "included"
        rows.append({**c, "status": run["status"], "role": role})
    return rows, unknown


def _path_filtered(definition: Mapping) -> bool:
    for trigger in definition.get("triggers") or []:
        for push in (trigger.get("gitConfiguration") or {}).get("push") or []:
            if push.get("filePaths"):
                return True
    return False


def _plans(action_executions: Sequence[Mapping], execution_id: str | None) -> list[str]:
    """What each Terraform plan of this run would change, from its TF_PLAN_SUMMARY variable."""
    found = []
    for a in action_executions:
        if a.get("pipelineExecutionId") != execution_id:
            continue
        summary = ((a.get("output") or {}).get("outputVariables") or {}).get("TF_PLAN_SUMMARY")
        if isinstance(summary, str) and summary:
            found.append((a.get("actionName", ""), summary[:300]))
    return [summary for _, summary in sorted(found)]


_RISKS = ("low", "medium", "high")


def _text(value: object, limit: int) -> str:
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def _texts(value: object, count: int, limit: int) -> list[str]:
    items = value if isinstance(value, list) else []
    return [t for t in (_text(v, limit) for v in items[:count]) if t]


def _briefs(action_executions: Sequence[Mapping], execution_id: str | None) -> list[dict]:
    """The approval brief of each Terraform plan of this run, from its TF_PLAN_BRIEF variable.

    The variable is JSON written by the pipeline's Brief step (Claude on Bedrock, advice only).
    It is read as untrusted text: only known fields, each cut to length, risk from a fixed set.
    """
    found = []
    for a in action_executions:
        if a.get("pipelineExecutionId") != execution_id:
            continue
        raw = ((a.get("output") or {}).get("outputVariables") or {}).get("TF_PLAN_BRIEF")
        try:
            brief = json.loads(raw) if isinstance(raw, str) else None
        except ValueError:
            brief = None
        if not isinstance(brief, dict):
            continue
        found.append(
            (
                a.get("actionName", ""),
                {
                    "root": _text(brief.get("root"), 80),
                    "ok": brief.get("status") == "ok",
                    "risk": brief.get("risk") if brief.get("risk") in _RISKS else None,
                    "plan": _text(brief.get("plan"), 12),
                    "headline": _text(brief.get("headline"), 160),
                    "summary": _text(brief.get("summary"), 800),
                    "blastRadius": _text(brief.get("blast_radius"), 500),
                    "irreversible": _texts(brief.get("irreversible"), 5, 250),
                    "rollback": _text(brief.get("rollback"), 500),
                    "watch": _texts(brief.get("watch"), 3, 250),
                    # what the pipeline's fixed rules found, with or without Claude's reading
                    "reasons": _texts(brief.get("reasons"), 5, 350),
                    "omitted": brief["omitted"] if isinstance(brief.get("omitted"), int) else 0,
                    "unavailable": _text(brief.get("reason"), 250),
                    "model": _text(brief.get("model"), 80),
                },
            )
        )
    return [brief for _, brief in sorted(found, key=lambda item: item[0])]


def _headline(waiting: Sequence, stages: Sequence[Mapping]) -> str:
    if waiting:
        return "waiting"
    statuses = {s["status"] for s in stages}
    if "Failed" in statuses:
        return "failed"
    if "InProgress" in statuses:
        return "running"
    return "ok" if "Succeeded" in statuses else "unknown"


def _live(
    definition: Mapping, action_executions: Sequence[Mapping], commit, stage: str | None = None
) -> dict | None:
    """The commit whose deploy most recently succeeded: not merely the latest execution.

    A deploy is any action that runs after an approval in the approval's stage. With ``stage``,
    only deploys behind that stage's approval count.
    """
    after_approval: set[tuple[str, str]] = set()
    for stage_name, approval in approval_actions(definition):
        if stage is not None and stage_name != stage:
            continue
        (declared,) = [s for s in definition["stages"] if s["name"] == stage_name]
        after_approval |= {
            (stage_name, a["name"])
            for a in declared["actions"]
            if a.get("runOrder", 1) > approval.get("runOrder", 1)
        }
    done = [
        a
        for a in action_executions
        if (a["stageName"], a["actionName"]) in after_approval and a["status"] == "Succeeded"
    ]
    if not done:
        return None
    last = max(done, key=lambda a: a["lastUpdateTime"])
    c = commit(last["pipelineExecutionId"])
    return c and {**c, "at": _iso(last["lastUpdateTime"])}


def _history(
    executions: Sequence[Mapping],
    repo: str | None,
    merges: Sequence[tuple[dict, Mapping]],
    live: dict | None,
    pending: set[str],
) -> list[dict]:
    """Executions grouped by commit, newest first: self-updates restart the same commit.

    ``deployed`` says where the commit's code is, whatever its own runs did: a superseded commit
    is live once a later commit deploys, because the later commit contains it.
    """
    order = [c["sha"] for c, _ in merges]
    live_at = order.index(live["sha"]) if live and live["sha"] in order else None

    def deployed(sha: str) -> str | None:
        if live and sha == live["sha"]:
            return "live"
        if live_at is not None and order.index(sha) < live_at:
            return "in-live"
        return "waiting" if sha in pending else None

    rows: dict[str, dict] = {}
    for execution in executions:
        c = commit_of(execution, repo)
        if c is None:
            continue
        row = rows.setdefault(c["sha"], {"commit": c, "deployed": deployed(c["sha"]), "runs": []})
        trigger = execution.get("trigger") or {}
        row["runs"].append(
            {
                "id": execution["pipelineExecutionId"],
                "status": execution["status"],
                "started": _iso(execution.get("startTime")),
                # the pipeline updating itself starts it again under the CloudFormation role
                "restarted": trigger.get("triggerType") == "StartPipelineExecution"
                and "cfn-exec-role" in trigger.get("triggerDetail", ""),
            }
        )
    return list(rows.values())
