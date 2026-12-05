import aws_cdk as cdk
import pytest
from aws_cdk import aws_sns as sns
from aws_cdk.assertions import Template
from test_pipeline import ENV, GATES, POST, build

from specter_pipeline.costs import COST_TAG_KEY, PipelineBudget, cost_tag_filter
from specter_pipeline.testing import assert_standard_contract

TAG = {"Key": COST_TAG_KEY, "Value": "demo"}


def _tags(resource: dict) -> list:
    tags = resource.get("Properties", {}).get("Tags", [])
    return tags if isinstance(tags, list) else []


def test_every_taggable_pipeline_resource_carries_the_cost_tag():
    resources = build().to_json()["Resources"]
    for kind in (
        "AWS::CodePipeline::Pipeline",
        "AWS::CodeBuild::Project",
        "AWS::S3::Bucket",
        "AWS::SNS::Topic",
        "AWS::Lambda::Function",
    ):
        found = [r for r in resources.values() if r["Type"] == kind]
        assert found, kind
        for r in found:
            assert TAG in _tags(r), kind


def test_no_budget_unless_asked():
    assert build().find_resources("AWS::Budgets::Budget") == {}


def test_budget_filters_on_the_tag_and_alerts_the_topic():
    template = build(monthly_budget_usd=5)
    (budget,) = template.find_resources("AWS::Budgets::Budget").values()
    props = budget["Properties"]
    data = props["Budget"]
    assert data["BudgetName"] == "demo-pipeline-monthly"
    assert data["BudgetType"] == "COST" and data["TimeUnit"] == "MONTHLY"
    assert data["BudgetLimit"] == {"Amount": 5, "Unit": "USD"}
    assert data["CostFilters"] == {"TagKeyValue": ["user:specter:pipeline$demo"]}
    kinds = sorted(
        (n["Notification"]["NotificationType"], n["Notification"]["Threshold"])
        for n in props["NotificationsWithSubscribers"]
    )
    assert kinds == [("ACTUAL", 80), ("FORECASTED", 100)]
    (topic_id,) = template.find_resources("AWS::SNS::Topic").keys()
    for n in props["NotificationsWithSubscribers"]:
        assert n["Subscribers"] == [{"Address": {"Ref": topic_id}, "SubscriptionType": "SNS"}]
    # the topic lets Budgets publish, for this account only, before the budget exists
    (policy_id, policy) = next(iter(template.find_resources("AWS::SNS::TopicPolicy").items()))
    statements = policy["Properties"]["PolicyDocument"]["Statement"]
    (stmt,) = [s for s in statements if s.get("Sid") == "BudgetsPublish"]
    assert stmt["Principal"] == {"Service": "budgets.amazonaws.com"}
    assert stmt["Action"] == "sns:Publish"
    assert "aws:SourceAccount" in stmt["Condition"]["StringEquals"]
    assert policy_id in budget["DependsOn"]


def test_budget_keeps_the_standard_contract():
    assert_standard_contract(
        build(monthly_budget_usd=5),
        repo="Specter099/demo",
        gates=GATES,
        node_gates=["synth-check", "lint"],
        deploy_stage="Prod",
        post_deploy=[POST],
    )


@pytest.mark.parametrize("limit", [0, -1, 100_001])
def test_budget_limit_must_be_sane(limit):
    with pytest.raises(ValueError):
        build(monthly_budget_usd=limit)


def test_imported_topic_gets_a_warning_not_a_policy():
    stack = cdk.Stack(cdk.App(), "S", env=ENV)
    topic = sns.Topic.from_topic_arn(stack, "T", "arn:aws:sns:us-east-1:111111111111:t")
    PipelineBudget(stack, "B", name="demo", limit_usd=5, topic=topic)
    template = Template.from_stack(stack)
    assert template.find_resources("AWS::SNS::TopicPolicy") == {}
    assert template.find_resources("AWS::Budgets::Budget")


def test_filter_value():
    assert cost_tag_filter("x") == "user:specter:pipeline$x"
