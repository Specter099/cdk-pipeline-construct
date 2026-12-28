"""Commit statuses: the reporter's resources, and the handler's state machine against a fake GitHub."""

import email.message
import io
import json
import re
import sys
import types
import urllib.error

import pytest
from aws_cdk.assertions import Template

from specter_pipeline import DEFAULT_APP_KEY
from specter_pipeline.testing import assert_no_wildcard_resources

sys.modules.setdefault("boto3", types.SimpleNamespace(client=lambda name: None))
from test_pipeline import GATES, build

from specter_pipeline import testing as contract
from specter_pipeline.commit_status import handler as h

SHA = "a" * 40
NEWER = "b" * 40
RUN = "11111111-2222-3333-4444-555555555555"
RUN2 = "99999999-2222-3333-4444-555555555555"


# --- construct --------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def tpl() -> Template:
    return build(console_url="https://console.example.com")


def _function(t: Template) -> dict:
    (fn,) = [
        r["Properties"]
        for r in t.find_resources("AWS::Lambda::Function").values()
        if r["Properties"].get("Handler") == "handler.handler"
    ]
    return fn


def _rules(t: Template) -> list[dict]:
    return [r["Properties"]["EventPattern"] for r in t.find_resources("AWS::Events::Rule").values()]


def test_function_knows_repo_app_key_console_and_pr_checks(tpl):
    env = _function(tpl)["Environment"]["Variables"]
    assert env["REPO"] == "Specter099/demo"
    assert env["APP_KEY"] == DEFAULT_APP_KEY
    assert env["CONSOLE_URL"] == "https://console.example.com"
    assert json.loads(env["PR_CHECKS"]) == {f"demo-pr-{g}": g for g in ("unit", "synth-check", "lint")}


def test_rules_cover_execution_stage_approval_and_pr_builds(tpl):
    rules = _rules(tpl)
    pipeline_rule = next(r for r in rules if "CodePipeline Stage Execution State Change" in r["detail-type"])
    assert set(pipeline_rule["detail-type"]) == {
        "CodePipeline Pipeline Execution State Change",
        "CodePipeline Stage Execution State Change",
    }
    assert pipeline_rule["detail"] == {"pipeline": ["demo-pipeline"]}
    approval = next(r for r in rules if r["detail-type"] == ["CodePipeline Action Execution State Change"])
    assert approval["detail"]["type"] == {"category": ["Approval"]}
    build_rule = next(
        r for r in rules if r.get("source") == ["aws.codebuild"] and "build-status" not in r.get("detail", {})
    )
    assert sorted(build_rule["detail"]["project-name"]) == sorted(
        f"demo-pr-{g}" for g in ("unit", "synth-check", "lint")
    )


def test_reporter_reads_only_its_pipeline_its_builds_and_signs_with_the_app_key(tpl):
    assert_no_wildcard_resources(tpl)
    statements = [
        st
        for p in tpl.find_resources("AWS::IAM::Policy").values()
        if "CommitStatuses" in json.dumps(p["Properties"]["Roles"])
        for st in p["Properties"]["PolicyDocument"]["Statement"]
    ]
    actions = {a for st in statements for a in (st["Action"] if isinstance(st["Action"], list) else [st["Action"]])}
    assert actions == {
        "kms:Sign",
        "kms:DescribeKey",
        "kms:ListResourceTags",
        "codepipeline:GetPipelineExecution",
        "codepipeline:ListActionExecutions",
        "codebuild:BatchGetBuilds",
        # CDK's grant to send to the dead-letter queue
        "sqs:SendMessage",
        "sqs:GetQueueAttributes",
        "sqs:GetQueueUrl",
    }
    text = json.dumps(statements)
    assert ":000000000000:demo-pipeline\"" in text
    (kms,) = [st for st in statements if "kms:Sign" in st["Action"]]
    assert kms["Condition"] == {"ForAnyValue:StringEquals": {"kms:ResourceAliases": [DEFAULT_APP_KEY]}}


def _pr_sources(t):
    return [
        r["Properties"]["Source"]
        for r in t.find_resources("AWS::CodeBuild::Project").values()
        if r["Properties"].get("Name", "").startswith("demo-pr-")
    ]


def test_each_pr_check_reports_once_as_specter_gate(tpl):
    """The reporter posts specter/<gate>, so CodeBuild's own status is off: one status per check.
    (CodeBuild's cannot be renamed instead: with a custom context it posted "started" under it but
    the result under its default name, so the custom status never left pending.)"""
    sources = _pr_sources(tpl)
    assert sources
    assert all(s.get("ReportBuildStatus") in (False, "false") for s in sources)
    assert all("BuildStatusConfig" not in s for s in sources)


def test_without_the_reporter_codebuild_reports_pr_checks_itself():
    sources = _pr_sources(build(commit_statuses=False))
    assert sources
    assert all(s["ReportBuildStatus"] in (True, "true") for s in sources)
    contract.assert_pr_checks(build(commit_statuses=False), GATES, "demo")


def test_contract_rejects_a_pr_check_that_reports_twice(tpl):
    import copy

    raw = copy.deepcopy(tpl.to_json())
    for r in raw["Resources"].values():
        if r["Type"] == "AWS::CodeBuild::Project" and r["Properties"].get("Name", "").startswith("demo-pr-"):
            r["Properties"]["Source"]["ReportBuildStatus"] = True
    with pytest.raises(AssertionError, match="reports twice"):
        contract.assert_pr_checks(Template.from_json(raw), GATES, "demo")


