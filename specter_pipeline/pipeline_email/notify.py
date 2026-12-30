"""Turn CodePipeline events into readable emails on the pipeline's notification topic.

EventBridge sends this function two kinds of event for one pipeline:

* an execution that ended FAILED (a failed action, or an approval that was rejected or expired)
* an approval action that STARTED, i.e. a deploy waiting for someone to approve it

Each becomes one plain-text message, with a short subject, published to the SNS topic that the
pipeline's ``notification_emails`` are subscribed to. Every message says which pipeline, which
stage, what happened, which commit (SHA and message), when (in ``TIME_ZONE``, America/New_York by
default) and where to look (``CONSOLE_URL``, or the AWS console without it).

It replaces the CodeStar notification rule, whose emails are raw JSON. Nothing here carries the
approval token: approving still needs the console or ``aws codepipeline put-approval-result``.

Only the Python standard library and boto3 (in the Lambda runtime).
"""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.parse
from datetime import UTC, datetime, timedelta
from typing import Any

import boto3

LOG = logging.getLogger()
LOG.setLevel(logging.INFO)

SHA = re.compile(r"[0-9a-f]{40}")
#: SNS refuses a subject over 100 characters, or with anything but printable ASCII.
MAX_SUBJECT = 100
#: The variable each Terraform Plan-<root> action exports (see ``terraform.PLAN_SUMMARY_VAR``).
PLAN_SUMMARY_VAR = "TF_PLAN_SUMMARY"
#: The stage that updates the pipeline itself, and the action that says what would change.
UPDATE_STAGE, COMPARE_ACTION = "UpdatePipeline", "Compare-pipeline"

_clients: dict[str, Any] = {}


def _client(name: str) -> Any:
    if name not in _clients:
        _clients[name] = boto3.client(name)
    return _clients[name]


# --- time -------------------------------------------------------------------------------------


def _us_eastern(moment: datetime) -> tuple[datetime, str]:
    """America/New_York without a time zone database: EDT from the second Sunday of March,
    2 AM local, to the first Sunday of November, 2 AM local (the US rule since 2007)."""
    year = moment.year

    def nth_sunday(month: int, n: int) -> datetime:
        first = datetime(year, month, 1, tzinfo=UTC)
        return first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (n - 1))

    dst_start = nth_sunday(3, 2) + timedelta(hours=7)  # 2 AM EST is 07:00 UTC
    dst_end = nth_sunday(11, 1) + timedelta(hours=6)  # 2 AM EDT is 06:00 UTC
    if dst_start <= moment < dst_end:
        return moment + timedelta(hours=-4), "EDT"
    return moment + timedelta(hours=-5), "EST"


def local_time(iso: str | None, zone: str | None = None) -> str:
    """'Fri Dec 4, 2026 9:46 AM EST' for an ISO-8601 UTC time (EventBridge's ``time``)."""
    zone = zone or os.environ.get("TIME_ZONE") or "America/New_York"
    try:
        moment = datetime.fromisoformat(iso or "").astimezone(UTC)
    except ValueError:
        moment = datetime.now(UTC)
    label: str
    try:
        from zoneinfo import ZoneInfo

        local = moment.astimezone(ZoneInfo(zone))
        label = local.tzname() or zone
    except (ImportError, KeyError, OSError, ValueError):  # no tz database in the image
        if zone == "America/New_York":
            local, label = _us_eastern(moment)
        else:
            local, label = moment, "UTC"
    hour = local.hour % 12 or 12
    return (
        f"{local:%a %b} {local.day}, {local.year} {hour}:{local:%M} "
        f"{'AM' if local.hour < 12 else 'PM'} {label}"
    )


# --- CodePipeline -----------------------------------------------------------------------------


def execution(pipeline: str, execution_id: str) -> dict:
    return _client("codepipeline").get_pipeline_execution(
        pipelineName=pipeline, pipelineExecutionId=execution_id
    )["pipelineExecution"]


def action_executions(pipeline: str, execution_id: str) -> list[dict]:
    paginator = _client("codepipeline").get_paginator("list_action_executions")
    found: list[dict] = []
    for page in paginator.paginate(
        pipelineName=pipeline, filter={"pipelineExecutionId": execution_id}
    ):
        found.extend(page.get("actionExecutionDetails", []))
    return found


def commit_of(run: dict) -> tuple[str | None, str | None]:
    """The commit SHA and the first line of its message, from the source revision."""
    for revision in run.get("artifactRevisions", []):
        sha = revision.get("revisionId") or ""
        if not SHA.fullmatch(sha):
            continue
        summary = revision.get("revisionSummary") or ""
        # CodeConnections: {"ProviderType": "GitHub", "CommitMessage": "..."}
        try:
            parsed = json.loads(summary)
            if isinstance(parsed, dict):
                summary = parsed.get("CommitMessage") or ""
        except ValueError:
            pass
        message = summary.strip().splitlines()[0].strip() if summary.strip() else None
        return sha, message
    return None, None


def failure(actions: list[dict]) -> tuple[str | None, str]:
    """The stage that failed, and which action and why. ListActionExecutions is newest first,
    so the first failed action is the one that stopped the run."""
    for action in actions:
        if action.get("status") != "Failed":
            continue
        stage = action.get("stageName")
        name = action.get("actionName", "an action")
        if action.get("input", {}).get("actionTypeId", {}).get("category") == "Approval":
            return stage, f"{name}: the approval was rejected or expired"
        result = action.get("output", {}).get("executionResult", {})
        message = (result.get("errorDetails") or {}).get("message") or result.get(
            "externalExecutionSummary"
        )
        # An action that runs several gates: CodeBuild quotes the command that names the failed one.
        gate = re.search(r"FAILED_GATE=([A-Za-z0-9_-]+)", message or "")
        if gate:
            message = f"{gate[1]} failed"
        return stage, f"{name} failed" + (f": {message}" if message else "")
    return None, "The run failed (no failed action was recorded)"


