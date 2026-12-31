"""Turns CodePipeline API responses into what the console shows. Pure functions, no AWS calls.

Every output dict is built field by field. The waiting approval's token is in the state response
and must never leave this module.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from statistics import median

#: CodePipeline's own timeout for an approval that sets none.
DEFAULT_APPROVAL_MINUTES = 7 * 24 * 60

#: The stage whose approval updates the pipeline itself. It puts no commit live.
UPDATE_STAGE = "UpdatePipeline"
#: The action that says what such an update would change.
COMPARE_ACTION = "Compare-pipeline"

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
    one_branch = _one_branch(definition)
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
            updates_pipeline = stage_name == UPDATE_STAGE
            stage_live = _live(
                definition, action_executions, commit, None if updates_pipeline else stage_name
            )
            release = (
                _release(merges, listed, stage_live, c, execution_id, newer, one_branch)
                if c
                else {"included": [], "includedUnknown": True, "latest": None, "rollback": [], "reruns": []}
            )
            first_id = next_in_line(stage, listed)
            first = commit(first_id)
            plans = _plans(action_executions, execution_id, updates_pipeline)
            briefs = _briefs(action_executions, execution_id)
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
                            "plans": _plans(action_executions, queued_id, updates_pipeline),
                            "briefs": _briefs(action_executions, queued_id),
                        }
                    )
            waiting.append(
                {
                    # runs of other commits held at this stage's entrance: next in line once
                    # this approval is answered (SUPERSEDED mode keeps only the newest)
                    "queued": queued,
                    # the run that reaches the approval once this one is answered
                    "next": first and {**first, "execution": first_id},
                    "plans": plans,
                    # advice only: Claude's reading of each plan, when the pipeline asks for one
                    "briefs": briefs,
                    # approvals with the same key may be answered together; None is always answered alone
                    "groupKey": _group_key(stage_name, action, c, release, plans, briefs, bool(newer or unknown or first)),
                    "stage": stage_name,
                    "action": action["name"],
                    "updatesPipeline": updates_pipeline,
                    "execution": execution_id,
                    "commit": c,
                    "newer": newer,
                    "newerUnknown": unknown,
                    # the release: every commit approving would make live, newest first
                    **release,
                    "latestState": _latest_state(release["latest"], first, queued),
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

    # the history marks what is live where it ends up: behind the last approval
    approvals = approval_actions(definition)
    final_live = _live(definition, action_executions, commit, approvals[-1][0]) if approvals else None
    return {
        "name": definition["name"],
        "repo": repo,
        "mode": definition.get("executionMode", "SUPERSEDED"),
        "status": _headline(waiting, stages),
        "waiting": waiting,
        "live": live,
        "expected": _expected(definition, executions, action_executions, waiting, repo),
        "stages": stages,
        "history": _history(executions, repo, merges, listed, final_live, _pending(waiting)),
        # pushes that change only filtered paths start no run, so they are missing from lists
        "pathFilters": _path_filtered(definition),
    }


#: Fewer earlier runs than this say nothing about the next one.
MIN_SAMPLES = 3


def _expected(
    definition: Mapping, executions: Sequence[Mapping], action_executions: Sequence[Mapping],
    waiting: Sequence[dict], repo: str | None,
) -> dict | None:
    """When the newest run should reach its first approval: its start plus what earlier runs took.

    A guess from the runs listed, so it is None whenever something else decides the time: an approval
    already waiting (the run is held behind it), a run that is past its first approval, or fewer than
    ``MIN_SAMPLES`` earlier runs that got there. The approval of a pipeline update is not counted: a
    run usually passes it by.
    """
    approvals = [(stage, action["name"]) for stage, action in approval_actions(definition) if stage != UPDATE_STAGE]
    if waiting or not approvals or not executions or executions[0].get("status") != "InProgress":
        return None
    newest, started = executions[0], {e["pipelineExecutionId"]: e.get("startTime") for e in executions}
    reached: dict[str, datetime] = {}
    for a in action_executions:
        if (a["stageName"], a["actionName"]) == approvals[0] and a.get("startTime"):
            run = a["pipelineExecutionId"]
            reached[run] = min(a["startTime"], reached.get(run, a["startTime"]))
    if newest["pipelineExecutionId"] in reached or not newest.get("startTime"):
        return None
    took = [(at - started[run]).total_seconds() for run, at in reached.items() if started.get(run)]
    if len(took) < MIN_SAMPLES:
        return None
    return {
        "at": _iso(newest["startTime"] + timedelta(seconds=median(took))),
        "stage": approvals[0][0],
        "commit": commit_of(newest, repo),
        "samples": len(took),
    }


_NO_CHANGES = re.compile(r"^[^:]+: no changes \(plan [0-9a-f]+\)$")


def _group_key(
    stage: str, action: Mapping, commit: dict | None, release: dict, plans: Sequence[str],
    briefs: Sequence[dict], others: bool,
) -> str | None:
    """What this approval shares with the same change waiting in other pipelines, or None.

    Only a deploy that ships exactly one commit, whose place is known, with nothing newer behind it,
    can be grouped. Whatever deserves its own look keeps its own card: a change to a pipeline, a
    rollback, a second PR in the same deploy, a run started by hand, and any Terraform plan that is
    missing or changes something. The key is the stage and the commit's title without its PR number,
    so it says that the titles match, not that the contents do.
    """
    if commit is None or stage == UPDATE_STAGE or others or release["includedUnknown"]:
        return None
    if release["rollback"] or release["reruns"] or len(release["included"]) != 1:
        return None
    if release["included"][0].get("alreadyLive"):
        return None
    expects_plan = "TF_PLAN_SUMMARY" in json.dumps(action.get("configuration") or {})
    if (expects_plan and not plans) or not all(_NO_CHANGES.match(p) for p in plans):
        return None
    if any(b["risk"] in ("medium", "high") for b in briefs):
        return None
    title = _SQUASH_PR.sub("", commit["title"]).strip()
    return f"{stage}: {title}" if title else None


#: runs that may be of any older commit: started by hand (with or without a source override), by a
#: rollback, or by the pipeline restarting itself
_RERUNS = {"StartPipelineExecution", "ManualRollback", "AutomatedRollback"}


def _pushed(execution: Mapping) -> bool:
    """Whether a run started when its commit arrived on the branch, so its start time places it."""
    trigger = (execution.get("trigger") or {}).get("triggerType")
    return execution.get("executionType") != "ROLLBACK" and trigger not in _RERUNS


def _merges(executions: Sequence[Mapping], repo: str | None) -> list[dict]:
    """Every listed commit once, in the order it reached the branch, oldest first.

    A commit's first listed run is normally its push, so ordering by it follows the branch's history
    even when the commit runs again later (a restart, a retry). When that first run was started by
    hand or by a rollback, it may be of any older commit: the commit's place is unknown
    (``known`` is False) and it is never counted as a later merge. Equal start times keep the order
    the runs were listed in.
    """
    runs: dict[str, tuple[dict, list]] = {}
    for seq, execution in enumerate(reversed(executions)):  # listed newest first
        c = commit_of(execution, repo)
        started = execution.get("startTime")
        if c is not None and started is not None:
            runs.setdefault(c["sha"], (c, []))[1].append(((started, seq), execution))
    merges = []
    for c, items in runs.values():
        first_at, first = min(items, key=lambda item: item[0])
        merges.append({"commit": c, "run": max(items, key=lambda item: item[0])[1], "first": first_at,
                       "known": _pushed(first)})
    return sorted(merges, key=lambda m: m["first"])


def _one_branch(definition: Mapping) -> bool:
    """Whether every run is of one branch's pushes, so that a later commit contains the earlier ones.

    Pull-request triggers, tag triggers and several or patterned branches break that.
    """
    for trigger in definition.get("triggers") or []:
        git = trigger.get("gitConfiguration") or {}
        if git.get("pullRequest"):
            return False
        for push in git.get("push") or []:
            branches = (push.get("branches") or {}).get("includes") or []
            if push.get("tags") or len(branches) > 1 or any(ch in b for b in branches for ch in "*?[{"):
                return False
    return True


def _release(
    merges: Sequence[dict],
    listed: Mapping[str, Mapping],
    live: dict | None,
    waiting: dict,
    execution_id: str | None,
    newer: Sequence[dict],
    one_branch: bool,
) -> dict:
    """What approving makes live: every commit after the live one, up to the newest, newest first.

    The branch is cumulative, so the newest commit contains every commit merged before it: closing
    an older run never drops its code, and rejecting a run does not keep its code out.

    * ``latest``: the newest commit merged after the waiting one, the only one "deploy all" deploys.
      Runs of older commits started since (a rollback, a run started by hand) are ``reruns``.
    * ``rollback``: when what is live is newer than the waiting commit, the commits that approving
      it takes off live.
    * ``includedUnknown``: the list starts at the waiting commit and may miss commits before it,
      because the live commit (or the waiting one) cannot be placed among the listed runs.
    """
    row = {**waiting, "status": "InProgress", "role": "waiting"}  # the waiting run's own status
    result = {"included": [row], "includedUnknown": True, "latest": None, "rollback": [], "reruns": []}
    position = {m["commit"]["sha"]: i for i, m in enumerate(merges)}

    def placed(sha: str) -> int | None:
        i = position.get(sha)
        return i if i is not None and merges[i]["known"] else None

    def entry(i: int, role: str) -> dict:
        return {**merges[i]["commit"], "status": merges[i]["run"]["status"], "role": role}

    at = placed(waiting["sha"])
    if not one_branch or execution_id not in listed or at is None:
        return result
    result["reruns"] = [n for n in newer if (i := placed(n["sha"])) is None or i < at]
    live_at = placed(live["sha"]) if live and live.get("execution") in listed else None
    if live_at is not None and live_at > at:
        result["includedUnknown"] = False
        result["rollback"] = [entry(i, "live") for i in range(live_at, at, -1) if merges[i]["known"]]
        return result
    if live_at == at:  # a run of the live commit itself: nothing new up to it
        row["alreadyLive"] = True
    later = [i for i in range(at + 1, len(merges)) if merges[i]["known"]]
    end = later[-1] if later else at
    start = at if live_at is None or live_at == at else live_at + 1
    rows = [
        row if i == at else entry(i, "newest" if i == end else "included")
        for i in range(end, start - 1, -1)
        if i == at or merges[i]["known"]
    ]
    result.update(included=rows, includedUnknown=live_at is None, latest=rows[0] if end != at else None)
    return result


def _latest_state(latest: dict | None, first: dict | None, queued: Sequence[dict]) -> str | None:
    """Where the newest commit's run is: ``next`` at the stage entrance (first in line), ``queued``
    behind another run, ``running`` (still in its checks) or ``stopped`` (failed, stopped)."""
    if latest is None:
        return None
    if first and first["sha"] == latest["sha"]:
        return "next"
    if any(q["sha"] == latest["sha"] for q in queued):
        return "queued"
    return "running" if latest["status"] == "InProgress" else "stopped"


def _pending(waiting: Sequence[dict]) -> set[str]:
    """Commits whose code a waiting approval would deploy: all of the release while its newest run
    can still reach the approval, otherwise only the waiting commit and those before it."""
    found = set()
    for w in waiting:
        alive = w["latestState"] in ("next", "queued", "running")
        below = False
        for row in w["included"]:
            below = below or row["role"] == "waiting"
            if (alive or below) and not row.get("alreadyLive"):
                found.add(row["sha"])
    return found


def next_in_line(stage_state: Mapping, listed: Mapping[str, Mapping]) -> str | None:
    """The run that enters a stage when it frees up: with several held (QUEUED mode), the first in."""
    ids = _inbound(stage_state)
    late = datetime.max.replace(tzinfo=UTC)
    return min(ids, key=lambda i: ((listed.get(i) or {}).get("startTime") or late, ids.index(i)), default=None)


def latest_after(definition: Mapping, executions: Sequence[Mapping], sha: str, execution_id: str) -> dict | None:
    """The newest commit merged after the one waiting in ``execution_id``: what "deploy all" deploys.

    None when there is none, or when the listed runs cannot place the waiting commit.
    """
    merges = _merges(executions, repo_of(definition))
    listed = {e["pipelineExecutionId"]: e for e in executions}
    return _release(merges, listed, None, {"sha": sha}, execution_id, [], _one_branch(definition))["latest"]


def _path_filtered(definition: Mapping) -> bool:
    for trigger in definition.get("triggers") or []:
        for push in (trigger.get("gitConfiguration") or {}).get("push") or []:
            if push.get("filePaths"):
                return True
    return False


def _plans(
    action_executions: Sequence[Mapping], execution_id: str | None, updates_pipeline: bool = False
) -> list[str]:
    """What each Terraform plan of this run would change, from its TF_PLAN_SUMMARY variable; for
    the approval of a pipeline update, what that update would change (Compare-pipeline's)."""
    found = []
    for a in action_executions:
        if a.get("pipelineExecutionId") != execution_id:
            continue
        if (a.get("actionName") == COMPARE_ACTION) != updates_pipeline:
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
    only deploys behind that stage's approval count. An update of the pipeline itself never does.
    """
    after_approval: set[tuple[str, str]] = set()
    for stage_name, approval in approval_actions(definition):
        if stage_name == stage or (stage is None and stage_name != UPDATE_STAGE):
            after_approval |= _behind(definition, stage_name, approval)
    done = [
        a
        for a in action_executions
        if (a["stageName"], a["actionName"]) in after_approval and a["status"] == "Succeeded"
    ]
    if not done:
        return None
    last = max(done, key=lambda a: a["lastUpdateTime"])
    c = commit(last["pipelineExecutionId"])
    return c and {**c, "at": _iso(last["lastUpdateTime"]), "execution": last["pipelineExecutionId"]}


def _behind(definition: Mapping, stage_name: str, approval: Mapping) -> set[tuple[str, str]]:
    """The actions an approval releases: those after it in its stage or, when the approval ends its
    stage, every action of the stages after it, up to the next approval."""
    stages = definition["stages"]
    i = next(k for k, s in enumerate(stages) if s["name"] == stage_name)
    found = {
        (stage_name, a["name"])
        for a in stages[i]["actions"]
        if a.get("runOrder", 1) > approval.get("runOrder", 1)
    }
    if found:
        return found
    for later in stages[i + 1 :]:
        if any(a["actionTypeId"]["category"] == "Approval" for a in later["actions"]):
            break
        found |= {(later["name"], a["name"]) for a in later["actions"]}
    return found


def _history(
    executions: Sequence[Mapping],
    repo: str | None,
    merges: Sequence[dict],
    listed: Mapping[str, Mapping],
    live: dict | None,
    pending: set[str],
) -> list[dict]:
    """Executions grouped by commit, newest first: self-updates restart the same commit.

    ``deployed`` says where the commit's code is, whatever its own runs did: a superseded commit
    is live once a later commit deploys, because the later commit contains it. ``live`` is what
    the last approval stage deployed; a commit a waiting approval would deploy says so first.
    """
    position = {m["commit"]["sha"]: i for i, m in enumerate(merges) if m["known"]}
    live_at = position.get(live["sha"]) if live and live.get("execution") in listed else None

    def deployed(sha: str) -> str | None:
        if sha in pending:
            return "waiting"
        if live and sha == live["sha"]:
            return "live"
        if live_at is not None and position.get(sha, live_at) < live_at:
            return "in-live"
        return None

    rows: dict[str, dict] = {}
    for execution in executions:
        c = commit_of(execution, repo)
        if c is None:
            continue
        row = rows.setdefault(
            c["sha"],
            {
                "commit": c,
                "deployed": deployed(c["sha"]),
                "liveIn": live["short"] if live else None,
                "runs": [],
            },
        )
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
