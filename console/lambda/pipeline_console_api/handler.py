"""Read-only HTTP API behind CloudFront and a Cognito JWT authorizer, or, with the sign-in off, behind
CloudFront's device certificate check. It never changes anything.

Approving and rejecting live in approve.py, a separate function with its own role.
"""

from __future__ import annotations

import base64
import copy
import gzip
import hashlib
import json
import logging
import os
import re
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime

from . import model, readings, store
from .devices import device
from .origin import through_cloudfront_only

log = logging.getLogger(__name__)

_NAME = re.compile(r"^[A-Za-z0-9.@_-]{1,100}$")
_IDENTITY = re.compile(r"[^\w+=,.@-]", re.ASCII)
_cache: dict[str, tuple[float, int, dict]] = {}
_client = None
_table = None
_readings_table = None

#: Without a full read for this long, the ready-made list may have missed something: ask CodePipeline.
LIST_TOO_OLD_SECONDS = 15 * 60

#: CodePipeline calls under way at once. AWS publishes no limit for them; the client slows down when
#: it is throttled.
CALLS_AT_ONCE = 16

Call = Callable[..., Future]


def _codepipeline():
    global _client
    if _client is None:
        import boto3  # provided by the Lambda runtime; tests pass their own client
        from botocore.config import Config

        _client = boto3.client(
            "codepipeline",
            config=Config(
                max_pool_connections=CALLS_AT_ONCE,
                connect_timeout=3,
                read_timeout=10,
                retries={"mode": "adaptive", "total_max_attempts": 4},
            ),
        )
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


@contextmanager
def _calls() -> Iterator[Call]:
    """Runs CodePipeline calls side by side, never more than ``CALLS_AT_ONCE``."""
    pool = ThreadPoolExecutor(CALLS_AT_ONCE)
    try:
        yield pool.submit
    finally:
        # after an error the answers still under way are of no use: do not wait for them
        pool.shutdown(wait=False, cancel_futures=True)


def _view(client, name: str, call: Call) -> dict:
    definition = call(client.get_pipeline, name=name)
    state = call(client.get_pipeline_state, name=name)
    executions = call(client.list_pipeline_executions, pipelineName=name, maxResults=30)
    actions = call(client.list_action_executions, pipelineName=name, maxResults=100)
    return model.build_view(
        definition.result()["pipeline"],
        state.result(),
        executions.result()["pipelineExecutionSummaries"],
        actions.result()["actionExecutionDetails"],
        lambda execution_id: call(
            client.get_pipeline_execution, pipelineName=name, pipelineExecutionId=execution_id
        ).result()["pipelineExecution"],
    )


def pipeline_view(client, name: str) -> dict:
    with _calls() as call:
        return _view(client, name, call)


def _names(client) -> list[str]:
    names, token = [], None
    while True:
        page = client.list_pipelines(**({"nextToken": token} if token else {}))
        names += [p["name"] for p in page["pipelines"]]
        token = page.get("nextToken")
        if not token:
            return sorted(names)


def _summary(view: dict) -> dict:
    """A pipeline as the list needs it: its runs' statuses instead of the whole history."""
    runs = [
        {"id": run["id"], "status": run["status"]} for row in view["history"] for run in row["runs"]
    ]
    return {**{key: value for key, value in view.items() if key != "history"}, "runs": runs}


def read_summary(client, name: str) -> dict:
    return _summary(pipeline_view(client, name))


def ready_made(client, table, query: dict) -> dict | None:
    """The overview from the list feed.py keeps, or None when that list cannot be relied on.

    ``fresh`` names pipelines to read from CodePipeline all the same: the page has just decided
    something there. ``seen`` is the version the page has: if it is still current, only that is said.
    """
    pipelines, swept = store.load(table)
    if time.time() - swept / 1e9 > LIST_TOO_OLD_SECONDS:
        log.warning("the ready-made list is too old: reading CodePipeline instead")
        return None
    fresh = [n for n in query.get("fresh", "").split(",")[:10] if any(p["name"] == n for p in pipelines)]
    if fresh:
        now = {n: read_summary(client, n) for n in fresh}
        pipelines = [now.get(p["name"], p) for p in pipelines]
    _with_readings(pipelines)
    version = hashlib.sha256(json.dumps(pipelines, sort_keys=True).encode()).hexdigest()[:16]
    if query.get("seen") == version:
        return {"same": True, "version": version}
    return {"pipelines": pipelines, "version": version}


def _with_readings(pipelines: list[dict]) -> None:
    """Claude's readings beside the approvals they are of, where there are any."""
    global _readings_table
    if not os.environ.get("READINGS_TABLE"):
        return
    try:
        _readings_table = _readings_table or store.table_at(os.environ["READINGS_TABLE"])
        readings.attach(_readings_table, pipelines)
    except Exception:  # advice: never the reason that an approval is not shown
        log.exception("could not load the readings")