def plan_summaries(actions: list[dict], prefix: str = "Plan-") -> list[str]:
    """One line per Terraform root (or, by its name, of another action), as the approval shows it."""
    lines = []
    for action in sorted(actions, key=lambda a: a.get("actionName", "")):
        if not action.get("actionName", "").startswith(prefix):
            continue
        summary = action.get("output", {}).get("outputVariables", {}).get(PLAN_SUMMARY_VAR)
        if summary:
            lines.append(summary)
    return lines


def console_link(region: str, pipeline: str, execution_id: str) -> str:
    console = os.environ.get("CONSOLE_URL", "").rstrip("/")
    if console:
        return f"{console}/#pipeline/{urllib.parse.quote(pipeline)}"
    return (
        f"https://{region}.console.aws.amazon.com/codesuite/codepipeline/pipelines/"
        f"{urllib.parse.quote(pipeline)}/executions/{execution_id}/timeline?region={region}"
    )


# --- the message ------------------------------------------------------------------------------


def subject_line(text: str) -> str:
    """Printable ASCII on one line, at most 100 characters, as SNS requires."""
    text = text.replace("’", "'").replace("—", "-").replace("–", "-")
    text = "".join(c if 32 <= ord(c) < 127 else " " for c in text)
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= MAX_SUBJECT else text[: MAX_SUBJECT - 3].rstrip() + "..."


def _rows(rows: list[tuple[str, str]]) -> list[str]:
    width = max(len(k) for k, _ in rows) + 2
    out = []
    for key, value in rows:
        first, *rest = value.splitlines() or [""]
        out.append(f"{key + ':':<{width}}{first}")
        out.extend(f"{'':<{width}}{line}" for line in rest)
    return out


def compose(event: dict) -> tuple[str, str] | None:
    """(subject, body) for one event, or None when the event needs no email."""
    detail = event.get("detail", {})
    pipeline = detail.get("pipeline", "")
    execution_id = detail.get("execution-id", "")
    region = event.get("region") or os.environ.get("AWS_REGION", "us-east-1")
    repo = os.environ.get("REPO", "")
    kind = event.get("detail-type")

    if kind == "CodePipeline Pipeline Execution State Change" and detail.get("state") == "FAILED":
        waiting = False
    elif (
        kind == "CodePipeline Action Execution State Change"
        and detail.get("state") == "STARTED"
        and detail.get("type", {}).get("category") == "Approval"
    ):
        waiting = True
    else:
        LOG.info("no email for %s %s", kind, detail.get("state"))
        return None

    sha, message = commit_of(execution(pipeline, execution_id))
    actions = action_executions(pipeline, execution_id)
    short = sha[:7] if sha else "unknown commit"
    when = local_time(event.get("time"))
    link = console_link(region, pipeline, execution_id)

    commit_lines = [short if not message else f"{short}  {message}"]
    if sha and repo:
        commit_lines.append(f"https://github.com/{repo}/commit/{sha}")

    if waiting:
        stage = detail.get("stage", "")
        minutes = int(os.environ.get("APPROVAL_MINUTES") or 0)
        rows = [
            ("Pipeline", pipeline),
            ("Stage", stage),
            ("Result", "Waiting for your approval"),
        ]
        update = stage == UPDATE_STAGE
        plans = plan_summaries(actions, COMPARE_ACTION if update else "Plan-")
        if plans and update:
            rows.append(("Change", "\n".join(plans)))
        elif plans:
            rows.append(("Plan", "\n".join(plans)))
        rows += [("Commit", "\n".join(commit_lines)), ("When", when)]
        if minutes:
            try:
                start = datetime.fromisoformat(event.get("time") or "")
                expires = (start + timedelta(minutes=minutes)).isoformat()
                rows.append(("Expires", local_time(expires)))
            except ValueError:
                pass
        rows.append(("Run", execution_id[:8]))
        what = "Pipeline update needs approval" if update else "Approval needed"
        subject = subject_line(f"[{pipeline}] {what}: {short} {message or ''}")
        body = [
            f"{pipeline} is waiting for approval to "
            + ("update the pipeline itself. The deploy needs its own approval afterwards." if update else "deploy."),
            "",
            *_rows(rows),
            "",
            "Check that this is the commit you expect: a newer one may be waiting behind it.",
            f"Approve or reject: {link}",
        ]
    else:
        stage, why = failure(actions)
        rows = [
            ("Pipeline", pipeline),
            ("Stage", stage or "unknown"),
            ("Result", "FAILED"),
            ("Why", why),
            ("Commit", "\n".join(commit_lines)),
            ("When", when),
            ("Run", execution_id[:8]),
        ]
        subject = subject_line(
            f"[{pipeline}] FAILED" + (f" at {stage}" if stage else "") + f": {short} {message or ''}"
        )
        body = [
            f"{pipeline} failed" + (f" in the {stage} stage." if stage else "."),
            "",
            *_rows(rows),
            "",
            f"Details: {link}",
        ]
    return subject, "\n".join(body) + "\n"


def handler(event: dict, _context: Any = None) -> None:
    composed = compose(event)
    if composed is None:
        return
    subject, body = composed
    _client("sns").publish(TopicArn=os.environ["TOPIC_ARN"], Subject=subject, Message=body)
    LOG.info("sent: %s", subject)
