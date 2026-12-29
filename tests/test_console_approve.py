"""Approving and rejecting from the console (console/lambda/pipeline_console_api/approve.py).

The fixture replays the pilot's mis-approval: the old commit waits while a newer one is queued.
"""

import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "console" / "lambda"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import console_fixtures as fx
from pipeline_console_api import approve, handler

ORIGIN = "https://pipelines.example.com"


class Pipelines(fx.FakeCodePipeline):
    def __init__(self, waiting="old", status="InProgress"):
        super().__init__()
        self.waiting, self.status = waiting, status

    def get_pipeline_state(self, name):
        state = fx.state(waiting=self.waiting)
        state["stageStates"][1]["actionStates"][0]["latestExecution"]["status"] = self.status
        return state

    def get_pipeline_execution(self, pipelineName, pipelineExecutionId):
        (match,) = [e for e in fx.EXECUTIONS if e["pipelineExecutionId"] == pipelineExecutionId]
        return {"pipelineExecution": match}


class Approver:
    def __init__(self, error=None):
        self.decisions, self.error = [], error

    def put_approval_result(self, **kwargs):
        if self.error:
            raise self.error
        self.decisions.append(kwargs)


class Sts:
    def __init__(self):
        self.calls = []

    def assume_role(self, **kwargs):
        self.calls.append(kwargs)
        return {"Credentials": {"AccessKeyId": "a", "SecretAccessKey": "s", "SessionToken": "t"}}


class Audit:
    """The audit table. ``fails_from``: the first write (0-based) that fails, and all after it."""

    def __init__(self, fails_from=None):
        self.items, self.fails_from, self.writes = [], fails_from, 0

    def put_item(self, TableName, Item):
        self.writes += 1
        if self.fails_from is not None and self.writes > self.fails_from:
            raise RuntimeError("ProvisionedThroughputExceededException")
        self.items.append({k: v["S"] for k, v in Item.items()})


class InvalidApprovalTokenException(Exception):
    pass


@pytest.fixture(autouse=True)
def environment(monkeypatch):
    monkeypatch.setenv("CLIENT_ID", "client")
    monkeypatch.setenv("APPROVERS_GROUP", "approvers")
    monkeypatch.setenv("APPROVABLE_PIPELINES", "demo-pipeline,other")
    monkeypatch.setenv("APPROVER_ROLE_ARN", "arn:aws:iam::000000000000:role/approver")
    monkeypatch.setenv("AUDIT_TABLE", "audit")
    monkeypatch.setenv("ORIGIN", ORIGIN)
    monkeypatch.setenv("FRESH_SIGN_IN_SECONDS", "600")


def claims(**changes):
    return {
        "token_use": "access",
        "client_id": "client",
        "cognito:groups": "[approvers]",
        "username": "pat",
        "auth_time": str(int(time.time()) - 60),
        **changes,
    }


def request(**changes):
    return {
        "pipeline": "demo-pipeline",
        "stage": "Deploy",
        "action": "Approve-Deploy",
        "execution": "old",
        "sha": fx.OLD,
        "decision": "Rejected",
        "comment": "superseded by #13",
        "newerShown": [fx.NEW],
        **changes,
    }


def call(
    body=None, *, token_claims=None, pipelines=None, approver=None, origin=ORIGIN, raw=None, audit=None
):
    world = {
        "codepipeline": pipelines or Pipelines(),
        "approver": approver or Approver(),
        "sts": Sts(),
        "dynamodb": audit or Audit(),
    }
    event = {
        "headers": {"Origin": origin, "Content-Type": "application/json"},
        "body": raw if raw is not None else json.dumps(body or request()),
        "requestContext": {"authorizer": {"jwt": {"claims": token_claims or claims()}}},
    }
    response = approve.handler(event, None, clients={**world, "approver": lambda c: world["approver"]})
    return response["statusCode"], json.loads(response["body"]), world


# --- what is decided --------------------------------------------------------------------------