def test_commit_statuses_can_be_turned_off():
    t = build(commit_statuses=False)
    assert not [r for r in t.find_resources("AWS::Lambda::Function").values() if r["Properties"].get("Handler") == "handler.handler"]


def test_without_pr_checks_there_is_no_build_rule():
    t = build(pull_request_checks=False)
    assert not [r for r in _rules(t) if r.get("source") == ["aws.codebuild"]]
    assert "PR_CHECKS" in _function(t)["Environment"]["Variables"]


def test_pr_checks_only():
    import aws_cdk as cdk

    from specter_pipeline import CommitStatusReporter

    stack = cdk.Stack(cdk.App(), "S", env=cdk.Environment(account="0" * 12, region="us-east-1"))
    CommitStatusReporter(stack, "R", repo="o/r", pipeline_name=None, pr_checks={"r-pr-lint": "lint"})
    rules = _rules(Template.from_stack(stack))
    assert [r["source"] for r in rules] == [["aws.codebuild"]]
    with pytest.raises(ValueError, match="nothing to report"):
        CommitStatusReporter(stack, "Empty", repo="o/r", pipeline_name=None)


def test_a_pr_check_cannot_take_the_pipeline_runs_status_name():
    import aws_cdk as cdk

    from specter_pipeline import CommitStatusReporter

    stack = cdk.Stack(cdk.App(), "S", env=cdk.Environment(account="0" * 12, region="us-east-1"))
    with pytest.raises(ValueError, match="cannot be named 'pipeline'"):
        CommitStatusReporter(
            stack, "R", repo="o/r", pipeline_name="p", pr_checks={"r-pr-pipeline": "pipeline"}
        )


def test_console_url_must_be_https():
    with pytest.raises(ValueError, match="https"):
        build(console_url="http://console.example.com")


def test_a_custom_app_key():
    t = build(status_app_key="alias/other")
    assert _function(t)["Environment"]["Variables"]["APP_KEY"] == "alias/other"
    with pytest.raises(ValueError, match="alias"):
        build(status_app_key="arn:aws:kms:us-east-1:000000000000:key/x")


# --- handler ----------------------------------------------------------------------------------


class FakeGitHub:
    def __init__(self) -> None:
        self.statuses: dict[str, list[dict]] = {}  # sha -> newest first
        self.posts: list[tuple[str, dict]] = []
        self.pulls: dict[str, str] = {}
        self.merged: dict[str, list[dict]] = {}  # sha -> the pull requests GitHub lists for it

    def __call__(self, method, path, body=None):
        if method == "GET" and (m := re.fullmatch(r"/repos/[^/]+/[^/]+/commits/(\w+)/statuses.*", path)):
            return [dict(s) for s in self.statuses.get(m.group(1), [])]
        if method == "GET" and (m := re.fullmatch(r"/repos/[^/]+/[^/]+/commits/(\w+)/pulls", path)):
            return self.merged.get(m.group(1), [])
        if method == "GET" and (m := re.fullmatch(r"/repos/[^/]+/[^/]+/pulls/(\d+)", path)):
            return {"head": {"sha": self.pulls[m.group(1)]}}
        if method == "POST" and (m := re.fullmatch(r"/repos/[^/]+/[^/]+/statuses/(\w+)", path)):
            self.statuses.setdefault(m.group(1), []).insert(0, dict(body))
            self.posts.append((m.group(1), body))
            return body
        raise AssertionError(f"unexpected {method} {path}")

    def state(self, sha=SHA) -> dict[str, str]:
        latest: dict[str, str] = {}
        for s in self.statuses.get(sha, []):
            latest.setdefault(s["context"], s["state"])
        return latest

    def description(self, context, sha=SHA) -> str:
        return next(s["description"] for s in self.statuses[sha] if s["context"] == context)


class FakePipeline:
    def __init__(self) -> None:
        self.revisions = {RUN: SHA, RUN2: SHA}
        self.actions: dict[str, list[dict]] = {RUN: [], RUN2: []}

    def get_pipeline_execution(self, pipelineName, pipelineExecutionId):
        return {
            "pipelineExecution": {
                "artifactRevisions": [{"name": "Source", "revisionId": self.revisions[pipelineExecutionId]}]
            }
        }

    def get_paginator(self, _name):
        fake = self

        class _P:
            def paginate(self, pipelineName, filter):
                yield {"actionExecutionDetails": fake.actions[filter["pipelineExecutionId"]]}

        return _P()


class FakeBuilds:
    def __init__(self) -> None:
        self.builds: dict[str, dict] = {}

    def batch_get_builds(self, ids):
        return {"builds": [self.builds[i] for i in ids]}


