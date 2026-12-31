"""Events a function could not handle: kept in one queue per stack, with an alarm that is heard."""

import json

import aws_cdk as cdk
import pytest
from aws_cdk import aws_sns as sns
from aws_cdk.assertions import Annotations, Match, Template
from test_pipeline import CONN, ENV, TEST_ACCOUNT, TEST_REGION, build

from ci.ci_stack import LibraryCiStack
from specter_pipeline import CommitStatusReporter, DeadLetters, SharedDeadLettersStack
from specter_pipeline.dead_letters import SHARED_QUEUE_NAME

TOPIC_ARN = f"arn:aws:sns:{TEST_REGION}:{TEST_ACCOUNT}:alerts"


@pytest.fixture(scope="module")
def tpl() -> Template:
    return build(shared_dead_letters=False)


def _of(t: Template, kind: str) -> dict[str, dict]:
    return {k: r["Properties"] for k, r in t.find_resources(kind).items()}


def _stack_template(cls, **kwargs) -> Template:
    return Template.from_stack(cls(cdk.App(), "S", env=ENV, **kwargs))


def _assert_every_function_is_covered(t: Template) -> None:
    """Each function that rules invoke sends its failures to the one queue the alarm watches, and
    so does each rule that cannot invoke it."""
    ((queue, _),) = _of(t, "AWS::SQS::Queue").items()
    arn = {"Fn::GetAtt": [queue, "Arn"]}
    rules = _of(t, "AWS::Events::Rule").values()
    invoked = set()
    for rule in rules:
        for target in rule["Targets"]:
            function = target["Arn"].get("Fn::GetAtt", [None])[0]
            if function in _of(t, "AWS::Lambda::Function"):
                invoked.add(function)
                assert target["DeadLetterConfig"] == {"Arn": arn}
    assert invoked
    covered = {
        c["FunctionName"]["Ref"]
        for c in _of(t, "AWS::Lambda::EventInvokeConfig").values()
        if c["DestinationConfig"]["OnFailure"] == {"Destination": arn}
    }
    assert invoked == covered
    (alarm,) = _of(t, "AWS::CloudWatch::Alarm").values()
    assert alarm["MetricName"] == "ApproximateNumberOfMessagesVisible"
    assert alarm["Dimensions"] == [{"Name": "QueueName", "Value": {"Fn::GetAtt": [queue, "QueueName"]}}]
    assert (alarm["Threshold"], alarm["TreatMissingData"]) == (1, "notBreaching")


def test_the_pipelines_functions_share_one_queue_and_alarm(tpl):
    _assert_every_function_is_covered(tpl)
    assert len(_of(tpl, "AWS::Lambda::EventInvokeConfig")) == 2  # commit statuses and emails


def test_the_alarm_reaches_the_pipelines_topic(tpl):
    """A topic with a policy of its own refuses CloudWatch unless that policy names it."""
    ((topic, _),) = _of(tpl, "AWS::SNS::Topic").items()
    (alarm,) = _of(tpl, "AWS::CloudWatch::Alarm").values()
    assert alarm["AlarmActions"] == [{"Ref": topic}]
    (policy,) = _of(tpl, "AWS::SNS::TopicPolicy").values()
    (statement,) = [s for s in policy["PolicyDocument"]["Statement"] if s.get("Sid") == "AlarmsPublish"]
    assert statement["Principal"] == {"Service": "cloudwatch.amazonaws.com"}
    assert statement["Action"] == "sns:Publish"
    assert statement["Condition"] == {"StringEquals": {"aws:SourceAccount": {"Ref": "AWS::AccountId"}}}


def test_the_queue_is_encrypted_and_keeps_events_for_two_weeks(tpl):
    (queue,) = _of(tpl, "AWS::SQS::Queue").values()
    assert queue["SqsManagedSseEnabled"] is True
    assert queue["MessageRetentionPeriod"] == 14 * 86400
    (policy,) = _of(tpl, "AWS::SQS::QueuePolicy").values()
    assert "aws:SecureTransport" in json.dumps(policy)


def test_no_queue_when_the_pipeline_has_neither_function():
    t = build(readable_emails=False, commit_statuses=False)
    assert not _of(t, "AWS::SQS::Queue") and not _of(t, "AWS::CloudWatch::Alarm")


def test_an_imported_topic_needs_a_policy_that_lets_alarms_publish():
    stack = cdk.Stack(cdk.App(), "S", env=ENV)
    DeadLetters(stack, "D", subject="x", topic=sns.Topic.from_topic_arn(stack, "T", TOPIC_ARN))
    assert Annotations.from_stack(stack).find_warning("*", Match.string_like_regexp("cloudwatch.amazonaws.com"))


def test_a_reporter_on_its_own_makes_its_own_queue():
    stack = cdk.Stack(cdk.App(), "S", env=ENV)
    CommitStatusReporter(stack, "R", repo="o/r", pipeline_name=None, pr_checks={"r-pr-lint": "lint"})
    _assert_every_function_is_covered(Template.from_stack(stack))


def test_the_ci_stack_has_one_too_and_tells_a_topic_if_given():
    t = _stack_template(LibraryCiStack, connection_arn=CONN)
    _assert_every_function_is_covered(t)
    assert "AlarmActions" not in next(iter(_of(t, "AWS::CloudWatch::Alarm").values()))
    t = _stack_template(LibraryCiStack, connection_arn=CONN, alarm_topic_arn=TOPIC_ARN)
    (alarm,) = _of(t, "AWS::CloudWatch::Alarm").values()
    assert alarm["AlarmActions"] == [TOPIC_ARN]