def test_rejecting_the_old_commit_uses_the_fresh_token_and_names_the_user():
    status, body, world = call()
    assert status == 200, body
    (decision,) = world["approver"].decisions
    assert decision["token"] == fx.TOKEN
    assert decision["result"]["status"] == "Rejected"
    assert decision["result"]["summary"] == f"via pipeline-console by pat for {fx.OLD[:7]}: superseded by #13"
    assert (decision["pipelineName"], decision["stageName"], decision["actionName"]) == (
        "demo-pipeline", "Deploy", "Approve-Deploy",
    )
    (assumed,) = world["sts"].calls
    assert assumed["SourceIdentity"] == "pat"
    assert [i["outcome"] for i in world["dynamodb"].items] == ["attempting", "rejected"]


def test_the_token_never_reaches_the_response_or_the_audit_record():
    _, body, world = call()
    assert fx.TOKEN not in json.dumps(body)
    assert fx.TOKEN not in json.dumps(world["dynamodb"].items)


def test_approving_the_newest_commit_needs_no_confirmation():
    pipelines = Pipelines(waiting="restart")
    status, body, world = call(
        request(execution="restart", sha=fx.NEW, decision="Approved", comment="", newerShown=[]),
        pipelines=pipelines,
    )
    assert status == 200, body
    assert world["approver"].decisions[0]["result"]["status"] == "Approved"
    assert world["approver"].decisions[0]["result"]["summary"] == f"via pipeline-console by pat for {fx.NEW[:7]}"


def test_approving_an_older_commit_needs_its_short_sha_typed():
    status, body, world = call(request(decision="Approved", comment=""))
    assert (status, body["code"]) == (409, "confirm")
    assert world["approver"].decisions == []
    status, _, world = call(request(decision="Approved", comment="", confirm=fx.OLD[:7].upper()))
    assert status == 200
    assert world["approver"].decisions


# --- refusals: nothing is decided --------------------------------------------------------------


def refused(status_code, code, **kwargs):
    status, body, world = call(**kwargs)
    assert (status, body.get("code")) == (status_code, code), body
    assert world["approver"].decisions == []
    assert world["sts"].calls == []
    return body, world


def test_a_newer_commit_the_page_did_not_show_refuses():
    body, world = refused(409, "changed", body=request(newerShown=[]))
    assert body["newer"] == [fx.NEW[:7]]
    assert world["dynamodb"].items[0]["outcome"] == "refused:changed"


def test_a_different_execution_waiting_now_refuses():
    refused(409, "changed", pipelines=Pipelines(waiting="restart"))


def test_a_commit_that_does_not_match_the_waiting_run_refuses():
    refused(409, "changed", body=request(sha=fx.NEW))


def test_an_approval_already_answered_refuses():
    refused(409, "changed", pipelines=Pipelines(status="Succeeded"))


def test_an_approval_answered_between_check_and_decision_refuses():
    status, body, world = call(approver=Approver(error=InvalidApprovalTokenException("used")))
    assert (status, body["code"]) == (409, "changed")
    assert [i["outcome"] for i in world["dynamodb"].items] == ["attempting", "refused:changed"]


def test_an_action_that_is_not_an_approval_refuses():
    refused(404, "gone", body=request(action="Deploy-site"))


def test_a_pipeline_not_listed_as_approvable_refuses():
    refused(403, "not-approvable", body=request(pipeline="someone-elses"))


def test_a_star_lets_the_console_approve_any_pipeline(monkeypatch):
    monkeypatch.setenv("APPROVABLE_PIPELINES", "*")
    _status, body, _ = call(body=request(pipeline="someone-elses"))
    assert body.get("code") != "not-approvable"


def test_a_rejection_needs_a_reason():
    refused(400, "reason-needed", body=request(comment="   "))


def test_an_old_sign_in_must_sign_in_again():
    refused(401, "sign-in-again", token_claims=claims(auth_time=str(int(time.time()) - 3600)))


def test_requests_from_another_origin_refuse():
    refused(403, "origin", origin="https://evil.example.com")


@pytest.mark.parametrize(
    "body",
    [
        request(sha="abc"),
        request(decision="Approve"),
        request(execution="../x"),
        request(comment="x" * 301),
        request(newerShown="all"),
    ],
)
def test_malformed_requests_refuse(body):
    refused(400, "bad-request", body=body)