@pytest.fixture
def gh(monkeypatch):
    fake = FakeGitHub()
    pipeline, builds = FakePipeline(), FakeBuilds()
    monkeypatch.setattr(h, "github", fake)
    monkeypatch.setattr(h, "_github_token", lambda: "t")
    monkeypatch.setattr(h, "_client", lambda name: {"codepipeline": pipeline, "codebuild": builds}[name])
    monkeypatch.setenv("REPO", "Specter099/demo")
    monkeypatch.setenv("APP_KEY", "alias/k")
    monkeypatch.setenv("CONSOLE_URL", "https://console.example.com")
    monkeypatch.setenv("PR_CHECKS", json.dumps({"demo-pr-lint": "lint"}))
    fake.pipeline, fake.builds = pipeline, builds
    return fake


def pipeline_event(state, run=RUN):
    return {
        "source": "aws.codepipeline",
        "region": "us-east-1",
        "detail-type": "CodePipeline Pipeline Execution State Change",
        "detail": {"pipeline": "demo-pipeline", "execution-id": run, "state": state},
    }


def stage_event(stage, state, run=RUN):
    event = pipeline_event(state, run)
    event["detail-type"] = "CodePipeline Stage Execution State Change"
    event["detail"]["stage"] = stage
    return event


def approval_event(state, run=RUN):
    event = stage_event("Deploy", state, run)
    event["detail-type"] = "CodePipeline Action Execution State Change"
    event["detail"].update(action="Approve-Deploy", type={"category": "Approval"})
    return event


def action(stage, name, status, category="Build", **output):
    return {
        "stageName": stage,
        "actionName": name,
        "status": status,
        "input": {"actionTypeId": {"category": category}},
        "output": {"executionResult": output},
    }


def test_a_successful_deploy_ends_all_green_and_links_the_console(gh):
    h.handler(pipeline_event("STARTED"))
    for stage in ("Source", "Build", "Deploy"):
        h.handler(stage_event(stage, "STARTED"))
    assert set(gh.state().values()) == {"pending"}
    for stage in ("Source", "Build", "Deploy"):
        h.handler(stage_event(stage, "SUCCEEDED"))
    h.handler(pipeline_event("SUCCEEDED"))
    assert gh.state() == {
        "specter/pipeline": "success",
        "specter/pipeline/Source": "success",
        "specter/pipeline/Build": "success",
        "specter/pipeline/Deploy": "success",
    }
    assert all(b["target_url"] == "https://console.example.com/#pipeline/demo-pipeline" for _, b in gh.posts)
    assert gh.description("specter/pipeline").endswith("[run 11111111]")


def test_a_late_pending_does_not_undo_a_result(gh):
    h.handler(stage_event("Build", "SUCCEEDED"))
    h.handler(stage_event("Build", "STARTED"))  # delivered out of order
    assert gh.state()["specter/pipeline/Build"] == "success"


def test_a_late_stage_start_keeps_the_approval_wait(gh):
    """Seen live: the approval's STARTED arrived 4 s before its stage's, which said "Running"."""
    h.handler(approval_event("STARTED"))
    h.handler(stage_event("Deploy", "STARTED"))
    assert gh.description("specter/pipeline/Deploy").startswith("Waiting for approval")


def test_a_lost_execution_start_is_covered_by_the_first_stage(gh):
    h.handler(stage_event("Source", "SUCCEEDED"))
    assert gh.state()["specter/pipeline"] == "pending"
    h.handler(pipeline_event("SUCCEEDED"))
    h.handler(stage_event("Deploy", "SUCCEEDED"))  # late: must not reopen the run
    assert gh.state()["specter/pipeline"] == "success"


def test_a_retry_goes_back_to_pending(gh):
    gh.pipeline.actions[RUN] = [action("Build", "Synth", "Failed")]
    h.handler(stage_event("Build", "FAILED"))
    assert gh.state()["specter/pipeline/Build"] == "failure"
    h.handler(stage_event("Build", "RESUMED"))
    assert gh.state()["specter/pipeline/Build"] == "pending"


def test_a_failed_stage_names_the_action_and_its_message(gh):
    gh.pipeline.actions[RUN] = [
        action("Gates", "Gate-lint", "Succeeded"),
        action("Gates", "Gate-unit", "Failed", errorDetails={"message": "Build terminated with state: FAILED"}),
    ]
    h.handler(stage_event("Gates", "FAILED"))
    h.handler(pipeline_event("FAILED"))
    assert gh.state() == {"specter/pipeline/Gates": "failure", "specter/pipeline": "failure"}
    assert gh.description("specter/pipeline").startswith("Gate-unit failed: Build terminated")


def test_approval_waits_then_a_rejection_fails_the_deploy(gh):
    h.handler(stage_event("Deploy", "STARTED"))
    h.handler(approval_event("STARTED"))
    assert gh.state()["specter/pipeline/Deploy"] == "pending"
    assert gh.description("specter/pipeline/Deploy").startswith("Waiting for approval")
    gh.pipeline.actions[RUN] = [action("Deploy", "Approve-Deploy", "Failed", category="Approval")]
    h.handler(approval_event("FAILED"))  # leaves it to the stage
    h.handler(stage_event("Deploy", "FAILED"))
    h.handler(pipeline_event("FAILED"))
    assert gh.state()["specter/pipeline/Deploy"] == "failure"
    assert "approval rejected or expired" in gh.description("specter/pipeline")


