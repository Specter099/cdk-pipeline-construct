"""Readable pipeline emails: the construct's resources, and the messages against a fake CodePipeline."""

import json
import sys
import types
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import aws_cdk as cdk
import pytest
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sns_subscriptions as subscriptions
from aws_cdk.assertions import Annotations, Match, Template

from specter_pipeline.testing import assert_no_wildcard_resources

sys.modules.setdefault("boto3", types.SimpleNamespace(client=lambda name: None))
from test_pipeline import CONN, ENV, GATES, TEST_ACCOUNT, TEST_REGION, AppStage, build

from specter_pipeline import StandardPipeline
from specter_pipeline.notifications import UNHEARD_WARNING
from specter_pipeline.pipeline_email import notify as n

SHA = "1a2b3c4d" + "0" * 32
RUN = "11111111-2222-3333-4444-555555555555"
PIPELINE = "demo-pipeline"


# --- construct --------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def tpl() -> Template:
    return build(console_url="https://console.example.com", notification_emails=["ops@example.com"])


def _function(t: Template) -> dict:
    (fn,) = [
        r["Properties"]
        for r in t.find_resources("AWS::Lambda::Function").values()
        if r["Properties"].get("Handler") == "notify.handler"
    ]
    return fn


def _email_rules(t: Template) -> list[dict]:
    return [
        r["Properties"]["EventPattern"]
        for k, r in t.find_resources("AWS::Events::Rule").items()
        if k.startswith("PEmails")
    ]


def test_function_knows_topic_repo_console_zone_and_approval_timeout(tpl):
    env = _function(tpl)["Environment"]["Variables"]
    assert env["REPO"] == "Specter099/demo"
    assert env["CONSOLE_URL"] == "https://console.example.com"
    assert env["TIME_ZONE"] == "America/New_York"
    assert env["APPROVAL_MINUTES"] == str(48 * 60)
    assert env["TOPIC_ARN"] == {"Ref": "PNotifications26739D75"}


def test_rules_send_failed_runs_and_waiting_approvals_only(tpl):
    rules = _email_rules(tpl)
    assert len(rules) == 2
    failed = next(r for r in rules if r["detail-type"] == ["CodePipeline Pipeline Execution State Change"])
    assert failed["detail"] == {"pipeline": [PIPELINE], "state": ["FAILED"]}
    approval = next(r for r in rules if r["detail-type"] == ["CodePipeline Action Execution State Change"])
    assert approval["detail"] == {
        "pipeline": [PIPELINE],
        "state": ["STARTED"],
        "type": {"category": ["Approval"]},
    }


def test_no_approval_email_without_an_approval():
    assert len(_email_rules(build(require_approval=False))) == 1


def test_function_reads_only_its_pipeline_and_publishes_only_to_the_topic(tpl):
    assert_no_wildcard_resources(tpl)
    statements = [
        st
        for p in tpl.find_resources("AWS::IAM::Policy").values()
        if "PEmails" in json.dumps(p["Properties"]["Roles"])
        for st in p["Properties"]["PolicyDocument"]["Statement"]
    ]
    actions = {
        a for st in statements for a in (st["Action"] if isinstance(st["Action"], list) else [st["Action"]])
    }
    assert actions == {
        "sns:Publish",
        "codepipeline:GetPipelineExecution",
        "codepipeline:ListActionExecutions",
        # CDK's grant to send to the dead-letter queue
        "sqs:SendMessage",
        "sqs:GetQueueAttributes",
        "sqs:GetQueueUrl",
    }


def test_the_subscribed_topic_is_kept(tpl):
    """Replacing the topic would silently drop every confirmed subscription."""
    assert [k for k in tpl.find_resources("AWS::SNS::Topic") if k.startswith("PNotifications")] == [
        "PNotifications26739D75"
    ]
    tpl.has_resource_properties("AWS::SNS::Subscription", {"Protocol": "email", "Endpoint": "ops@example.com"})