def _from_the_list(client, event: dict) -> dict | None:
    global _table
    if not os.environ.get("FEED_TABLE"):
        return None
    try:
        _table = _table or store.table_at(os.environ["FEED_TABLE"])
        return ready_made(client, _table, event.get("queryStringParameters") or {})
    except Exception:  # the list only saves time: without it the page still works
        log.exception("could not read the ready-made list")
        return None


def overview(client) -> dict:
    def read(name: str) -> dict:
        try:
            return _summary(_view(client, name, call))
        except Exception:  # one throttled or broken pipeline must not hide the others
            log.exception("could not read pipeline %s", name)
            # "unknown", never healthy
            return {"name": name, "status": "unknown", "error": True, "waiting": []}

    # these threads only wait for the calls, which have threads of their own: sharing one pool could
    # leave every thread waiting for a call that has none to run on
    with _calls() as call, ThreadPoolExecutor(CALLS_AT_ONCE) as readers:
        return {"pipelines": list(readers.map(read, _names(client)))}


def response(status: int, body: dict) -> dict:
    return {
        "statusCode": status,
        "headers": {"content-type": "application/json", "cache-control": "no-store"},
        "body": json.dumps(body),
    }


def compressed(event: dict, answer: dict) -> dict:
    """The answer gzipped for a browser that takes it: CloudFront compresses only what it may cache."""
    accepted = (event.get("headers") or {}).get("accept-encoding", "")
    if "gzip" not in accepted or len(answer["body"]) < 1000:
        return answer
    return {
        **answer,
        "headers": {**answer["headers"], "content-encoding": "gzip", "vary": "accept-encoding"},
        "body": base64.b64encode(gzip.compress(answer["body"].encode(), 6)).decode(),
        "isBase64Encoded": True,
    }


def timed(began: float, source: str, answer: dict) -> dict:
    """Says how long the function took and what it read, for the page's own timings."""
    took = round((time.monotonic() - began) * 1000)
    return {**answer, "headers": {**answer["headers"], "server-timing": f"{source};dur={took}"}}


#: What the page may say about a visit: numbers and fixed words, nothing else reaches the log.
_VISIT = re.compile(
    r"(?P<kind>first|again|open|back)~(?P<release>[0-9a-f]{0,12})~(?P<source>list|cache|codepipeline)"
    + "".join(rf"~(?P<{n}>[0-9]{{1,6}})" for n in ("shown", "fresh", "start", "sign", "wait", "server", "draw", "pipelines"))
)


def log_visit(event: dict) -> None:
    """One log line for each visit the page has timed; console/slow_visits.py reads them."""
    visit = _VISIT.fullmatch((event.get("queryStringParameters") or {}).get("took", ""))
    if visit:
        fields = visit.groupdict()
        print("visit " + json.dumps({k: int(v) if v.isdigit() and k != "release" else v for k, v in fields.items()}))


def _read_with(body: dict) -> dict:
    """An answer made from CodePipeline, with the readings as they are now: they are not kept with it."""
    if not os.environ.get("READINGS_TABLE"):
        return body
    body = copy.deepcopy(body)
    _with_readings(body.get("pipelines", [body] if "waiting" in body else []))
    return body


def route(client, path: str) -> tuple[int, dict]:
    if path == "/api/overview":
        return 200, overview(client)
    prefix = "/api/pipelines/"
    if path.startswith(prefix) and _NAME.match(path[len(prefix) :]):
        name = path[len(prefix) :]
        with _calls() as call, ThreadPoolExecutor(1) as reader:
            view = reader.submit(_view, client, name, call)
            if name not in _names(client):
                return 404, {"error": "no such pipeline"}
            return 200, view.result()
    return 404, {"error": "not found"}


def handler(event: dict, context: object, client=None) -> dict:
    # From feed.py, so that a visit does not have to wait for a copy of this function to start. API
    # Gateway decides an event's top-level keys, so no request can look like this.
    if event.get("warm") is True and "requestContext" not in event:
        client or _codepipeline()
        return {"warm": True}
    return _answer(event, context, client=client)


@through_cloudfront_only
def _answer(event: dict, context: object, client=None) -> dict:
    who, why_not = caller(event)
    if who is None:
        return response(403, {"error": why_not})
    began = time.monotonic()
    log_visit(event)
    path = event.get("rawPath", "")
    if path == "/api/overview" and (body := _from_the_list(client or _codepipeline(), event)):
        return timed(began, "list", compressed(event, response(200, {**body, "asOf": datetime.now(UTC).isoformat()})))
    cached = _cache.get(path)
    if cached and time.monotonic() - cached[0] < int(os.environ["CACHE_SECONDS"]):
        return timed(began, "cache", compressed(event, response(cached[1], _read_with(cached[2]))))
    try:
        status, body = route(client or _codepipeline(), path)
    except Exception:
        log.exception("request failed: %s", path)
        return response(502, {"error": "could not read CodePipeline"})
    body["asOf"] = datetime.now(UTC).isoformat()
    if status == 200:
        _cache[path] = (time.monotonic(), status, body)
    return timed(began, "codepipeline", compressed(event, response(status, _read_with(body))))