@pytest.mark.parametrize(
    ("state", "text"),
    [("SUPERSEDED", "Superseded"), ("STOPPED", "Stopped"), ("CANCELED", "Cancelled")],
)
def test_a_run_that_ends_early_leaves_nothing_pending(gh, state, text):
    gh.pipeline.actions[RUN] = [action("Source", "Source", "Succeeded"), action("Deploy", "Approve-Deploy", "InProgress", "Approval")]
    h.handler(pipeline_event("STARTED"))
    h.handler(stage_event("Source", "STARTED"))  # its SUCCEEDED event was lost
    h.handler(stage_event("Deploy", "STARTED"))
    h.handler(pipeline_event(state))
    assert gh.state() == {
        "specter/pipeline": "error",
        "specter/pipeline/Source": "success",
        "specter/pipeline/Deploy": "error",
    }
    assert gh.description("specter/pipeline").startswith(text)
    assert gh.description("specter/pipeline/Deploy").startswith("Did not finish")


def test_an_older_run_ending_does_not_hide_a_newer_run_of_the_same_commit(gh):
    """Self-mutation restarts the execution on the same commit; the old one then stops."""
    h.handler(pipeline_event("STARTED", RUN))
    h.handler(pipeline_event("STARTED", RUN2))
    h.handler(pipeline_event("STOPPED", RUN))
    assert gh.state()["specter/pipeline"] == "pending"
    assert gh.description("specter/pipeline").endswith("[run 99999999]")


def test_a_new_run_replaces_an_old_failure(gh):
    h.handler(pipeline_event("FAILED", RUN))
    h.handler(pipeline_event("STARTED", RUN2))
    assert gh.state()["specter/pipeline"] == "pending"


STAGES = ("Source", "Build", "UpdatePipeline", "Gates", "Deploy")
DEPLOYED = {"specter/pipeline": "success"} | {f"specter/pipeline/{s}": "success" for s in STAGES}
APPROVAL = ("Deploy", "Approve-Deploy")


def _until_approval(gh, run):
    """The run's events up to its approval, and its actions so far."""
    h.handler(pipeline_event("STARTED", run))
    for stage in STAGES[:-1]:
        h.handler(stage_event(stage, "STARTED", run))
        h.handler(stage_event(stage, "SUCCEEDED", run))
        gh.pipeline.actions[run].append(action(stage, stage, "Succeeded"))
    h.handler(stage_event("Deploy", "STARTED", run))
    h.handler(approval_event("STARTED", run))
    gh.pipeline.actions[run].append(action(*APPROVAL, "InProgress", "Approval"))


def _deploy(gh, run):
    _until_approval(gh, run)
    gh.pipeline.actions[run][-1]["status"] = "Succeeded"
    h.handler(approval_event("SUCCEEDED", run))
    gh.pipeline.actions[run].append(action("Deploy", "Deploy-app", "Succeeded"))
    h.handler(stage_event("Deploy", "SUCCEEDED", run))
    h.handler(pipeline_event("SUCCEEDED", run))


HEAD = "c" * 40


@pytest.fixture
def pr(gh):
    """SHA is the squash merge of a pull request whose last commit is HEAD."""
    gh.merged[SHA] = [{"merged_at": "2026-12-28T00:00:00Z", "merge_commit_sha": SHA, "head": {"sha": HEAD}}]
    return gh


def _told(gh):
    return [(b["context"], b["state"]) for sha, b in gh.posts if sha == HEAD]


def test_the_merged_pull_request_hears_of_its_approval_and_deploy(pr):
    _until_approval(pr, RUN)
    assert _told(pr) == [("specter/merged/approval", "pending")]
    pr.pipeline.actions[RUN][-1]["status"] = "Succeeded"
    h.handler(approval_event("SUCCEEDED"))
    assert _told(pr)[1:] == [("specter/merged/approval", "success")]
    h.handler(pipeline_event("SUCCEEDED"))
    assert _told(pr)[2:] == [("specter/merged/deploy", "success")]
    h.handler(pipeline_event("SUCCEEDED"))  # delivered twice, told once
    assert len(_told(pr)) == 3


def test_the_merged_pull_request_hears_of_a_rejection(pr):
    _until_approval(pr, RUN)
    pr.pipeline.actions[RUN][-1]["status"] = "Failed"
    h.handler(approval_event("FAILED"))
    h.handler(pipeline_event("FAILED"))
    assert pr.state(HEAD) == {"specter/merged/approval": "failure", "specter/merged/deploy": "failure"}
    assert "approval rejected or expired" in pr.description("specter/merged/deploy", HEAD)


@pytest.mark.parametrize("state", ["SUPERSEDED", "STOPPED", "CANCELED"])
def test_the_merged_pull_request_hears_of_a_run_that_did_not_finish(pr, state):
    _until_approval(pr, RUN)
    h.handler(pipeline_event(state))
    assert pr.state(HEAD) == {"specter/merged/approval": "error", "specter/merged/deploy": "error"}


def test_the_merged_pull_request_hears_only_of_the_run_that_counts(pr):
    """A pipeline that updates itself runs twice on one commit."""
    h.handler(pipeline_event("STARTED", RUN))
    h.handler(pipeline_event("STARTED", RUN2))
    h.handler(pipeline_event("SUPERSEDED", RUN))
    assert _told(pr) == []
    _deploy(pr, RUN2)
    told = _told(pr)
    assert told[-1] == ("specter/merged/deploy", "success")
    _until_approval(pr, RUN)
    h.handler(pipeline_event("FAILED", RUN))
    assert _told(pr) == told