def test_an_imported_topic_needs_no_codestar_permission():
    app = cdk.App()
    stack = cdk.Stack(app, "PipelineStack", env=ENV)
    StandardPipeline(
        stack,
        "P",
        repo="Specter099/demo",
        connection_arn=CONN,
        application_stage=AppStage(app, "Prod", env=ENV),
        gates=GATES,
        synth_commands=["cdk synth"],
        notification_topic=sns.Topic.from_topic_arn(
            stack, "Shared", f"arn:aws:sns:{TEST_REGION}:{TEST_ACCOUNT}:shared-alerts"
        ),
    )
    assert not Annotations.from_stack(stack).find_warning("*", Match.string_like_regexp("codestar"))


def _unheard(stack) -> list:
    Template.from_stack(stack)  # aspects run at synth
    return Annotations.from_stack(stack).find_warning("*", Match.string_like_regexp("alert no one"))


def _pipeline(**kwargs):
    app = cdk.App()
    stack = cdk.Stack(app, "PipelineStack", env=ENV)
    pipeline = StandardPipeline(
        stack,
        "P",
        repo="Specter099/demo",
        connection_arn=CONN,
        application_stage=AppStage(app, "Prod", env=ENV),
        gates=GATES,
        synth_commands=["cdk synth"],
        **{k: v(stack) if callable(v) else v for k, v in kwargs.items()},
    )
    return stack, pipeline


def test_a_topic_nobody_subscribed_to_warns_at_synth():
    stack, _ = _pipeline()
    (warning,) = _unheard(stack)
    assert warning.id == "/PipelineStack/P"
    assert "notification_emails" in warning.entry.data


@pytest.mark.parametrize(
    "kwargs",
    [
        {"notification_emails": ["ops@example.com"]},
        # whoever owns a shared topic decides who hears it
        {"notification_topic": lambda stack: sns.Topic(stack, "Shared")},
    ],
)
def test_no_warning_when_someone_is_told(kwargs):
    stack, _ = _pipeline(**kwargs)
    assert not _unheard(stack)


def test_a_subscription_added_after_the_pipeline_counts():
    stack, pipeline = _pipeline()
    pipeline.notification_topic.add_subscription(subscriptions.EmailSubscription("ops@example.com"))
    assert not _unheard(stack)


def test_a_subscription_to_another_topic_does_not_count():
    stack, _ = _pipeline()
    sns.Topic(stack, "Other").add_subscription(subscriptions.EmailSubscription("ops@example.com"))
    assert _unheard(stack)


def test_the_warning_can_be_acknowledged():
    stack, pipeline = _pipeline()
    cdk.Annotations.of(pipeline).acknowledge_warning(UNHEARD_WARNING)
    assert not _unheard(stack)


@pytest.mark.parametrize("bad", [{"console_url": "http://x"}, {"email_time_zone": "New York"}])
def test_bad_settings_fail_at_synth(bad):
    with pytest.raises(ValueError):
        build(**bad)


# --- time -------------------------------------------------------------------------------------


def test_local_time_is_new_york_with_its_abbreviation():
    assert n.local_time("2026-12-04T14:46:19Z", "America/New_York") == "Fri Dec 4, 2026 9:46 AM EST"
    assert n.local_time("2026-07-04T16:05:00Z", "America/New_York") == "Sat Jul 4, 2026 12:05 PM EDT"


def test_without_a_tz_database_the_us_rule_matches_zoneinfo():
    zone = ZoneInfo("America/New_York")
    moment = datetime(2025, 1, 1, tzinfo=UTC)
    while moment < datetime(2028, 1, 1, tzinfo=UTC):
        local, label = n._us_eastern(moment)
        expected = moment.astimezone(zone)
        assert (local.replace(tzinfo=None), label) == (expected.replace(tzinfo=None), expected.tzname())
        moment += timedelta(minutes=30)


