"""Report pipeline and PR-check results to GitHub as commit statuses.

EventBridge sends this function CodePipeline execution, stage and approval-action state changes
and CodeBuild state changes for the PR-check projects. Each becomes a commit status, so anyone
who can read the repository (a person, a bot, a Claude session without AWS access) sees whether
a deploy or a check passed:

* ``specter/deploy``          the whole pipeline execution for that commit
* ``specter/deploy/<Stage>``  each pipeline stage (Source, Build, Gates, Deploy ...)
* ``specter/<gate>``          each PR check

Every status this function leaves pending ends in success, failure or error:

* Events can arrive out of order. A ``pending`` never replaces a final result of the same run,
  unless the run was retried (RESUMED).
* When an execution ends (also when it is superseded, stopped or cancelled), every stage status
  of that run still pending is resolved from what its actions actually did.
* An older run that ends without finishing does not overwrite the pending status of a newer run
  of the same commit (self-mutation restarts the execution on the same commit).

Each description ends with ``[run <id>]`` (the first 8 characters of the execution or build id):
that tag is how a later event knows which run a status belongs to.

Only the Python standard library and boto3 (in the Lambda runtime).
"""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

import boto3

LOG = logging.getLogger()
LOG.setLevel(logging.INFO)

PREFIX = "specter"
DEPLOY = f"{PREFIX}/deploy"
GITHUB_API = "https://api.github.com"
SHA = re.compile(r"[0-9a-f]{40}")
#: GitHub's limit for a status description.
MAX_DESCRIPTION = 140

PENDING, SUCCESS, FAILURE, ERROR = "pending", "success", "failure", "error"
FINAL = {SUCCESS, FAILURE, ERROR}

#: Pipeline execution states that end a run.
ENDED = {"SUCCEEDED", "FAILED", "CANCELED", "STOPPED", "SUPERSEDED"}
#: Why a run ended without finishing, as the description of what it left unfinished.
UNFINISHED = {
    "SUPERSEDED": "Superseded by a newer run",
    "STOPPED": "Stopped",
    "CANCELED": "Cancelled",
}

_clients: dict[str, Any] = {}
_token: str | None = None


def _client(name: str) -> Any:
    if name not in _clients:
        _clients[name] = boto3.client(name)
    return _clients[name]


# --- GitHub -----------------------------------------------------------------------------------


def _github_token() -> str:
    global _token
    if _token is None:
        value = _client("secretsmanager").get_secret_value(SecretId=os.environ["TOKEN_SECRET"])[
            "SecretString"
        ].strip()
        # A plain token, or JSON with a "token" key.
        if value.startswith("{"):
            value = json.loads(value)["token"]
        _token = value
    return _token