def test_only_the_pull_request_that_made_the_commit_is_told(gh):
    gh.merged[SHA] = [
        {"merged_at": None, "merge_commit_sha": SHA, "head": {"sha": HEAD}},  # open, contains it
        {"merged_at": "2026-12-28T00:00:00Z", "merge_commit_sha": NEWER, "head": {"sha": HEAD}},
    ]
    _deploy(gh, RUN)
    assert _told(gh) == []


def test_a_result_the_pull_request_did_not_get_is_sent_on_the_retry(pr, monkeypatch):
    _until_approval(pr, RUN)

    def limited(method, path, body=None):
        if method == "POST" and body["context"] == "specter/merged/deploy":
            raise urllib.error.HTTPError(path, 429, "x", {}, None)
        return pr(method, path, body)

    monkeypatch.setattr(h, "github", limited)
    with pytest.raises(urllib.error.HTTPError):
        h.handler(pipeline_event("SUCCEEDED"))
    monkeypatch.setattr(h, "github", pr)
    h.handler(pipeline_event("SUCCEEDED"))
    assert pr.state(HEAD) == {"specter/merged/approval": "success", "specter/merged/deploy": "success"}


def test_a_deployed_commit_stays_deployed_when_its_second_run_is_rejected(gh):
    """Seen live (tesla-site bc8a7eb): self-mutation started a second run, the first deployed, the
    second was rejected at approval, and the live commit said "failure"."""
    h.handler(pipeline_event("STARTED", RUN))
    h.handler(stage_event("Gates", "STARTED", RUN))
    h.handler(pipeline_event("STARTED", RUN2))
    _deploy(gh, RUN)
    assert gh.state() == DEPLOYED
    posted = len(gh.posts)
    h.handler(stage_event("Deploy", "STARTED", RUN2))
    h.handler(approval_event("STARTED", RUN2))
    assert gh.state() == DEPLOYED  # not "Waiting for approval"
    gh.pipeline.actions[RUN2] = [action("Gates", "g", "Succeeded"), action(*APPROVAL, "Failed", "Approval")]
    h.handler(approval_event("FAILED", RUN2))
    h.handler(stage_event("Deploy", "FAILED", RUN2))
    h.handler(pipeline_event("FAILED", RUN2))
    assert gh.state() == DEPLOYED
    assert len(gh.posts) == posted


@pytest.mark.parametrize("end", ["SUPERSEDED", "STOPPED", "CANCELED", "FAILED"])
def test_a_deploy_replaces_what_the_other_run_said_meanwhile(gh, end):
    """The second run was in Gates when the first one deployed; how it ends does not matter."""
    _until_approval(gh, RUN)
    h.handler(pipeline_event("STARTED", RUN2))
    h.handler(stage_event("Gates", "STARTED", RUN2))
    assert gh.state()["specter/pipeline/Gates"] == "pending"
    gh.pipeline.actions[RUN].append(action("Deploy", "Deploy-app", "Succeeded"))
    h.handler(stage_event("Deploy", "SUCCEEDED", RUN))
    h.handler(pipeline_event("SUCCEEDED", RUN))
    assert gh.state() == DEPLOYED
    gh.pipeline.actions[RUN2] = [action("Gates", "unit", "Failed")]
    h.handler(stage_event("Gates", "FAILED", RUN2))
    h.handler(pipeline_event(end, RUN2))
    assert gh.state() == DEPLOYED


def test_a_second_run_that_breaks_the_deploy_says_so(gh):
    _deploy(gh, RUN)
    gh.pipeline.actions[RUN2] = [action("Deploy", "Deploy-app", "Failed", errorDetails={"message": "boom"})]
    h.handler(stage_event("Deploy", "FAILED", RUN2))
    h.handler(pipeline_event("FAILED", RUN2))
    assert gh.state()["specter/pipeline"] == gh.state()["specter/pipeline/Deploy"] == "failure"
    h.handler(stage_event("Deploy", "RESUMED", RUN2))
    assert gh.state()["specter/pipeline/Deploy"] == "pending"
    h.handler(stage_event("Deploy", "SUCCEEDED", RUN2))
    h.handler(pipeline_event("SUCCEEDED", RUN2))
    assert gh.state() == DEPLOYED


def test_a_deploy_stopped_halfway_is_not_hidden_by_a_later_run(gh):
    _deploy(gh, RUN)
    gh.pipeline.actions[RUN2] = [action("Deploy", "Deploy-app", "Abandoned")]
    h.handler(pipeline_event("STOPPED", RUN2))
    assert gh.state()["specter/pipeline"] == "error"
    third = "33333333-2222-3333-4444-555555555555"
    gh.pipeline.revisions[third], gh.pipeline.actions[third] = SHA, []
    h.handler(pipeline_event("STARTED", third))
    assert gh.state()["specter/pipeline"] == "pending"


def test_a_pending_that_raced_the_deploy_is_undone(gh):
    """The second run's event read the statuses just before the first run's success was posted."""
    _deploy(gh, RUN)
    for context in ("specter/pipeline", "specter/pipeline/Deploy"):
        gh.statuses[SHA].insert(
            0, {"context": context, "state": "pending", "description": h.describe("Running", RUN2)}
        )
    h.handler(pipeline_event("SUPERSEDED", RUN2))
    assert gh.state() == DEPLOYED
    assert gh.description("specter/pipeline").endswith("[run 11111111]")