# --- messages ---------------------------------------------------------------------------------


class FakeCodePipeline:
    def __init__(self, actions, summary=None):
        self.actions = actions
        self.summary = summary if summary is not None else json.dumps(
            {"ProviderType": "GitHub", "CommitMessage": "Fix the login redirect\n\nLonger body"}
        )

    def get_pipeline_execution(self, pipelineName, pipelineExecutionId):
        assert (pipelineName, pipelineExecutionId) == (PIPELINE, RUN)
        return {
            "pipelineExecution": {
                "artifactRevisions": [{"revisionId": SHA, "revisionSummary": self.summary}]
            }
        }

    def get_paginator(self, name):
        assert name == "list_action_executions"
        actions = self.actions
        return types.SimpleNamespace(paginate=lambda **_: [{"actionExecutionDetails": actions}])


class FakeSns:
    def __init__(self):
        self.sent = []

    def publish(self, **kwargs):
        self.sent.append(kwargs)


@pytest.fixture
def aws(monkeypatch):
    monkeypatch.setenv("REPO", "Specter099/demo")
    monkeypatch.setenv("CONSOLE_URL", "https://console.example.com")
    monkeypatch.setenv("TIME_ZONE", "America/New_York")
    monkeypatch.setenv("APPROVAL_MINUTES", "2880")
    monkeypatch.setenv("TOPIC_ARN", "arn:aws:sns:us-east-1:000000000000:t")
    sns_ = FakeSns()

    def install(actions, summary=None):
        cp = FakeCodePipeline(actions, summary)
        monkeypatch.setattr(n, "_clients", {"codepipeline": cp, "sns": sns_})
        return sns_

    return install


def _event(kind, **detail):
    return {
        "detail-type": kind,
        "region": "us-east-1",
        "time": "2026-12-04T14:46:19Z",
        "detail": {"pipeline": PIPELINE, "execution-id": RUN, **detail},
    }


FAILED = _event("CodePipeline Pipeline Execution State Change", state="FAILED")
WAITING = _event(
    "CodePipeline Action Execution State Change",
    state="STARTED",
    stage="Deploy",
    action="Approve-Deploy",
    type={"category": "Approval"},
)


def test_a_failed_run_reads_as_text(aws):
    sent = aws(
        [
            {
                "stageName": "Gates",
                "actionName": "unit",
                "status": "Failed",
                "input": {"actionTypeId": {"category": "Build"}},
                "output": {"executionResult": {"externalExecutionSummary": "Build terminated with state: FAILED"}},
            },
            {"stageName": "Build", "actionName": "Synth", "status": "Succeeded"},
        ]
    )
    n.handler(FAILED)
    (msg,) = sent.sent
    assert msg["Subject"] == "[demo-pipeline] FAILED at Gates: 1a2b3c4 Fix the login redirect"
    body = msg["Message"]
    assert body.startswith("demo-pipeline failed in the Gates stage.\n")
    assert "Stage:    Gates\n" in body
    assert "Result:   FAILED\n" in body
    assert "Why:      unit failed: Build terminated with state: FAILED\n" in body
    assert "Commit:   1a2b3c4  Fix the login redirect\n" in body
    assert f"          https://github.com/Specter099/demo/commit/{SHA}\n" in body
    assert "When:     Fri Dec 4, 2026 9:46 AM EST\n" in body
    assert "Details: https://console.example.com/#pipeline/demo-pipeline" in body
    assert "{" not in body, "no JSON in the email"


def test_a_rejected_or_expired_approval_says_so(aws):
    sent = aws(
        [
            {
                "stageName": "Deploy",
                "actionName": "Approve-Deploy",
                "status": "Failed",
                "input": {"actionTypeId": {"category": "Approval"}},
            }
        ]
    )
    n.handler(FAILED)
    assert "Why:      Approve-Deploy: the approval was rejected or expired" in sent.sent[0]["Message"]


