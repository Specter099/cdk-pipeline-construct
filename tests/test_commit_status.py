"""Commit statuses: the reporter's resources, and the handler's state machine against a fake GitHub."""

import json
import re
import sys
import types

import pytest
from aws_cdk.assertions import Template

from specter_pipeline import DEFAULT_TOKEN_SECRET
from specter_pipeline.testing import assert_no_wildcard_resources

sys.modules.setdefault("boto3", types.SimpleNamespace(client=lambda name: None))
from test_pipeline import build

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


def test_function_knows_repo_secret_console_and_pr_checks(tpl):
    env = _function(tpl)["Environment"]["Variables"]
    assert env["REPO"] == "Specter099/demo"
    assert env["TOKEN_SECRET"] == DEFAULT_TOKEN_SECRET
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


def test_reporter_reads_only_its_pipeline_its_builds_and_the_secret(tpl):
    assert_no_wildcard_resources(tpl)
    statements = [
        st
        for p in tpl.find_resources("AWS::IAM::Policy").values()
        if "CommitStatuses" in json.dumps(p["Properties"]["Roles"])
        for st in p["Properties"]["PolicyDocument"]["Statement"]
    ]
    actions = {a for st in statements for a in (st["Action"] if isinstance(st["Action"], list) else [st["Action"]])}
    assert actions == {
        "secretsmanager:GetSecretValue",
        "secretsmanager:DescribeSecret",
        "codepipeline:GetPipelineExecution",
        "codepipeline:ListActionExecutions",
        "codebuild:BatchGetBuilds",
    }
    text = json.dumps(statements)
    assert ":000000000000:demo-pipeline\"" in text and f"secret:{DEFAULT_TOKEN_SECRET}-??????" in text


def test_pr_checks_report_under_codebuilds_own_name(tpl):
    """With a custom context CodeBuild posted "started" under it but the result under its default
    name, so every PR kept statuses that never finished. The reporter posts specter/<gate>."""
    sources = [
        r["Properties"]["Source"]
        for r in tpl.find_resources("AWS::CodeBuild::Project").values()
        if r["Properties"].get("Name", "").startswith("demo-pr-")
    ]
    assert sources
    assert all(s["ReportBuildStatus"] and "BuildStatusConfig" not in s for s in sources)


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


def test_console_url_must_be_https():
    with pytest.raises(ValueError, match="https"):
        build(console_url="http://console.example.com")


def test_a_custom_secret_name():
    t = build(status_token_secret="other/token")
    assert _function(t)["Environment"]["Variables"]["TOKEN_SECRET"] == "other/token"


# --- handler ----------------------------------------------------------------------------------


class FakeGitHub:
    def __init__(self) -> None:
        self.statuses: dict[str, list[dict]] = {}  # sha -> newest first
        self.posts: list[tuple[str, dict]] = []
        self.pulls: dict[str, str] = {}

    def __call__(self, method, path, body=None):
        if method == "GET" and (m := re.fullmatch(r"/repos/[^/]+/[^/]+/commits/(\w+)/statuses.*", path)):
            return [dict(s) for s in self.statuses.get(m.group(1), [])]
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
    monkeypatch.setenv("TOKEN_SECRET", "s")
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
        "specter/deploy": "success",
        "specter/deploy/Source": "success",
        "specter/deploy/Build": "success",
        "specter/deploy/Deploy": "success",
    }
    assert all(b["target_url"] == "https://console.example.com/#pipeline/demo-pipeline" for _, b in gh.posts)
    assert gh.description("specter/deploy").endswith("[run 11111111]")


def test_a_late_pending_does_not_undo_a_result(gh):
    h.handler(stage_event("Build", "SUCCEEDED"))
    h.handler(stage_event("Build", "STARTED"))  # delivered out of order
    assert gh.state()["specter/deploy/Build"] == "success"


def test_a_retry_goes_back_to_pending(gh):
    gh.pipeline.actions[RUN] = [action("Build", "Synth", "Failed")]
    h.handler(stage_event("Build", "FAILED"))
    assert gh.state()["specter/deploy/Build"] == "failure"
    h.handler(stage_event("Build", "RESUMED"))
    assert gh.state()["specter/deploy/Build"] == "pending"


def test_a_failed_stage_names_the_action_and_its_message(gh):
    gh.pipeline.actions[RUN] = [
        action("Gates", "Gate-lint", "Succeeded"),
        action("Gates", "Gate-unit", "Failed", errorDetails={"message": "Build terminated with state: FAILED"}),
    ]
    h.handler(stage_event("Gates", "FAILED"))
    h.handler(pipeline_event("FAILED"))
    assert gh.state() == {"specter/deploy/Gates": "failure", "specter/deploy": "failure"}
    assert gh.description("specter/deploy").startswith("Gate-unit failed: Build terminated")


def test_approval_waits_then_a_rejection_fails_the_deploy(gh):
    h.handler(stage_event("Deploy", "STARTED"))
    h.handler(approval_event("STARTED"))
    assert gh.state()["specter/deploy/Deploy"] == "pending"
    assert gh.description("specter/deploy/Deploy").startswith("Waiting for approval")
    gh.pipeline.actions[RUN] = [action("Deploy", "Approve-Deploy", "Failed", category="Approval")]
    h.handler(approval_event("FAILED"))  # leaves it to the stage
    h.handler(stage_event("Deploy", "FAILED"))
    h.handler(pipeline_event("FAILED"))
    assert gh.state()["specter/deploy/Deploy"] == "failure"
    assert "approval rejected or expired" in gh.description("specter/deploy")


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
        "specter/deploy": "error",
        "specter/deploy/Source": "success",
        "specter/deploy/Deploy": "error",
    }
    assert gh.description("specter/deploy").startswith(text)
    assert gh.description("specter/deploy/Deploy").startswith("Did not finish")


def test_an_older_run_ending_does_not_hide_a_newer_run_of_the_same_commit(gh):
    """Self-mutation restarts the execution on the same commit; the old one then stops."""
    h.handler(pipeline_event("STARTED", RUN))
    h.handler(pipeline_event("STARTED", RUN2))
    h.handler(pipeline_event("STOPPED", RUN))
    assert gh.state()["specter/deploy"] == "pending"
    assert gh.description("specter/deploy").endswith("[run 99999999]")


def test_a_new_run_replaces_an_old_result(gh):
    h.handler(pipeline_event("SUCCEEDED", RUN))
    h.handler(pipeline_event("STARTED", RUN2))
    assert gh.state()["specter/deploy"] == "pending"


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


def test_no_secret_means_no_statuses_and_no_retry(monkeypatch):
    class Missing(Exception):
        pass

    class Secrets:
        exceptions = types.SimpleNamespace(ResourceNotFoundException=Missing)

        def get_secret_value(self, SecretId):
            raise Missing

    monkeypatch.setattr(h, "_token", None)
    monkeypatch.setattr(h, "_client", lambda name: Secrets())
    monkeypatch.setenv("TOKEN_SECRET", "s")
    h.handler(pipeline_event("STARTED"))  # returns quietly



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