def test_a_stage_only_the_second_run_has_does_not_stay_pending(gh):
    h.handler(stage_event("Assets", "STARTED", RUN2))
    _deploy(gh, RUN)
    h.handler(pipeline_event("SUPERSEDED", RUN2))
    assert gh.state() == DEPLOYED | {"specter/pipeline/Assets": "error"}


def test_a_failed_run_does_not_hide_one_that_goes_on(gh):
    h.handler(pipeline_event("STARTED", RUN))
    h.handler(pipeline_event("STARTED", RUN2))
    h.handler(pipeline_event("FAILED", RUN))
    assert gh.state()["specter/pipeline"] == "pending"
    h.handler(stage_event("Gates", "STARTED", RUN))  # late
    h.handler(pipeline_event("FAILED", RUN2))
    assert gh.state()["specter/pipeline"] == "failure"


def test_an_event_that_arrives_after_its_run_ended_posts_no_pending(gh, monkeypatch):
    ended = {"artifactRevisions": [{"revisionId": SHA}], "status": "Stopped"}
    monkeypatch.setattr(h, "execution", lambda *_: ended)
    h.handler(pipeline_event("STARTED"))
    h.handler(stage_event("Gates", "STARTED"))
    h.handler(approval_event("STARTED"))
    assert gh.posts == []
    h.handler(stage_event("Gates", "SUCCEEDED"))
    assert gh.state() == {"specter/pipeline/Gates": "success"}


def test_an_execution_without_a_commit_is_skipped(gh):
    gh.pipeline.revisions[RUN] = "not-a-commit"
    h.handler(pipeline_event("STARTED"))
    assert gh.posts == []


def test_descriptions_fit_githubs_limit():
    text = h.describe("x " * 200, RUN)
    assert len(text) <= h.MAX_DESCRIPTION and text.endswith("[run 11111111]")


def build_event(status, build_id="demo-pr-lint:abcdef12-0000"):
    return {
        "source": "aws.codebuild",
        "region": "us-east-1",
        "detail-type": "CodeBuild Build State Change",
        "detail": {
            "project-name": build_id.split(":")[0],
            "build-status": status,
            "build-id": f"arn:aws:codebuild:us-east-1:000000000000:build/{build_id}",
        },
    }


def _build(**kw):
    return {"id": "demo-pr-lint:abcdef12-0000", "sourceVersion": "pr/7", **kw}


def test_a_pr_check_reports_under_its_gate_name(gh):
    gh.pulls["7"] = SHA
    gh.builds.builds["arn:aws:codebuild:us-east-1:000000000000:build/demo-pr-lint:abcdef12-0000"] = _build()
    h.handler(build_event("IN_PROGRESS"))
    assert gh.state() == {"specter/lint": "pending"}
    gh.builds.builds["arn:aws:codebuild:us-east-1:000000000000:build/demo-pr-lint:abcdef12-0000"] = _build(
        resolvedSourceVersion=SHA, phases=[{"phaseType": "BUILD", "phaseStatus": "FAILED"}]
    )
    h.handler(build_event("FAILED"))
    assert gh.state() == {"specter/lint": "failure"}
    assert gh.description("specter/lint").startswith("Failed in build")
    assert "codebuild/projects/demo-pr-lint/build/" in gh.posts[-1][1]["target_url"]


@pytest.mark.parametrize("status", ["STOPPED", "TIMED_OUT", "FAULT"])
def test_a_pr_check_that_does_not_finish_is_an_error(gh, status):
    gh.builds.builds["arn:aws:codebuild:us-east-1:000000000000:build/demo-pr-lint:abcdef12-0000"] = _build(
        resolvedSourceVersion=NEWER
    )
    h.handler(build_event(status))
    assert gh.state(NEWER) == {"specter/lint": "error"}


def test_builds_of_other_projects_are_ignored(gh):
    h.handler(build_event("SUCCEEDED", "someone-else:1"))
    assert gh.posts == []


class FakeKms:
    class NotFoundException(Exception):
        pass

    exceptions = types.SimpleNamespace(NotFoundException=NotFoundException)

    def __init__(self, exists=True, tagged=True):
        self.exists, self.tagged, self.signed = exists, tagged, []

    def describe_key(self, KeyId):
        if not self.exists:
            raise self.NotFoundException
        return {"KeyMetadata": {"KeyId": "k-1"}}

    def list_resource_tags(self, KeyId):
        return {"Tags": [{"TagKey": "GitHubAppId", "TagValue": "4242"}] if self.tagged else []}

    def sign(self, KeyId, Message, MessageType, SigningAlgorithm):
        assert (KeyId, MessageType, SigningAlgorithm) == ("alias/k", "RAW", "RSASSA_PKCS1_V1_5_SHA_256")
        self.signed.append(Message)
        return {"Signature": b"sig"}