@pytest.mark.parametrize("shown", [5, None, True, {"a": 1}, "all", [5]])
def test_approve_latest_with_a_malformed_list_of_newer_commits_refuses(shown):
    refused(400, "bad-request", body=request(decision="ApproveLatest", latest=fx.NEW, newerShown=shown))


def test_not_json_refuses():
    refused(400, "bad-request", raw="approve please")


def test_without_the_group_nothing_is_read_or_recorded():
    fake = Pipelines()
    status, _, world = call(token_claims=claims(**{"cognito:groups": "[admins]"}), pipelines=fake)
    assert status == 403
    assert fake.calls == [] and world["dynamodb"].items == []


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("pat", "pat"), ("a b/c", "a-b-c"), ("x", "x-"), ("é" * 80, "-" * 64)],
)
def test_source_identity_is_made_safe_for_sts(raw, expected):
    assert handler.identity({"username": raw}) == expected


# --- approve latest: skip the older run, approve the newest -----------------------------------


# --- the audit table fails ---------------------------------------------------------------------


def test_without_an_audit_record_nothing_is_decided():
    status, body, world = call(audit=Audit(fails_from=0))
    assert (status, body["code"]) == (503, "audit")
    assert "nothing was decided" in body["error"]
    assert world["approver"].decisions == [] and world["sts"].calls == []


def test_a_decision_that_was_sent_is_reported_even_if_its_outcome_is_not_recorded(caplog):
    status, body, world = call(audit=Audit(fails_from=1))
    assert (status, body["decision"]) == (200, "Rejected")
    assert len(world["approver"].decisions) == 1
    (attempting,) = world["dynamodb"].items
    assert (attempting["outcome"], attempting["user"], attempting["sha"]) == ("attempting", "pat", fx.OLD)
    # the log keeps what the table did not
    assert attempting["attempt"] in caplog.text and '"outcome": "rejected"' in caplog.text


def test_a_refusal_keeps_its_answer_when_the_audit_table_is_down():
    status, body, _ = call(request(comment=""), audit=Audit(fails_from=0))
    assert (status, body["code"]) == (400, "reason-needed")


def test_both_records_of_a_decision_share_an_attempt_id():
    _, _, world = call()
    first, second = world["dynamodb"].items
    assert first["attempt"] == second["attempt"] and first["id"] != second["id"]
    _, _, other = call()
    assert other["dynamodb"].items[0]["attempt"] != first["attempt"]


def test_approve_latest_decides_nothing_without_an_audit_record():
    status, body, world = call_latest(audit=Audit(fails_from=0))
    assert (status, body["code"]) == (503, "audit")
    assert world["approver"].decisions == []


def test_approve_latest_finishes_when_the_audit_table_fails_halfway():
    """It used to stop here: the old run closed, the new one not approved, and an error shown."""
    status, body, world = call_latest(audit=Audit(fails_from=1))
    assert (status, body["decision"]) == (200, "Approved")
    assert [d["result"]["status"] for d in world["approver"].decisions] == ["Rejected", "Approved"]


class Flipping(Approver):
    """Rejecting the waiting run lets the queued newest run reach the approval."""

    def __init__(self, pipelines, arrives=True):
        super().__init__()
        self.pipelines, self.arrives = pipelines, arrives

    def put_approval_result(self, **kwargs):
        super().put_approval_result(**kwargs)
        if kwargs["result"]["status"] == "Rejected" and self.arrives:
            self.pipelines.waiting = "restart"


def latest(**changes):
    return request(**{"decision": "ApproveLatest", "comment": "", "latest": fx.NEW, **changes})


def call_latest(body=None, pipelines=None, arrives=True, audit=None):
    pipelines = pipelines or Pipelines()
    return call(body or latest(), pipelines=pipelines, approver=Flipping(pipelines, arrives), audit=audit)


