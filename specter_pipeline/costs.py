"""What a pipeline costs: one tag on everything it builds, and an optional monthly budget.

Every resource of a :class:`~specter_pipeline.StandardPipeline` (the pipeline, its CodeBuild
projects, buckets, functions, topic, rules) carries ``specter:pipeline=<repo name>``. Once that
key is activated as a cost allocation tag, Cost Explorer can group spend by pipeline and a budget
can filter on it.

Activation is an account setting, not a resource. In an AWS Organization only the management
(payer) account can activate a tag, and only after the tag has appeared on a resource that ran up a
charge (up to 24 hours). Until then a tag-filtered budget reads $0 and never alerts. AWS also
applies the tag to costs only from activation onwards: nothing earlier is back-filled.

A budget without actions is free (AWS Budgets pricing); this one has none.
"""

from __future__ import annotations

import aws_cdk as cdk
from aws_cdk import aws_budgets as budgets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_sns as sns
from constructs import Construct

#: The cost allocation tag every pipeline resource carries; its value is the repo name.
COST_TAG_KEY = "specter:pipeline"

#: Alert when actual spend passes this share of the budget ...
ACTUAL_THRESHOLD_PERCENT = 80
#: ... and when the month's forecast passes the whole budget.
FORECAST_THRESHOLD_PERCENT = 100


def cost_tag_filter(name: str) -> str:
    """The budget / Cost Explorer filter value for one pipeline's tag (``user:<key>$<value>``)."""
    return f"user:{COST_TAG_KEY}${name}"


class PipelineBudget(Construct):
    """A monthly cost budget on one pipeline's tag, alerting to the pipeline's topic."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        name: str,
        limit_usd: float,
        topic: sns.ITopic,
    ) -> None:
        super().__init__(scope, construct_id)
        if not 0 < limit_usd <= 100_000:
            raise ValueError(f"monthly_budget_usd must be above 0 and at most 100000, got {limit_usd}")

        if isinstance(topic, sns.Topic):
            topic.add_to_resource_policy(
                iam.PolicyStatement(
                    sid="BudgetsPublish",
                    principals=[iam.ServicePrincipal("budgets.amazonaws.com")],
                    actions=["sns:Publish"],
                    resources=[topic.topic_arn],
                    conditions={"StringEquals": {"aws:SourceAccount": cdk.Aws.ACCOUNT_ID}},
                )
            )
        else:
            cdk.Annotations.of(self).add_warning(
                "notification_topic is imported, so CDK cannot edit its policy: it must already "
                "allow budgets.amazonaws.com to sns:Publish, or budget alerts are silently dropped"
            )

        def notification(kind: str, percent: int) -> budgets.CfnBudget.NotificationWithSubscribersProperty:
            return budgets.CfnBudget.NotificationWithSubscribersProperty(
                notification=budgets.CfnBudget.NotificationProperty(
                    comparison_operator="GREATER_THAN",
                    notification_type=kind,
                    threshold=percent,
                    threshold_type="PERCENTAGE",
                ),
                subscribers=[
                    budgets.CfnBudget.SubscriberProperty(
                        address=topic.topic_arn, subscription_type="SNS"
                    )
                ],
            )

        self.budget = budgets.CfnBudget(
            self,
            "Budget",
            budget=budgets.CfnBudget.BudgetDataProperty(
                budget_name=f"{name}-pipeline-monthly",
                budget_type="COST",
                time_unit="MONTHLY",
                budget_limit=budgets.CfnBudget.SpendProperty(amount=limit_usd, unit="USD"),
                cost_filters={"TagKeyValue": [cost_tag_filter(name)]},
            ),
            notifications_with_subscribers=[
                notification("ACTUAL", ACTUAL_THRESHOLD_PERCENT),
                notification("FORECASTED", FORECAST_THRESHOLD_PERCENT),
            ],
        )
        # AWS Budgets checks it may publish when the budget is created.
        policy = topic.node.try_find_child("Policy")
        if policy is not None:
            self.budget.node.add_dependency(policy)