@pytest.fixture
def app(monkeypatch):
    kms = FakeKms()
    monkeypatch.setattr(h, "_client", lambda name: kms)
    monkeypatch.setattr(h, "_app_id", None)
    monkeypatch.setattr(h, "_token", None)
    monkeypatch.setenv("APP_KEY", "alias/k")
    monkeypatch.setenv("REPO", "Specter099/demo")
    return kms


def _decode(part: str) -> dict:
    import base64

    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


def test_the_app_jwt_is_signed_by_kms_with_the_tagged_app_id(app):
    jwt = h.app_jwt(now=1_000_000)
    header, claims, signature = jwt.split(".")
    assert _decode(header) == {"alg": "RS256", "typ": "JWT"}
    assert _decode(claims) == {"iat": 999_940, "exp": 1_000_540, "iss": "4242"}
    assert app.signed == [f"{header}.{claims}".encode()] and signature == "c2ln"


def test_the_installation_token_is_for_this_repo_and_statuses_only_and_cached(app, monkeypatch):
    calls = []

    def request(method, path, auth, body=None):
        calls.append((method, path, body))
        if path == "/repos/Specter099/demo/installation":
            return {"id": 7}
        return {"token": "ghs_x"}

    monkeypatch.setattr(h, "_request", request)
    assert h._github_token() == "ghs_x"
    assert h._github_token() == "ghs_x"
    assert calls == [
        ("GET", "/repos/Specter099/demo/installation", None),
        (
            "POST",
            "/app/installations/7/access_tokens",
            {"repositories": ["demo"], "permissions": {"statuses": "write", "pull_requests": "read"}},
        ),
    ]


@pytest.mark.parametrize("kms", [FakeKms(exists=False), FakeKms(tagged=False)])
def test_no_app_key_means_no_statuses_and_no_retry(app, monkeypatch, kms):
    monkeypatch.setattr(h, "_client", lambda name: kms)
    monkeypatch.setattr(h, "github", lambda *a, **k: pytest.fail("posted without an app"))
    h.handler(pipeline_event("STARTED"))  # returns quietly


def test_an_app_not_installed_on_the_repo_is_not_set_up(app, monkeypatch):
    import urllib.error

    def request(method, path, auth, body=None):
        raise urllib.error.HTTPError(path, 404, "Not Found", {}, None)

    monkeypatch.setattr(h, "_request", request)
    with pytest.raises(h.NotSetUp, match="not installed on Specter099/demo"):
        h._github_token()


@pytest.mark.parametrize(
    "code,headers,body,retried",
    [
        (429, {}, b"", True),
        (403, {"Retry-After": "60"}, b"", True),
        (403, {"X-RateLimit-Remaining": "0"}, b"", True),
        (403, {}, b"You have exceeded a secondary rate limit.", True),
        (500, {}, b"", True),
        (403, {"X-RateLimit-Remaining": "4999"}, b"Resource not accessible by integration", False),
        (422, {}, b"Validation Failed", False),
    ],
)
def test_a_rate_limit_is_retried_and_a_refusal_is_dropped(app, monkeypatch, code, headers, body, retried):
    import email.message
    import io
    import urllib.error

    message = email.message.Message()  # what urllib gives: header names in any case
    for name, value in headers.items():
        message[name] = value

    def request(method, path, auth, body_=None):
        raise urllib.error.HTTPError(path, code, "x", message, io.BytesIO(body))

    monkeypatch.setattr(h, "_github_token", lambda: "t")
    monkeypatch.setattr(h, "_request", request)
    if retried:
        with pytest.raises(urllib.error.HTTPError):
            h.github("POST", "/x", {})
    else:
        assert h.github("POST", "/x", {}) is None


# --- when GitHub does not take the request ------------------------------------------------------


class FlakyGitHub:
    """The API behind ``_request``: answers with these errors, one per status or commit call, then
    normally. Hands out a new token (ghs_1, ghs_2, ...) each time one is asked for."""

    def __init__(self, *errors):
        self.errors, self.tokens, self.used = list(errors), 0, []

    def __call__(self, method, path, auth, body=None):
        if path.endswith("/installation"):
            return {"id": 7}
        if path.endswith("/access_tokens"):
            self.tokens += 1
            return {"token": f"ghs_{self.tokens}"}
        self.used.append(auth)
        if self.errors:
            code, headers, text = self.errors.pop(0)
            message = email.message.Message()
            for key, value in headers.items():
                message[key] = value
            raise urllib.error.HTTPError(path, code, "x", message, io.BytesIO(text))
        return {"ok": True}


def test_an_expired_token_is_replaced_and_the_request_sent_again(app, monkeypatch):
    fake = FlakyGitHub((401, {}, b"Bad credentials"))
    monkeypatch.setattr(h, "_request", fake)
    assert h.github("POST", "/x", {}) == {"ok": True}
    assert fake.used == ["ghs_1", "ghs_2"]


def test_a_token_refused_twice_is_retried_later_and_not_kept(app, monkeypatch):
    monkeypatch.setattr(h, "_request", FlakyGitHub((401, {}, b"no"), (401, {}, b"no")))
    with pytest.raises(urllib.error.HTTPError, match="401"):
        h.github("POST", "/x", {})
    assert h._token is None