def test_approve_latest_skips_the_old_run_then_approves_the_newest():
    status, body, world = call_latest()
    assert status == 200, body
    assert body["decision"] == "Approved"
    first, second = world["approver"].decisions
    assert first["result"]["status"] == "Rejected"
    assert first["result"]["summary"] == f"via pipeline-console by pat for {fx.OLD[:7]}: folded into {fx.NEW[:7]}"
    assert second["result"]["status"] == "Approved"
    assert second["result"]["summary"] == f"via pipeline-console by pat for {fx.NEW[:7]}"
    assert [i["outcome"] for i in world["dynamodb"].items] == ["attempting", "rejected", "approved"]
    assert [i["execution"] for i in world["dynamodb"].items] == ["old", "old", "restart"]
    assert fx.TOKEN not in json.dumps(body)


def test_when_the_newest_is_slow_to_arrive_only_the_skip_happens(monkeypatch):
    monkeypatch.setattr(approve, "LATEST_WAIT_SECONDS", 0)
    status, body, world = call_latest(arrives=False)
    assert (status, body["decision"], body["pending"]) == (200, "Skipped", fx.NEW[:7])
    (only,) = world["approver"].decisions
    assert only["result"]["status"] == "Rejected"
    assert [i["outcome"] for i in world["dynamodb"].items] == ["attempting", "rejected"]


def test_approve_latest_refuses_a_newest_that_is_still_building():
    class Building(Pipelines):
        def get_pipeline_state(self, name):
            state = super().get_pipeline_state(name)
            state["stageStates"][1]["inboundExecutions"] = []
            return state

    status, body, world = call_latest(pipelines=Building())
    assert (status, body["code"]) == (409, "not-ready")
    assert world["approver"].decisions == []


def test_approve_latest_refuses_when_the_named_commit_is_not_the_newest():
    other = "c" * 40
    status, body, world = call_latest(body=latest(latest=other, newerShown=[fx.NEW, other]))
    assert (status, body["code"]) == (409, "changed")
    assert world["approver"].decisions == []


def test_approve_latest_must_name_a_commit_the_page_showed():
    status, body, world = call_latest(body=latest(newerShown=[]))
    assert (status, body["code"]) == (400, "bad-request")
    assert world["approver"].decisions == []


class Runs(Pipelines):
    """The fixture's pipeline with other runs listed and queued at the stage entrance."""

    def __init__(self, runs, inbound):
        super().__init__()
        self.runs, self.inbound = runs, inbound

    def get_pipeline_state(self, name):
        state = super().get_pipeline_state(name)
        state["stageStates"][1]["inboundExecutions"] = [
            {"pipelineExecutionId": i, "status": "InProgress"} for i in self.inbound
        ]
        return state

    def list_pipeline_executions(self, pipelineName, maxResults):
        return {"pipelineExecutionSummaries": self.runs}

    def get_pipeline_execution(self, pipelineName, pipelineExecutionId):
        (match,) = [e for e in self.runs if e["pipelineExecutionId"] == pipelineExecutionId]
        return {"pipelineExecution": match}


def test_approve_latest_refuses_a_later_run_of_an_older_commit():
    # an older commit is started by hand after NEW was merged: it is the last run, not the newest code
    older = "9" * 40
    runs = [fx.execution("by-hand", older, "feat: older (#11)", 30, restart=True), *fx.EXECUTIONS[1:]]
    body = latest(latest=older, newerShown=[fx.NEW, older])
    status, body, world = call_latest(body=body, pipelines=Runs(runs, inbound=["by-hand"]))
    assert (status, body["code"]) == (409, "changed")
    assert world["approver"].decisions == []


def test_approve_latest_refuses_a_newest_queued_behind_another_run():
    # QUEUED mode: a middle commit's run entered the queue first and reaches the approval first
    middle = "c" * 40
    runs = [*fx.EXECUTIONS[:2], fx.execution("middle", middle, "fix: middle (#14)", 10), fx.EXECUTIONS[2]]
    body = latest(newerShown=[fx.NEW, middle])
    status, body, world = call_latest(body=body, pipelines=Runs(runs, inbound=["restart", "middle"]))
    assert (status, body["code"]) == (409, "not-ready")
    assert "queued behind another run" in body["error"]
    assert world["approver"].decisions == []