def github(method: str, path: str, body: dict | None = None) -> Any:
    request = urllib.request.Request(
        f"{GITHUB_API}{path}",
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {_github_token()}",
            "User-Agent": "specter-pipeline-status",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:  # nosec B310 (fixed https host)
            return json.loads(response.read() or b"null")
    except urllib.error.HTTPError as e:
        # 4xx will not get better on retry (bad token, no access): log and drop. 5xx: raise, so
        # Lambda's async retry tries again.
        detail = e.read()[:300]
        if 400 <= e.code < 500:
            LOG.error("GitHub %s %s: %s %s", method, path, e.code, detail)
            return None
        raise


def run_tag(run_id: str) -> str:
    return f"[run {run_id[:8]}]"


def describe(text: str, run_id: str) -> str:
    tag = run_tag(run_id)
    room = MAX_DESCRIPTION - len(tag) - 1
    text = " ".join(text.split())
    if len(text) > room:
        text = text[: room - 1] + "…"
    return f"{text} {tag}"


class Commit:
    """One commit's statuses: read once, then written through the guards."""

    def __init__(self, repo: str, sha: str) -> None:
        self.repo, self.sha = repo, sha
        self._latest: dict[str, dict] | None = None

    def latest(self) -> dict[str, dict]:
        """The newest status of each context (GitHub lists newest first)."""
        if self._latest is None:
            found: dict[str, dict] = {}
            statuses = github("GET", f"/repos/{self.repo}/commits/{self.sha}/statuses?per_page=100")
            for status in statuses or []:
                found.setdefault(status["context"], status)
            self._latest = found
        return self._latest

    def post(
        self,
        context: str,
        state: str,
        description: str,
        url: str,
        run_id: str,
        *,
        resumed: bool = False,
    ) -> bool:
        current = self.latest().get(context)
        if current is not None:
            same_run = run_tag(run_id) in (current.get("description") or "")
            if same_run and current["state"] == state and current.get("description") == describe(
                description, run_id
            ):
                return False  # already says this
            if same_run and current["state"] in FINAL and state == PENDING and not resumed:
                LOG.info("%s: keep final %s over a late pending", context, current["state"])
                return False
            if not same_run and current["state"] == PENDING and state == ERROR:
                LOG.info("%s: an older run ended; keep the newer run's pending", context)
                return False
        body = {
            "state": state,
            "context": context,
            "description": describe(description, run_id),
            "target_url": url,
        }
        if github("POST", f"/repos/{self.repo}/statuses/{self.sha}", body) is None:
            return False
        self.latest()[context] = body
        return True


# --- CodePipeline -----------------------------------------------------------------------------


def pipeline_link(region: str, pipeline: str, execution_id: str) -> str:
    console = os.environ.get("CONSOLE_URL", "").rstrip("/")
    if console:
        return f"{console}/#pipeline/{urllib.parse.quote(pipeline)}"
    return (
        f"https://{region}.console.aws.amazon.com/codesuite/codepipeline/pipelines/"
        f"{urllib.parse.quote(pipeline)}/executions/{execution_id}/timeline?region={region}"
    )


def execution(pipeline: str, execution_id: str) -> dict:
    return _client("codepipeline").get_pipeline_execution(
        pipelineName=pipeline, pipelineExecutionId=execution_id
    )["pipelineExecution"]


def commit_of(run: dict) -> str | None:
    for revision in run.get("artifactRevisions", []):
        if SHA.fullmatch(revision.get("revisionId") or ""):
            return revision["revisionId"]
    return None


def action_executions(pipeline: str, execution_id: str) -> list[dict]:
    paginator = _client("codepipeline").get_paginator("list_action_executions")
    found: list[dict] = []
    for page in paginator.paginate(
        pipelineName=pipeline, filter={"pipelineExecutionId": execution_id}
    ):
        found.extend(page.get("actionExecutionDetails", []))
    return found


def failure_summary(actions: list[dict], stage: str | None = None) -> str:
    """Which action failed, and its message if CodePipeline kept one."""
    for action in actions:
        if action.get("status") != "Failed" or (stage and action.get("stageName") != stage):
            continue
        name = action.get("actionName", "an action")
        provider = action.get("input", {}).get("actionTypeId", {}).get("category")
        if provider == "Approval":
            return f"{name}: approval rejected or expired"
        result = action.get("output", {}).get("executionResult", {})
        message = (result.get("errorDetails") or {}).get("message") or result.get(
            "externalExecutionSummary"
        )
        return f"{name} failed" + (f": {message}" if message else "")
    return "Failed"


def stage_outcome(actions: list[dict], stage: str, run_state: str) -> tuple[str, str]:
    """A stage's final result, from its actions, once the run has ended."""
    mine = [a for a in actions if a.get("stageName") == stage]
    if any(a.get("status") == "Failed" for a in mine):
        return FAILURE, failure_summary(mine)
    if run_state == "SUCCEEDED" or (mine and all(a.get("status") == "Succeeded" for a in mine)):
        return SUCCESS, "Succeeded"
    return ERROR, f"Did not finish: {UNFINISHED.get(run_state, run_state.lower()).lower()}"


def on_pipeline(event: dict) -> None:
    detail, kind = event["detail"], event["detail-type"]
    pipeline, execution_id, state = detail["pipeline"], detail["execution-id"], detail["state"]
    run = execution(pipeline, execution_id)
    sha = commit_of(run)
    if sha is None:
        LOG.warning("%s %s: no commit revision, nothing to report", pipeline, execution_id)
        return
    commit = Commit(os.environ["REPO"], sha)
    url = pipeline_link(event["region"], pipeline, execution_id)
    resumed = state == "RESUMED"

    if kind == "CodePipeline Action Execution State Change":
        # Only approvals are routed here: say what the Deploy stage is waiting for.
        stage, action = detail["stage"], detail["action"]
        if state == "STARTED":
            commit.post(f"{DEPLOY}/{stage}", PENDING, f"Waiting for approval ({action})", url, execution_id)
        elif state == "SUCCEEDED":
            commit.post(f"{DEPLOY}/{stage}", PENDING, "Approved, deploying", url, execution_id)
        return  # a rejection fails the stage, which reports it

    if kind == "CodePipeline Stage Execution State Change":
        context = f"{DEPLOY}/{detail['stage']}"
        if state in ("STARTED", "RESUMED", "STOPPING"):
            text = {"STARTED": "Running", "RESUMED": "Retrying", "STOPPING": "Stopping"}[state]
            commit.post(context, PENDING, text, url, execution_id, resumed=resumed)
        elif state == "SUCCEEDED":
            commit.post(context, SUCCESS, "Succeeded", url, execution_id)
        elif state == "FAILED":
            summary = failure_summary(action_executions(pipeline, execution_id), detail["stage"])
            commit.post(context, FAILURE, summary, url, execution_id)
        else:  # CANCELED, STOPPED
            commit.post(context, ERROR, UNFINISHED.get(state, state.title()), url, execution_id)
        return

    # Pipeline Execution State Change: the overall result.
    if state not in ENDED:
        text = {"STARTED": "Running", "RESUMED": "Retrying", "STOPPING": "Stopping"}.get(
            state, state.title()
        )
        commit.post(DEPLOY, PENDING, text, url, execution_id, resumed=resumed)
        return
    actions = action_executions(pipeline, execution_id)
    if state == "SUCCEEDED":
        commit.post(DEPLOY, SUCCESS, "Deployed: every stage succeeded", url, execution_id)
    elif state == "FAILED":
        commit.post(DEPLOY, FAILURE, failure_summary(actions), url, execution_id)
    else:
        commit.post(DEPLOY, ERROR, UNFINISHED[state], url, execution_id)
    # Nothing of this run stays pending.
    tag = run_tag(execution_id)
    for context, status in list(commit.latest().items()):
        if (
            context.startswith(f"{DEPLOY}/")
            and status["state"] == PENDING
            and tag in (status.get("description") or "")
        ):
            outcome, text = stage_outcome(actions, context[len(DEPLOY) + 1 :], state)
            commit.post(context, outcome, text, url, execution_id)


# --- CodeBuild PR checks ----------------------------------------------------------------------

BUILD_STATES = {
    "IN_PROGRESS": (PENDING, "Running"),
    "SUCCEEDED": (SUCCESS, "Passed"),
    "FAILED": (FAILURE, "Failed"),
    "FAULT": (ERROR, "CodeBuild fault"),
    "STOPPED": (ERROR, "Stopped"),
    "TIMED_OUT": (ERROR, "Timed out"),
}


def build_link(region: str, build_id: str) -> str:
    return (
        f"https://{region}.console.aws.amazon.com/codesuite/codebuild/projects/"
        f"{urllib.parse.quote(build_id.split(':')[0])}/build/{urllib.parse.quote(build_id, safe='')}"
        f"/?region={region}"
    )


def build_commit(build: dict) -> str | None:
    for version in (build.get("resolvedSourceVersion"), build.get("sourceVersion")):
        if version and SHA.fullmatch(version):
            return version
    # A webhook build of a PR starts on "pr/<n>" and resolves the commit while it downloads.
    match = re.fullmatch(r"pr/(\d+)", build.get("sourceVersion") or "")
    if match:
        pull = github("GET", f"/repos/{os.environ['REPO']}/pulls/{match.group(1)}")
        if pull:
            return pull["head"]["sha"]
    return None


def on_build(event: dict) -> None:
    detail = event["detail"]
    gates = json.loads(os.environ.get("PR_CHECKS", "{}"))
    gate = gates.get(detail["project-name"])
    if gate is None or detail["build-status"] not in BUILD_STATES:
        return
    build_arn = detail["build-id"]
    (build,) = _client("codebuild").batch_get_builds(ids=[build_arn])["builds"]
    sha = build_commit(build)
    if sha is None:
        LOG.warning("%s: no commit for build %s", gate, build_arn)
        return
    state, text = BUILD_STATES[detail["build-status"]]
    if state == FAILURE:
        failed = [p["phaseType"] for p in build.get("phases", []) if p.get("phaseStatus") == "FAILED"]
        if failed:
            text = f"Failed in {failed[0].lower().replace('_', ' ')}"
    build_id = build["id"]  # "<project>:<uuid>"
    Commit(os.environ["REPO"], sha).post(
        f"{PREFIX}/{gate}",
        state,
        text,
        build_link(event["region"], build_id),
        build_id.split(":", 1)[-1],
    )


def handler(event: dict, _context: object = None) -> None:
    LOG.info("%s %s", event.get("detail-type"), json.dumps(event.get("detail", {}))[:500])
    try:
        _github_token()
    except _client("secretsmanager").exceptions.ResourceNotFoundException:
        # Not set up yet: nothing to report with, and retrying will not change that.
        LOG.error("secret %s does not exist: no commit statuses are posted", os.environ["TOKEN_SECRET"])
        return
    if event.get("source") == "aws.codebuild":
        on_build(event)
    else:
        on_pipeline(event)
