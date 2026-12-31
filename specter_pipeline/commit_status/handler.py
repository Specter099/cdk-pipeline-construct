"""Report pipeline and PR-check results to GitHub as commit statuses.

EventBridge sends this function CodePipeline execution, stage and approval-action state changes
and CodeBuild state changes for the PR-check projects. Each becomes a commit status, so anyone
who can read the repository (a person, a bot, a Claude session without AWS access) sees whether
a deploy or a check passed:

* ``specter/pipeline``          the whole pipeline execution for that commit
* ``specter/pipeline/<Stage>``  each pipeline stage (Source, Build, Gates, Deploy ...)
* ``specter/<gate>``            each PR check

A deploy also reports to the pull request it came from, on that PR's last commit: GitHub sends a
merged PR's watchers nothing about the merge commit, but does tell them about this one. So whoever
watches the PR (a Claude session that waits to go on, say) hears of it:

* ``specter/merged/approval``   waiting for approval, then approved, or why that never came
* ``specter/merged/deploy``     how the run ended: only its result, never a pending

With ``DeployStep(release_report=True)`` a waiting deploy also gets ``specter/release-gate``: what the
release gate would have said. It is a report, always posted as ``success``, and nothing acts on it.

Every status this function leaves pending ends in success, failure or error:

* Events can arrive out of order. A ``pending`` never replaces a final result of the same run,
  unless the run was retried (RESUMED).
* When an execution ends (also when it is superseded, stopped or cancelled), every stage status
  of that run still pending is resolved from what its actions actually did.
* One commit can have several runs (a pipeline update restarts the execution on the same commit, and
  both can go on). A run that ends without succeeding leaves another run's pending alone.
* Once a run has deployed the commit, its success stays: another run of that commit that waits, is
  superseded, is rejected at approval or fails before it deploys anything changes nothing that is
  live. Only a run that had started deploying replaces the success with its own bad end.
* A request GitHub did not take now but may take later (rate limit, 5xx) raises, so Lambda runs the
  event again after one and two more minutes. If it still fails, the event goes to the dead-letter
  queue, whose alarm says so (``dead_letters.py``). Running an event twice is safe: a status that
  already says this is not posted again.

Each description ends with ``[run <id>]`` (the first 8 characters of the execution or build id):
that tag is how a later event knows which run a status belongs to.

It posts as a GitHub App. The app's private key lives in KMS (imported, never readable): the
function has KMS sign a 9-minute JWT, trades it for an installation token limited to this repo and
to statuses (write) and pull requests (read), and keeps that token for 50 minutes.

Only the Python standard library and boto3 (in the Lambda runtime).
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

import boto3

LOG = logging.getLogger()
LOG.setLevel(logging.INFO)

PREFIX = "specter"
#: The whole pipeline run, and the parent of every per-stage status. Not "deploy": the run
#: covers Source, Build and Gates too, and only its Deploy stage deploys.
RUN = f"{PREFIX}/pipeline"
#: On the merged pull request: its deploy's approval, and how the deploy ended.
PR_APPROVAL = f"{PREFIX}/merged/approval"
PR_DEPLOY = f"{PREFIX}/merged/deploy"
#: What the release gate would have said about the deploy that waits for approval.
RELEASE = f"{PREFIX}/release-gate"
#: The action that judged the changes in AWS, and its variable (see ``release_report.py``).
JUDGE_ACTION, VERDICT_VAR = "Judge-release", "RELEASE_VERDICT"
#: More merges than this in one deploy are not looked into.
MAX_MERGES = 10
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

#: A skipped UpdatePipeline stage: good news, not an unfinished stage.
UNCHANGED = "Skipped: the pipeline did not change"

#: How CodePipeline's API names those (GetPipelineExecution).
RUN_OVER = {"Succeeded", "Failed", "Cancelled", "Stopped", "Superseded"}
#: The stages before anything deploys: a run that ends in one of them left what is live alone.
#: The stage that updates the pipeline itself: skipped when the commit does not change it.
UPDATE_STAGE = "UpdatePipeline"
BEFORE_DEPLOY = {"Source", "Build", UPDATE_STAGE, "Assets", "Gates"}

_clients: dict[str, Any] = {}
#: The installation token and when to stop using it (epoch seconds).
_token: tuple[str, float] | None = None
#: The app's id, from the signing key's tag.
_app_id: str | None = None

#: Tag on the KMS key that holds the GitHub App's id.
APP_ID_TAG = "GitHubAppId"
#: What the installation token may do: post statuses, and find a PR's head commit.
TOKEN_PERMISSIONS = {"statuses": "write", "pull_requests": "read"}


class NotSetUp(Exception):
    """The GitHub App's key is not in KMS yet: nothing to post with, and a retry will not help."""