def test_a_pipeline_uses_the_accounts_queue_and_alarm_by_default():
    t = build()
    assert not _of(t, "AWS::SQS::Queue") and not _of(t, "AWS::CloudWatch::Alarm")
    targets = [x for r in _of(t, "AWS::Events::Rule").values() for x in r["Targets"] if "DeadLetterConfig" in x]
    configs = _of(t, "AWS::Lambda::EventInvokeConfig").values()
    assert targets and len(configs) == 2  # commit statuses and emails
    arns = [x["DeadLetterConfig"]["Arn"] for x in targets]
    arns += [x["DestinationConfig"]["OnFailure"]["Destination"] for x in configs]
    for arn in arns:
        assert f":sqs:{TEST_REGION}:{TEST_ACCOUNT}:{SHARED_QUEUE_NAME}" in json.dumps(arn)
    sends = [
        s
        for p in _of(t, "AWS::IAM::Policy").values()
        for s in p["PolicyDocument"]["Statement"]
        if "sqs:SendMessage" in s["Action"]
    ]
    assert len(sends) == 2, "each function's role may send to the queue"
    assert all(SHARED_QUEUE_NAME in json.dumps(s["Resource"]) for s in sends)


def test_the_shared_stack_has_the_queue_the_pipelines_name_and_an_alarm_someone_hears():
    t = _stack_template(SharedDeadLettersStack, notification_emails=["a@example.com"])
    ((queue_id, queue),) = _of(t, "AWS::SQS::Queue").items()
    assert queue["QueueName"] == SHARED_QUEUE_NAME
    assert queue["MessageRetentionPeriod"] == 14 * 86400
    (topic,) = t.find_resources("AWS::SNS::Topic")
    (alarm,) = _of(t, "AWS::CloudWatch::Alarm").values()
    assert alarm["AlarmActions"] == [{"Ref": topic}]
    (sub,) = _of(t, "AWS::SNS::Subscription").values()
    assert (sub["Protocol"], sub["Endpoint"]) == ("email", "a@example.com")
    (policy,) = _of(t, "AWS::SQS::QueuePolicy").values()
    (rules,) = [s for s in policy["PolicyDocument"]["Statement"] if s.get("Sid") == "RulesSend"]
    assert rules["Principal"] == {"Service": "events.amazonaws.com"}
    assert rules["Action"] == "sqs:SendMessage"
    assert rules["Resource"] == {"Fn::GetAtt": [queue_id, "Arn"]}
    assert f":events:{TEST_REGION}:{TEST_ACCOUNT}:rule/*" in json.dumps(rules["Condition"])


@pytest.mark.parametrize("emails", [[], [""], "a@example.com"])
def test_the_shared_alarm_needs_someone_to_tell(emails):
    with pytest.raises(ValueError, match="notification_emails"):
        SharedDeadLettersStack(cdk.App(), "S", env=ENV, notification_emails=emails)


def _depends_on(resources: dict, start: str) -> set[str]:
    """Everything ``start`` is created after: DependsOn, Ref and Fn::GetAtt, followed all the way."""

    def named(value) -> set[str]:
        if isinstance(value, dict):
            found = {v for k, v in value.items() if k == "Ref" and v in resources}
            get = value.get("Fn::GetAtt")
            if isinstance(get, list) and get[0] in resources:
                found.add(get[0])
            return found.union(*(named(v) for v in value.values()))
        if isinstance(value, list):
            return set().union(*(named(v) for v in value))
        return set()

    def direct(name: str) -> set[str]:
        resource = resources[name]
        depends = resource.get("DependsOn", [])
        return set([depends] if isinstance(depends, str) else depends) | named(resource.get("Properties", {}))

    seen: set[str] = set()
    todo = [start]
    while todo:
        for name in direct(todo.pop()) - seen:
            seen.add(name)
            todo.append(name)
    return seen


@pytest.mark.parametrize("overrides", [{}, {"shared_dead_letters": False}, {"readable_emails": False}])
def test_the_pipeline_is_created_after_what_reports_its_first_run(overrides):
    """A new pipeline runs the moment it exists. An event of that run was once refused, and set
    off the dead-letter alarm, because the rule existed two seconds before its permission."""
    resources = build(**overrides).to_json()["Resources"]
    ((pipeline, _),) = ((k, r) for k, r in resources.items() if r["Type"] == "AWS::CodePipeline::Pipeline")
    before = _depends_on(resources, pipeline)
    assert pipeline not in before  # no cycle, which CloudFormation would refuse
    about_the_pipeline = {
        name
        for name, r in resources.items()
        if r["Type"] == "AWS::Events::Rule"
        and r["Properties"].get("EventPattern", {}).get("source") == ["aws.codepipeline"]
        and any(t["Arn"].get("Fn::GetAtt", [None])[0] in resources
                and resources[t["Arn"]["Fn::GetAtt"][0]]["Type"] == "AWS::Lambda::Function"
                for t in r["Properties"]["Targets"])
    }
    assert about_the_pipeline
    permissions = {
        name
        for name, r in resources.items()
        if r["Type"] == "AWS::Lambda::Permission"
        and r["Properties"].get("SourceArn", {}).get("Fn::GetAtt", [None])[0] in about_the_pipeline
    }
    assert len(permissions) == len(about_the_pipeline)
    assert about_the_pipeline | permissions <= before
