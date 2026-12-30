"""Read-only HTTP API behind CloudFront and a Cognito JWT authorizer, or, with the sign-in off, behind
CloudFront's device certificate check. It never changes anything.

Approving and rejecting live in approve.py, a separate function with its own role.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import UTC, datetime

from . import model
from .devices import device
from .origin import through_cloudfront_only

log = logging.getLogger(__name__)

_NAME = re.compile(r"^[A-Za-z0-9.@_-]{1,100}$")
_IDENTITY = re.compile(r"[^\w+=,.@-]", re.ASCII)
_cache: dict[str, tuple[float, int, dict]] = {}
_client = None


def _codepipeline():
    global _client
    if _client is None:
        import boto3  # provided by the Lambda runtime; tests pass their own client

        _client = boto3.client("codepipeline")
    return _client


def allowed(claims: dict, client_id: str, group: str) -> bool:
    """The user pool is shared, so a valid sign-in is not enough: this app's token and group."""
    groups = claims.get("cognito:groups", [])
    if isinstance(groups, str):
        # API Gateway flattens the list to "[a b]". Group names cannot hold whitespace but can
        # hold commas and brackets: remove one pair only and split on whitespace only.
        wrapped = groups.startswith("[") and groups.endswith("]")
        groups = groups[1:-1].split() if wrapped else []
    return (
        claims.get("token_use") == "access"
        and claims.get("client_id") == client_id
        and group in groups
    )


def identity(claims: dict) -> str:
    """Who is asking, in the characters STS allows for a source identity (2 to 64)."""
    raw = str(claims.get("username") or claims.get("sub") or "unknown")
    safe = _IDENTITY.sub("-", raw)[:64]
    return safe if len(safe) >= 2 else safe.ljust(2, "-")


def signed_in_claims(event: dict) -> dict | None:
    """The sign-in's claims, already checked by API Gateway. None when the sign-in is off."""
    if os.environ.get("SIGN_IN") == "off":
        return None
    return event.get("requestContext", {}).get("authorizer", {}).get("jwt", {}).get("claims", {})


def caller(event: dict) -> tuple[str | None, str]:
    """Who may go on: the signed-in user, or the approved device when the sign-in is off.

    (None, why) refuses the request.
    """
    claims = signed_in_claims(event)
    if claims is None:
        who = device(event)
        if who is None:  # CloudFront should have refused it already
            log.warning("no approved device behind a request that came through CloudFront")
        return who, "this device is not approved for this console"
    if allowed(claims, os.environ["CLIENT_ID"], os.environ["APPROVERS_GROUP"]):
        return identity(claims), ""
    return None, "your account is not allowed to use this console"


def pipeline_view(client, name: str) -> dict:
    definition = client.get_pipeline(name=name)["pipeline"]
    return model.build_view(
        definition,
        client.get_pipeline_state(name=name),
        client.list_pipeline_executions(pipelineName=name, maxResults=30)[
            "pipelineExecutionSummaries"
        ],
        client.list_action_executions(pipelineName=name, maxResults=100)["actionExecutionDetails"],
        lambda execution_id: client.get_pipeline_execution(
            pipelineName=name, pipelineExecutionId=execution_id
        )["pipelineExecution"],
    )


def _names(client) -> list[str]:
    names, token = [], None
    while True:
        page = client.list_pipelines(**({"nextToken": token} if token else {}))
        names += [p["name"] for p in page["pipelines"]]
        token = page.get("nextToken")
        if not token:
            return sorted(names)


def overview(client) -> dict:
    pipelines = []
    for name in _names(client):
        try:
            pipelines.append(pipeline_view(client, name))
        except Exception:  # one throttled or broken pipeline must not hide the others
            log.exception("could not read pipeline %s", name)
            # "unknown", never healthy
            pipelines.append({"name": name, "status": "unknown", "error": True, "waiting": []})
    return {"pipelines": pipelines}


def response(status: int, body: dict) -> dict:
    return {
        "statusCode": status,
        "headers": {"content-type": "application/json", "cache-control": "no-store"},
        "body": json.dumps(body),
    }


def route(client, path: str) -> tuple[int, dict]:
    if path == "/api/overview":
        return 200, overview(client)
    prefix = "/api/pipelines/"
    if path.startswith(prefix) and _NAME.match(path[len(prefix) :]):
        name = path[len(prefix) :]
        if name not in _names(client):
            return 404, {"error": "no such pipeline"}
        return 200, pipeline_view(client, name)
    return 404, {"error": "not found"}


@through_cloudfront_only
def handler(event: dict, context: object, client=None) -> dict:
    who, why_not = caller(event)
    if who is None:
        return response(403, {"error": why_not})
    path = event.get("rawPath", "")
    cached = _cache.get(path)
    if cached and time.monotonic() - cached[0] < int(os.environ["CACHE_SECONDS"]):
        return response(cached[1], cached[2])
    try:
        status, body = route(client or _codepipeline(), path)
    except Exception:
        log.exception("request failed: %s", path)
        return response(502, {"error": "could not read CodePipeline"})
    body["asOf"] = datetime.now(UTC).isoformat()
    if status == 200:
        _cache[path] = (time.monotonic(), status, body)
    return response(status, body)