def test_a_waiting_approval_lists_plan_commit_expiry_and_where_to_approve(aws):
    sent = aws(
        [
            {
                "stageName": "Plan",
                "actionName": "Plan-infra",
                "status": "Succeeded",
                "output": {"outputVariables": {"TF_PLAN_SUMMARY": "infra: 3 to add, 1 to change, 0 to destroy"}},
            },
            {"stageName": "Deploy", "actionName": "Approve-Deploy", "status": "InProgress"},
        ]
    )
    n.handler(WAITING)
    (msg,) = sent.sent
    assert msg["Subject"] == "[demo-pipeline] Approval needed: 1a2b3c4 Fix the login redirect"
    body = msg["Message"]
    assert "Stage:    Deploy\n" in body
    assert "Result:   Waiting for your approval\n" in body
    assert "Plan:     infra: 3 to add, 1 to change, 0 to destroy\n" in body
    assert "Expires:  Sun Dec 6, 2026 9:46 AM EST\n" in body
    assert "Approve or reject: https://console.example.com/#pipeline/demo-pipeline" in body


def test_without_a_console_the_link_is_the_run_in_aws(aws, monkeypatch):
    sent = aws([])
    monkeypatch.setenv("CONSOLE_URL", "")
    n.handler(FAILED)
    assert (
        "https://us-east-1.console.aws.amazon.com/codesuite/codepipeline/pipelines/demo-pipeline/"
        f"executions/{RUN}/timeline" in sent.sent[0]["Message"]
    )


def test_other_events_send_nothing(aws):
    sent = aws([])
    n.handler(_event("CodePipeline Pipeline Execution State Change", state="SUCCEEDED"))
    n.handler({**WAITING, "detail": {**WAITING["detail"], "state": "SUCCEEDED"}})
    assert sent.sent == []


def test_the_subject_is_one_line_of_ascii_within_sns_limits(aws):
    sent = aws([], summary=json.dumps({"CommitMessage": "Café — " + "x" * 200}))
    n.handler(FAILED)
    subject = sent.sent[0]["Subject"]
    assert len(subject) <= 100 and subject.isascii() and "\n" not in subject
    assert subject.endswith("...")


def test_a_plain_revision_summary_is_used_as_the_message(aws):
    sent = aws([], summary="Plain message")
    n.handler(FAILED)
    assert "1a2b3c4  Plain message" in sent.sent[0]["Message"]


def test_a_waiting_pipeline_update_says_what_changes_and_that_the_deploy_comes_later(aws):
    summary = "Pipeline: REMOVES APPROVAL Approve-Deploy; resources: 0 added, 1 changed, 0 removed"
    sent = aws(
        [
            {
                "stageName": "Build", "actionName": "Compare-pipeline", "status": "Succeeded",
                "output": {"outputVariables": {"TF_PLAN_SUMMARY": summary, "PIPELINE_CHANGED": "yes"}},
            },
            {"stageName": "UpdatePipeline", "actionName": "Approve-pipeline-update", "status": "InProgress"},
        ]
    )
    event = json.loads(json.dumps(WAITING))
    event["detail"].update(stage="UpdatePipeline", action="Approve-pipeline-update")
    n.handler(event)
    (msg,) = sent.sent
    assert msg["Subject"].startswith("[demo-pipeline] Pipeline update needs approval: 1a2b3c4")
    assert "waiting for approval to update the pipeline itself. The deploy needs its own" in " ".join(msg["Message"].split())
    assert summary in " ".join(msg["Message"].split())


def test_the_deploys_email_leaves_out_what_the_pipeline_update_changed(aws):
    sent = aws([{
        "stageName": "Build", "actionName": "Compare-pipeline", "status": "Succeeded",
        "output": {"outputVariables": {"TF_PLAN_SUMMARY": "Pipeline: x"}},
    }])
    n.handler(WAITING)
    assert "Pipeline: x" not in sent.sent[0]["Message"]