def _client(name: str) -> Any:
    if name not in _clients:
        _clients[name] = boto3.client(name)
    return _clients[name]


# --- GitHub App auth: a KMS-signed JWT, exchanged for a short-lived installation token -------


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def app_jwt(now: float | None = None) -> str:
    """A 9-minute JWT for the app, signed by KMS: the private key never leaves KMS."""
    global _app_id
    kms = _client("kms")
    key = os.environ["APP_KEY"]  # alias/...
    if _app_id is None:
        try:
            key_id = kms.describe_key(KeyId=key)["KeyMetadata"]["KeyId"]
        except kms.exceptions.NotFoundException as e:
            raise NotSetUp(f"{key} does not exist") from e
        tags = {t["TagKey"]: t["TagValue"] for t in kms.list_resource_tags(KeyId=key_id)["Tags"]}
        if APP_ID_TAG not in tags:
            raise NotSetUp(f"{key} has no {APP_ID_TAG} tag")
        _app_id = tags[APP_ID_TAG]
    now = int(time.time() if now is None else now)
    header = _b64(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
    # iat a minute early for clock drift; GitHub allows at most 10 minutes.
    claims = {"iat": now - 60, "exp": now + 540, "iss": _app_id}
    payload = _b64(json.dumps(claims, separators=(",", ":")).encode())
    signing_input = f"{header}.{payload}".encode()
    signature = kms.sign(
        KeyId=key,
        Message=signing_input,
        MessageType="RAW",
        SigningAlgorithm="RSASSA_PKCS1_V1_5_SHA_256",
    )["Signature"]
    return f"{header}.{payload}.{_b64(signature)}"


def _request(method: str, path: str, auth: str, body: dict | None = None) -> Any:
    request = urllib.request.Request(
        f"{GITHUB_API}{path}",
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {auth}",
            "User-Agent": "specter-pipeline-status",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(request, timeout=10) as response:  # nosec B310 (fixed https host)
        return json.loads(response.read() or b"null")


def _github_token() -> str:
    """An installation token for this repo only, with only TOKEN_PERMISSIONS (one hour; renewed
    after 50 minutes)."""
    global _token
    if _token is not None and time.time() < _token[1]:
        return _token[0]
    jwt = app_jwt()
    repo = os.environ["REPO"]
    try:
        installation = _request("GET", f"/repos/{repo}/installation", jwt)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise NotSetUp(f"the GitHub App is not installed on {repo}") from e
        raise
    token = _request(
        "POST",
        f"/app/installations/{installation['id']}/access_tokens",
        jwt,
        {"repositories": [repo.partition("/")[2]], "permissions": TOKEN_PERMISSIONS},
    )["token"]
    _token = (token, time.time() + 50 * 60)
    return token


def rate_limited(error: urllib.error.HTTPError, detail: bytes) -> bool:
    """GitHub answers a rate limit with 429, or with 403 like a refusal: then the headers (or, for
    some secondary limits, only the message) tell the two apart."""
    if error.code == 429:
        return True
    headers = error.headers or {}
    return error.code == 403 and (
        headers.get("retry-after") is not None
        or headers.get("x-ratelimit-remaining") == "0"
        or b"rate limit" in detail.lower()
    )


def github(method: str, path: str, body: dict | None = None) -> Any:
    global _token
    try:
        return _request(method, path, _github_token(), body)
    except urllib.error.HTTPError as e:
        if e.code != 401:
            return _refused(method, path, e)
    # The token expired or was revoked (the app was reinstalled, its permissions changed). Never
    # keep it: every later event would fail with it too.
    LOG.warning("GitHub %s %s: 401, trying again with a new token", method, path)
    _token = None
    try:
        return _request(method, path, _github_token(), body)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            _token = None
            raise
        return _refused(method, path, e)


def _refused(method: str, path: str, e: urllib.error.HTTPError) -> None:
    """4xx will not get better on retry (no access, bad request): log and drop. 5xx and rate
    limits: raise, so Lambda's async retry tries again (twice, after 1 and 2 more minutes)."""
    detail = e.read()[:300]
    if 400 <= e.code < 500 and not rate_limited(e, detail):
        LOG.error("GitHub %s %s: %s %s", method, path, e.code, detail)
        return
    raise e


def run_tag(run_id: str) -> str:
    return f"[run {run_id[:8]}]"


def of_run(status: dict, run_id: str) -> bool:
    return run_tag(run_id) in (status.get("description") or "")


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
        self._history: list[dict] | None = None

    def history(self) -> list[dict]:
        """Every status of the commit, newest first (as GitHub lists them)."""
        if self._history is None:
            found: list[dict] = []
            for page in range(1, 11):  # GitHub keeps at most 1000 per context
                path = f"/repos/{self.repo}/commits/{self.sha}/statuses?per_page=100&page={page}"
                statuses = github("GET", path) or []
                found.extend(statuses)
                if len(statuses) < 100:
                    break
            self._history = found
        return self._history

    def latest(self) -> dict[str, dict]:
        """The status each context shows: its newest."""
        found: dict[str, dict] = {}
        for status in self.history():
            found.setdefault(status["context"], status)
        return found

    def last_success(self, context: str) -> dict | None:
        return next(
            (s for s in self.history() if s["context"] == context and s["state"] == SUCCESS), None
        )

    def deployed_by_another(self, run_id: str) -> bool:
        """Whether another run deployed this commit, and no run has broken off a deploy of it since."""
        for status in self.history():
            if status["context"] == RUN and status["state"] in FINAL:
                return status["state"] == SUCCESS and not of_run(status, run_id)
        return False

    def post(
        self,
        context: str,
        state: str,
        description: str,
        url: str,
        run_id: str,
        *,
        resumed: bool = False,
        first: bool = False,
    ) -> bool:
        """``first``: only the run's first status for this context (a stage's STARTED, which can
        arrive after the approval action's more telling "Waiting for approval")."""
        shown = self.latest().get(context)
        # This run's own newest status, also when another run's covers it.
        own = next((s for s in self.history() if s["context"] == context and of_run(s, run_id)), None)
        if own is not None:
            if first:
                LOG.info("%s: this run already reported %s", context, own["state"])
                return False
            if own["state"] in FINAL and state == PENDING and not resumed:
                LOG.info("%s: keep final %s over a late pending", context, own["state"])
                return False
        if shown is not None:
            if shown is own:
                if own["state"] == state and own.get("description") == describe(description, run_id):
                    return False  # already says this
            elif shown["state"] == PENDING and state in (FAILURE, ERROR):
                LOG.info("%s: another run of this commit goes on; keep its pending", context)
                return False
        return self._send(
            {
                "state": state,
                "context": context,
                "description": describe(description, run_id),
                "target_url": url,
            }
        )

    def keep_deployed(self, context: str) -> None:
        """Another run deployed this commit: show its success, whatever covers it now."""
        success, shown = self.last_success(context), self.latest().get(context)
        if success is None or success is shown:
            LOG.info("%s: already deployed by another run, nothing to post", context)
            return
        LOG.info("%s: show the success of the run that deployed this commit again", context)
        self._send(
            {key: success.get(key) or "" for key in ("state", "context", "description", "target_url")}
        )

    def _send(self, body: dict) -> bool:
        if github("POST", f"/repos/{self.repo}/statuses/{self.sha}", body) is None:
            return False
        self.history().insert(0, body)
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
        # An action that runs several gates: CodeBuild quotes the command that names the failed one.
        gate = re.search(r"FAILED_GATE=([A-Za-z0-9_-]+)", message or "")
        if gate:
            message = f"{gate[1]} failed"
        return f"{name} failed" + (f": {message}" if message else "")
    return "Failed"


def stage_outcome(actions: list[dict], stage: str, run_state: str) -> tuple[str, str]:
    """A stage's final result, from its actions, once the run has ended."""
    mine = [a for a in actions if a.get("stageName") == stage]
    if any(a.get("status") == "Failed" for a in mine):
        return FAILURE, failure_summary(mine)
    if run_state == "SUCCEEDED" or (mine and all(a.get("status") == "Succeeded" for a in mine)):
        return SUCCESS, "Succeeded"
    if stage == UPDATE_STAGE and any(a.get("stageName") not in ("Source", "Build", stage) for a in actions):
        return SUCCESS, UNCHANGED  # a later stage ran, so this one was skipped
    return ERROR, f"Did not finish: {UNFINISHED.get(run_state, run_state.lower()).lower()}"


def deploying(actions: list[dict]) -> bool:
    """Whether a run got as far as changing something live: past its approval, in the deploy stage."""
    return any(
        a.get("stageName") not in BEFORE_DEPLOY
        and a.get("input", {}).get("actionTypeId", {}).get("category") != "Approval"
        for a in actions
    )


def resolve_stages(commit: Commit, actions: list[dict], state: str, url: str, run_id: str) -> None:
    """The run has ended: no stage status of it stays pending."""
    for context, status in commit.latest().items():
        if context.startswith(f"{RUN}/") and status["state"] == PENDING and of_run(status, run_id):
            outcome, text = stage_outcome(actions, context[len(RUN) + 1 :], state)
            commit.post(context, outcome, text, url, run_id)


def merged_pull_request(repo: str, sha: str) -> Commit | None:
    """The last commit of the PR whose merge made ``sha``; None for a commit pushed directly."""
    for pull in github("GET", f"/repos/{repo}/commits/{sha}/pulls") or []:
        if pull.get("merged_at") and pull.get("merge_commit_sha") == sha:
            return Commit(repo, pull["head"]["sha"])
    return None


def tell_approval(commit: Commit, stage: str, state: str, url: str, run_id: str) -> None:
    """Tell the merged PR about its deploy's approval. A rejection comes with the run's end.
    Approving a pipeline update stays pending: the deploy's own approval is still to come."""
    outcome = (
        {
            "STARTED": (PENDING, "Waiting for approval to update the pipeline"),
            "SUCCEEDED": (PENDING, "Updating the pipeline; the deploy needs its own approval"),
        }
        if stage == UPDATE_STAGE
        else {
            "STARTED": (PENDING, "Waiting for approval"),
            "SUCCEEDED": (SUCCESS, "Approved, deploying"),
        }
    ).get(state)
    pull = merged_pull_request(commit.repo, commit.sha) if outcome else None
    if pull is not None:
        pull.post(PR_APPROVAL, *outcome, url, run_id)


def not_merged_by_a_person(commit: Commit) -> str | None:
    """Why this deploy holds something no person merged; None when a person merged all of it, back to
    the last commit that was deployed. A commit pushed to the branch without a pull request is only
    noticed when it is the last one."""
    pulls = github(
        "GET", f"/repos/{commit.repo}/pulls?state=closed&sort=updated&direction=desc&per_page=100"
    ) or []
    merged = sorted((p for p in pulls if p.get("merged_at")), key=lambda p: p["merged_at"], reverse=True)
    start = next((i for i, p in enumerate(merged) if p.get("merge_commit_sha") == commit.sha), None)
    if start is None:
        return "no pull request made this commit"
    base = merged[start]["base"]["ref"]
    merged = [p for p in merged[start:] if p["base"]["ref"] == base]
    for i, pull in enumerate(merged):
        if i:
            deploy = Commit(commit.repo, pull["merge_commit_sha"]).latest().get(f"{RUN}/Deploy")
            if deploy is not None and deploy["state"] == SUCCESS:
                return None
        if i >= MAX_MERGES:
            break
        # Only the pull request itself says who merged it, not the list.
        by = (github("GET", f"/repos/{commit.repo}/pulls/{pull['number']}") or {}).get("merged_by") or {}
        if by.get("type") != "User":
            return f"no person merged #{pull['number']}"
    return "cannot tell what was deployed last"


def tell_release(commit: Commit, actions: list[dict], url: str, run_id: str) -> None:
    """Report what the release gate would have said. Nothing reads this but people."""
    verdict = next(
        (
            ((a.get("output") or {}).get("outputVariables") or {}).get(VERDICT_VAR) or "hold: could not judge it"
            for a in actions
            if a.get("actionName") == JUDGE_ACTION
        ),
        None,
    )
    if verdict is None:
        return  # the pipeline has no release report
    word, _, why = verdict.partition(": ")
    problem = why if word != "clear" else not_merged_by_a_person(commit)
    text = f"Would ask: {problem}" if problem else f"Would release: {why}"
    commit.post(RELEASE, SUCCESS, text, url, run_id)


def tell_result(commit: Commit, actions: list[dict], state: str, url: str, run_id: str) -> None:
    """Tell the merged PR how the run ended, if that is also what the commit itself shows: while
    another run of the commit goes on, or has deployed it, this one's end is not the news."""
    shown = commit.latest().get(RUN)
    if shown is None or shown["state"] not in FINAL or not of_run(shown, run_id):
        return
    pull = merged_pull_request(commit.repo, commit.sha)
    if pull is None:
        return
    if state == "SUCCEEDED":
        outcome, text = SUCCESS, "Deployed: every stage succeeded"
    elif state == "FAILED":
        outcome, text = FAILURE, failure_summary(actions)
    else:
        outcome, text = ERROR, f"Not deployed by this run: {UNFINISHED[state].lower()}"
    waiting = pull.latest().get(PR_APPROVAL)
    if waiting is not None and waiting["state"] == PENDING and of_run(waiting, run_id):
        # Its own event was lost, or the approval was rejected, expired or never answered.
        approval = "Approved" if outcome == SUCCESS else text
        pull.post(PR_APPROVAL, outcome, approval, url, run_id)
    pull.post(PR_DEPLOY, outcome, text, url, run_id)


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
    over = run.get("status") in RUN_OVER and not resumed
    deployed = commit.deployed_by_another(execution_id)
    actions = action_executions(pipeline, execution_id) if deployed or state in ENDED else []
    if deployed and state != "SUCCEEDED" and not deploying(actions):
        # Whatever happens to this run, the commit is live: keep saying so.
        if kind == "CodePipeline Stage Execution State Change":
            commit.keep_deployed(f"{RUN}/{detail['stage']}")
        elif kind == "CodePipeline Pipeline Execution State Change":
            for context in commit.latest():
                if context == RUN or context.startswith(f"{RUN}/"):
                    commit.keep_deployed(context)
            if state in ENDED:
                resolve_stages(commit, actions, state, url, execution_id)
        return

    if kind == "CodePipeline Action Execution State Change":
        # Only approvals are routed here: say what the stage is waiting for.
        stage, action = detail["stage"], detail["action"]
        if over or deployed:
            return  # late, or the commit is live already
        if state == "STARTED":
            update = stage == UPDATE_STAGE
            text = "Waiting for approval " + ("to update the pipeline" if update else f"({action})")
            commit.post(f"{RUN}/{stage}", PENDING, text, url, execution_id)
        elif state == "SUCCEEDED":
            text = "Approved, updating the pipeline" if stage == UPDATE_STAGE else "Approved, deploying"
            commit.post(f"{RUN}/{stage}", PENDING, text, url, execution_id)
        tell_approval(commit, stage, state, url, execution_id)
        if state == "STARTED" and stage != UPDATE_STAGE:
            tell_release(commit, action_executions(pipeline, execution_id), url, execution_id)
        return  # a rejection fails the stage, which reports it

    if kind == "CodePipeline Stage Execution State Change":
        context = f"{RUN}/{detail['stage']}"
        # The run's overall status, if its own STARTED event never made it (seen live once):
        # whoever watches specter/pipeline sees the run from its first stage on.
        if not over and not deployed:
            commit.post(RUN, PENDING, "Running", url, execution_id, first=True)
        if state in ("STARTED", "RESUMED", "STOPPING"):
            if over:
                return  # late: the run has ended, and its end has its own event
            text = {"STARTED": "Running", "RESUMED": "Retrying", "STOPPING": "Stopping"}[state]
            commit.post(
                context, PENDING, text, url, execution_id, resumed=resumed, first=state == "STARTED"
            )
        elif state == "SUCCEEDED":
            commit.post(context, SUCCESS, "Succeeded", url, execution_id)
        elif state == "SKIPPED":
            commit.post(context, SUCCESS, UNCHANGED, url, execution_id)
        elif state == "FAILED":
            summary = failure_summary(actions, detail["stage"])
            commit.post(context, FAILURE, summary, url, execution_id)
        else:  # CANCELED, STOPPED
            commit.post(context, ERROR, UNFINISHED.get(state, state.title()), url, execution_id)
        return

    # Pipeline Execution State Change: the overall result.
    if state not in ENDED:
        if over:
            return
        text = {"STARTED": "Running", "RESUMED": "Retrying", "STOPPING": "Stopping"}.get(
            state, state.title()
        )
        commit.post(RUN, PENDING, text, url, execution_id, resumed=resumed)
        return
    if state == "SUCCEEDED":
        commit.post(RUN, SUCCESS, "Succeeded: every stage", url, execution_id)
        # So did each stage, whatever another run of this commit has said about it meanwhile.
        shown = commit.latest()
        for stage in sorted({a["stageName"] for a in actions if a.get("stageName")}):
            context = f"{RUN}/{stage}"
            if context in shown and shown[context]["state"] != SUCCESS:
                commit.post(context, SUCCESS, "Succeeded", url, execution_id)
    elif state == "FAILED":
        commit.post(RUN, FAILURE, failure_summary(actions), url, execution_id)
    else:
        commit.post(RUN, ERROR, UNFINISHED[state], url, execution_id)
    resolve_stages(commit, actions, state, url, execution_id)
    tell_result(commit, actions, state, url, execution_id)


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
    except NotSetUp as e:
        LOG.error("not set up, no commit statuses are posted: %s", e)
        return
    if event.get("source") == "aws.codebuild":
        on_build(event)
    else:
        on_pipeline(event)