def test_an_event_run_again_after_a_rate_limit_posts_what_was_missing_once(gh, monkeypatch):
    """The run's result was posted, then GitHub limited the stage's. Lambda runs the event again."""
    h.handler(pipeline_event("STARTED"))
    h.handler(stage_event("Gates", "STARTED"))
    gh.pipeline.actions[RUN] = [action("Gates", "unit", "Failed")]
    posted = len(gh.posts)

    def limited(method, path, body=None):
        if method == "POST" and body["context"] == "specter/pipeline/Gates":
            raise urllib.error.HTTPError(path, 429, "x", {}, None)
        return gh(method, path, body)

    monkeypatch.setattr(h, "github", limited)
    with pytest.raises(urllib.error.HTTPError):
        h.handler(pipeline_event("FAILED"))
    assert gh.state()["specter/pipeline/Gates"] == "pending"
    monkeypatch.setattr(h, "github", gh)
    h.handler(pipeline_event("FAILED"))
    assert gh.state() == {"specter/pipeline": "failure", "specter/pipeline/Gates": "failure"}
    assert [b["context"] for _, b in gh.posts[posted:]] == ["specter/pipeline", "specter/pipeline/Gates"]


def test_the_setup_script_wraps_the_key_the_way_kms_unwraps_it():
    """RSA_AES_KEY_WRAP_SHA_256: RSA-OAEP(SHA-256) of an AES key, then AES-KWP of the PKCS#8 key."""
    pytest.importorskip("cryptography")
    import importlib.util
    import pathlib

    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa
    from cryptography.hazmat.primitives.keywrap import aes_key_unwrap_with_padding

    path = pathlib.Path(__file__).parent.parent / "scripts" / "create_status_app.py"
    spec = importlib.util.spec_from_file_location("create_status_app", path)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)

    app_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = app_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()
    ).decode()  # GitHub hands out "BEGIN RSA PRIVATE KEY"
    wrapping = rsa.generate_private_key(public_exponent=65537, key_size=4096)
    der = wrapping.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    blob = script.wrap_for_kms(pem, der)
    aes = wrapping.decrypt(
        blob[:512], padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)
    )
    material = aes_key_unwrap_with_padding(aes, blob[512:])
    assert material == app_key.private_bytes(
        serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    manifest = script.manifest("n", "http://127.0.0.1:1/callback", "https://github.com/o")
    assert manifest["default_permissions"] == {"statuses": "write", "pull_requests": "read"}
    assert manifest["hook_attributes"]["active"] is False and manifest["public"] is False


# --- contract ---------------------------------------------------------------------------------


def test_the_contract_checks_the_reporter(tpl):
    from specter_pipeline.testing import assert_commit_statuses

    assert_commit_statuses(tpl, "demo")
    with pytest.raises(AssertionError, match="no commit-status function"):
        assert_commit_statuses(build(commit_statuses=False), "demo")
    raw = tpl.to_json()
    for rule in [r for r in raw["Resources"].values() if r["Type"] == "AWS::Events::Rule"]:
        if rule["Properties"]["EventPattern"].get("source") == ["aws.codebuild"]:
            rule["Properties"]["State"] = "DISABLED"
    with pytest.raises(AssertionError, match="PR checks not reported"):
        assert_commit_statuses(Template.from_json(raw), "demo")


# --- the pipeline's own update --------------------------------------------------------------


def update_approval(state):
    event = approval_event(state)
    event["detail"].update(stage="UpdatePipeline", action="Approve-pipeline-update")
    return event


def test_a_pipeline_update_says_so_and_leaves_the_deploys_approval_open(pr):
    h.handler(pipeline_event("STARTED"))
    h.handler(stage_event("UpdatePipeline", "STARTED"))
    h.handler(update_approval("STARTED"))
    assert pr.description("specter/pipeline/UpdatePipeline").startswith("Waiting for approval to update the pipeline")
    assert pr.description("specter/merged/approval", HEAD).startswith("Waiting for approval to update the pipeline")
    h.handler(update_approval("SUCCEEDED"))
    assert pr.description("specter/pipeline/UpdatePipeline").startswith("Approved, updating the pipeline")
    assert pr.state(HEAD) == {"specter/merged/approval": "pending"}  # the deploy is not approved yet
    h.handler(approval_event("STARTED"))
    assert pr.description("specter/merged/approval", HEAD).startswith("Waiting for approval [")
    h.handler(approval_event("SUCCEEDED"))
    assert pr.state(HEAD) == {"specter/merged/approval": "success"}


def test_a_skipped_pipeline_update_is_green(gh):
    h.handler(stage_event("UpdatePipeline", "SKIPPED"))
    assert gh.state()["specter/pipeline/UpdatePipeline"] == "success"
    assert gh.description("specter/pipeline/UpdatePipeline").startswith("Skipped: the pipeline did not change")


def test_a_skipped_update_stays_green_when_the_run_later_fails(gh):
    h.handler(stage_event("UpdatePipeline", "STARTED"))
    gh.pipeline.actions[RUN] = [
        action("Source", "Source", "Succeeded"), action("Build", "Synth", "Succeeded"),
        action("Gates", "Gate-unit", "Failed"),
    ]
    h.handler(stage_event("Gates", "FAILED"))
    h.handler(pipeline_event("FAILED"))
    assert gh.state()["specter/pipeline/UpdatePipeline"] == "success"
    assert gh.state()["specter/pipeline"] == "failure"
