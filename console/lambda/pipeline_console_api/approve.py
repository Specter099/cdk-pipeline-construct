"""Approve or reject exactly the approval the user saw, or refuse and say what changed.

PutApprovalResult takes no execution id: the one-time token is the only binding. So the token is
read here, fresh, and only after checking that the approval still belongs to the execution and
commit the page showed, and that no newer commit has arrived that the page did not show. The
token never reaches the browser. The decision is made under a separate approver role, with the
signed-in user as the session's source identity, so CloudTrail names the person.

Every attempt, refused or not, is written to the audit table. A decision is recorded twice under one
``attempt`` id: as "attempting" before it is sent (if that fails, nothing is sent) and with its
outcome after. Once a decision is sent, a failed audit write is logged and the answer stays true.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import uuid
from datetime import UTC, datetime

from . import model
from .handler import allowed, response
from .origin import through_cloudfront_only

log = logging.getLogger(__name__)

_NAME = re.compile(r"^[A-Za-z0-9.@_-]{1,100}$")
_SHA = re.compile(r"^[0-9a-f]{40}$")
_IDENTITY = re.compile(r"[^\w+=,.@-]", re.ASCII)
DECISIONS = ("Approved", "Rejected", "ApproveLatest")
#: how long "approve latest" waits for the newest run to reach the approval after skipping the old
LATEST_WAIT_SECONDS = 16
MAX_COMMENT = 300

_clients: dict[str, object] = {}


def _aws(service: str):
    if service not in _clients:
        import boto3  # provided by the Lambda runtime; tests pass their own clients

        _clients[service] = boto3.client(service)
    return _clients[service]


class Refused(Exception):
    """The request is not carried out. ``code`` tells the page what to do next."""

    def __init__(self, status: int, code: str, message: str, **extra) -> None:
        super().__init__(message)
        self.status, self.code, self.message, self.extra = status, code, message, extra


def parse(body: str | None) -> dict:
    try:
        data = json.loads(body or "")
    except ValueError:
        raise Refused(400, "bad-request", "The request is not JSON.") from None
    if not isinstance(data, dict):
        raise Refused(400, "bad-request", "The request is not a JSON object.")
    for field in ("pipeline", "stage", "action", "execution"):
        if not isinstance(data.get(field), str) or not _NAME.match(data[field]):
            raise Refused(400, "bad-request", f"{field} is missing or malformed.")
    if not isinstance(data.get("sha"), str) or not _SHA.match(data["sha"]):
        raise Refused(400, "bad-request", "sha must be the full 40-character commit id.")
    if data.get("decision") not in DECISIONS:
        raise Refused(400, "bad-request", "decision must be Approved, Rejected or ApproveLatest.")
    shown = data.get("newerShown", [])
    if not isinstance(shown, list) or len(shown) > 50 or not all(
        isinstance(s, str) and _SHA.match(s) for s in shown
    ):
        raise Refused(400, "bad-request", "newerShown must be a list of commit ids.")
    latest = data.get("latest", "")
    if data["decision"] == "ApproveLatest" and (
        not isinstance(latest, str) or not _SHA.match(latest) or latest not in shown
    ):
        raise Refused(400, "bad-request", "latest must be one of the newer commits shown.")
    comment = data.get("comment", "")
    if not isinstance(comment, str) or len(comment) > MAX_COMMENT:
        raise Refused(400, "bad-request", f"comment must be text of at most {MAX_COMMENT} characters.")
    comment = " ".join(comment.split())  # no control characters or line breaks in the summary
    confirm = data.get("confirm", "")
    if not isinstance(confirm, str):
        raise Refused(400, "bad-request", "confirm must be text.")
    if data["decision"] == "Rejected" and not comment:
        raise Refused(400, "reason-needed", "Say why you are rejecting it.")
    return {
        "pipeline": data["pipeline"],
        "stage": data["stage"],
        "action": data["action"],
        "execution": data["execution"],
        "sha": data["sha"],
        "decision": data["decision"],
        "comment": comment,
        "newerShown": set(shown),
        "confirm": confirm.strip().lower(),
        "latest": latest if data["decision"] == "ApproveLatest" else "",
    }


def fresh_token(client, request: dict) -> tuple[str, dict]:
    """The approval token, read now, if and only if the approval is still the one shown."""
    name = request["pipeline"]
    definition = client.get_pipeline(name=name)["pipeline"]
    if (request["stage"], request["action"]) not in {
        (stage, action["name"]) for stage, action in model.approval_actions(definition)
    }:
        raise Refused(404, "gone", "That approval does not exist in this pipeline.")

    state = client.get_pipeline_state(name=name)
    (stage,) = [s for s in state["stageStates"] if s["stageName"] == request["stage"]] or [{}]
    latest = {
        a["actionName"]: a.get("latestExecution") or {} for a in stage.get("actionStates", [])
    }.get(request["action"], {})
    waiting_execution = (stage.get("latestExecution") or {}).get("pipelineExecutionId")
    if latest.get("status") != "InProgress" or not latest.get("token"):
        raise Refused(409, "changed", "This approval is no longer waiting. It was answered or expired.")
    if waiting_execution != request["execution"]:
        raise Refused(409, "changed", "A different run is waiting for approval now. Look again.")

    repo = model.repo_of(definition)
    # the commit of the waiting execution itself, never the Source stage's current revision,
    # which can belong to a newer execution
    execution = client.get_pipeline_execution(
        pipelineName=name, pipelineExecutionId=request["execution"]
    )["pipelineExecution"]
    commit = model.commit_of(execution, repo)
    if not commit or commit["sha"] != request["sha"]:
        raise Refused(409, "changed", "The waiting run is for a different commit than the one shown.")

    listed = client.list_pipeline_executions(pipelineName=name, maxResults=30)[
        "pipelineExecutionSummaries"
    ]
    mine = next((e for e in listed if e["pipelineExecutionId"] == request["execution"]), None)
    newer = (
        {
            c["sha"]
            for e in listed
            if e["startTime"] > mine["startTime"] and (c := model.commit_of(e, repo))
        }
        - {commit["sha"]}
        if mine
        else set()
    )
    if unseen := newer - request["newerShown"]:
        raise Refused(
            409, "changed", "A newer commit arrived after this page loaded. Look again.",
            newer=sorted(s[:7] for s in unseen),
        )
    older = newer or mine is None
    if request["decision"] == "Approved" and older and request["confirm"] != commit["short"]:
        raise Refused(
            409, "confirm", f"This is not the newest commit. Type {commit['short']} to approve it anyway."
        )
    return latest["token"], commit


def identity(claims: dict) -> str:
    """Who is deciding, in the characters STS allows for a source identity (2 to 64)."""
    raw = str(claims.get("username") or claims.get("sub") or "unknown")
    safe = _IDENTITY.sub("-", raw)[:64]
    return safe if len(safe) >= 2 else safe.ljust(2, "-")


def decide(request: dict, token: str, commit: dict, who: str, role_arn: str, sts, make_client) -> str:
    summary = f"via pipeline-console by {who} for {commit['short']}"
    if request["comment"]:
        summary += f": {request['comment']}"
    credentials = sts.assume_role(
        RoleArn=role_arn,
        RoleSessionName=who[:64],
        SourceIdentity=who,
        DurationSeconds=900,
    )["Credentials"]
    approver = make_client(credentials)
    try:
        approver.put_approval_result(
            pipelineName=request["pipeline"],
            stageName=request["stage"],
            actionName=request["action"],
            result={"summary": summary[:512], "status": request["decision"]},
            token=token,
        )
    except Exception as error:  # the approval changed between the read and the decision
        name = type(error).__name__
        if any(k in name for k in ("InvalidApprovalToken", "ApprovalAlreadyCompleted")) or (
            getattr(error, "response", {}).get("Error", {}).get("Code", "")
            in ("InvalidApprovalTokenException", "ApprovalAlreadyCompletedException")
        ):
            raise Refused(409, "changed", "The approval changed while you decided. Look again.") from None
        raise
    return summary


def queued_latest(client, request: dict) -> str:
    """The run of the newest commit, first in line at this stage's entrance. Refuses anything else.

    "Approve latest" must deploy exactly the newest commit the page showed: the last one merged
    after the waiting one, which contains it. Never a later run of an older commit (a rollback, a
    run started by hand), never one still building, which could still fail its checks, and never one
    queued behind another run (QUEUED mode), which would reach the approval first.
    """
    name = request["pipeline"]
    definition = client.get_pipeline(name=name)["pipeline"]
    repo = model.repo_of(definition)
    state = client.get_pipeline_state(name=name)
    (stage,) = [s for s in state["stageStates"] if s["stageName"] == request["stage"]] or [{}]
    listed = client.list_pipeline_executions(pipelineName=name, maxResults=30)[
        "pipelineExecutionSummaries"
    ]
    newest = model.latest_after(definition, listed, request["sha"], request["execution"])
    if newest is None or newest["sha"] != request["latest"]:
        raise Refused(409, "changed", "The newest commit is not the one shown. Look again.")
    first = model.next_in_line(stage, {e["pipelineExecutionId"]: e for e in listed})
    held = []
    for queued_id in model.inbound_ids(stage):
        execution = client.get_pipeline_execution(pipelineName=name, pipelineExecutionId=queued_id)
        queued = model.commit_of(execution["pipelineExecution"], repo)
        if queued and queued["sha"] == request["latest"]:
            if queued_id == first:
                return queued_id
            held.append(queued_id)
    short = request["latest"][:7]
    raise Refused(
        409, "not-ready",
        f"{short} is queued behind another run, so it is not next in line."
        if held
        else f"{short} is still in its checks, so it is not next in line yet. Wait for them to pass.",
    )


def approve_latest(
    client, request: dict, who: str, role_arn: str, sts, make_client, sleep, begin, record
) -> dict:
    """Close the waiting older run, then approve the newest once it reaches the approval.

    The newest commit contains the older one, so closing the older run drops none of its code.
    """
    target = queued_latest(client, request)
    skip = {**request, "decision": "Rejected", "comment": f"folded into {request['latest'][:7]}"}
    token, commit = fresh_token(client, skip)
    begin(f"closing this run, then approving {request['latest'][:7]}")
    skipped = decide(skip, token, commit, who, role_arn, sts, make_client)
    record(skip, "rejected", skipped)
    approve = {
        **request,
        "decision": "Approved",
        "execution": target,
        "sha": request["latest"],
        "confirm": "",
        "newerShown": request["newerShown"] - {request["latest"]},
    }
    deadline = time.monotonic() + LATEST_WAIT_SECONDS
    while True:
        try:
            token, commit = fresh_token(client, approve)
            break
        except Refused as refused:
            # "changed" while the newest run is still entering the approval
            if refused.code != "changed" or time.monotonic() > deadline:
                return {
                    "decision": "Skipped",
                    "summary": skipped,
                    "pending": request["latest"][:7],
                    "message": f"Closed the older run; its code ships in {request['latest'][:7]}, "
                    f"which is now next: approve it when it shows as waiting.",
                }
            sleep(2)
    summary = decide(approve, token, commit, who, role_arn, sts, make_client)
    record(approve, "approved", summary)
    return {"decision": "Approved", "summary": summary, "skipped": skipped}


def _codepipeline_with(credentials: dict):
    import boto3

    return boto3.client(
        "codepipeline",
        aws_access_key_id=credentials["AccessKeyId"],
        aws_secret_access_key=credentials["SecretAccessKey"],
        aws_session_token=credentials["SessionToken"],
    )


def audit(table, who: str, request: dict | None, outcome: str, detail: str, attempt: str) -> None:
    item = {
        "id": {"S": str(uuid.uuid4())},
        "attempt": {"S": attempt},
        "at": {"S": datetime.now(UTC).isoformat()},
        "user": {"S": who},
        "outcome": {"S": outcome},
        "detail": {"S": detail[:500]},
    }
    for key in ("pipeline", "stage", "action", "execution", "sha", "decision", "comment"):
        if request and request.get(key):
            item[key] = {"S": str(request[key])}
    table.put_item(TableName=os.environ["AUDIT_TABLE"], Item=item)


@through_cloudfront_only
def handler(event: dict, context: object, clients: dict | None = None) -> dict:
    clients = clients or {}
    codepipeline = clients.get("codepipeline") or _aws("codepipeline")
    dynamodb = clients.get("dynamodb") or _aws("dynamodb")
    sts = clients.get("sts") or _aws("sts")
    make_client = clients.get("approver") or _codepipeline_with

    claims = event.get("requestContext", {}).get("authorizer", {}).get("jwt", {}).get("claims", {})
    if not allowed(claims, os.environ["CLIENT_ID"], os.environ["APPROVERS_GROUP"]):
        return response(403, {"error": "your account is not allowed to use this console"})
    who = identity(claims)
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    request = None
    attempt = str(uuid.uuid4())

    def begin(detail: str) -> None:
        """Record the decision about to be sent. No record, no decision."""
        try:
            audit(dynamodb, who, request, "attempting", detail, attempt)
        except Exception:
            log.exception("audit table not writable; refusing to decide")
            raise Refused(
                503, "audit", "This could not be written to the audit table, so nothing was decided. Try again."
            ) from None

    def record(req: dict | None, outcome: str, detail: str) -> None:
        """Record what happened. It has happened, so a failed write must not change the answer: the
        log keeps the record instead."""
        try:
            audit(dynamodb, who, req, outcome, detail, attempt)
        except Exception:
            log.exception(
                "audit record not written: %s",
                json.dumps({"attempt": attempt, "user": who, "outcome": outcome, "detail": detail,
                            **{k: (req or {}).get(k) for k in ("pipeline", "execution", "sha")}}),
            )

    try:
        # bearer token, not a cookie, but check the origin as well: writes come from the page only
        if headers.get("origin") != os.environ["ORIGIN"]:
            raise Refused(403, "origin", "Requests must come from the console page.")
        if not headers.get("content-type", "").startswith("application/json"):
            raise Refused(415, "bad-request", "Send JSON.")
        approvable = set(filter(None, os.environ.get("APPROVABLE_PIPELINES", "").split(",")))
        request = parse(event.get("body"))
        if "*" not in approvable and request["pipeline"] not in approvable:
            raise Refused(403, "not-approvable", "This console may not approve that pipeline.")
        signed_in = int(claims.get("auth_time", 0) or 0)
        if time.time() - signed_in > int(os.environ["FRESH_SIGN_IN_SECONDS"]):
            raise Refused(401, "sign-in-again", "Sign in again to confirm it is you.")
        role_arn = os.environ["APPROVER_ROLE_ARN"]
        if request["decision"] == "ApproveLatest":
            result = approve_latest(
                codepipeline, request, who, role_arn, sts, make_client,
                clients.get("sleep") or time.sleep, begin, record,
            )
            return response(200, result)
        token, commit = fresh_token(codepipeline, request)
        begin(f"sending {request['decision']} for {commit['short']}")
        summary = decide(request, token, commit, who, role_arn, sts, make_client)
    except Refused as refused:
        record(request, f"refused:{refused.code}", refused.message)
        return response(refused.status, {"error": refused.message, "code": refused.code, **refused.extra})
    except Exception:
        log.exception("approval failed")
        record(request, "error", "unexpected failure; see the function's logs")
        return response(502, {"error": "Could not reach CodePipeline. Nothing may have been decided: look again."})
    record(request, request["decision"].lower(), summary)
    return response(200, {"decision": request["decision"], "summary": summary})
