"""DeadLetters: where an event goes when a function could not handle it, and the alarm that says so.

EventBridge hands an event to a function and is done; from then on its ``retry_attempts`` no longer
apply. An error inside the function gets two more tries from Lambda, about one and two minutes
later, and after those the event is gone: a commit status that never arrives, an email nobody gets.

With this, the event goes to a queue instead and is kept for 14 days. The message holds the event
(``requestPayload``), the function (``requestContext.functionArn``) and the error
(``responsePayload``). An event EventBridge could not deliver at all lands there too, as it is. One
alarm watches the queue, so several functions can share it.
"""

from __future__ import annotations

import aws_cdk as cdk
from aws_cdk import aws_cloudwatch as cloudwatch
from aws_cdk import aws_cloudwatch_actions as cloudwatch_actions
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_lambda_destinations as destinations
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sqs as sqs
from constructs import Construct


class DeadLetters(Construct):
    def __init__(
        self, scope: Construct, construct_id: str, *, subject: str, topic: sns.ITopic | None = None
    ) -> None:
        """``subject`` names whose events these are, in the alarm. The alarm goes to ``topic``;
        without one it only shows in CloudWatch."""
        super().__init__(scope, construct_id)
        self.queue = sqs.Queue(
            self,
            "Queue",
            encryption=sqs.QueueEncryption.SQS_MANAGED,
            enforce_ssl=True,
            retention_period=cdk.Duration.days(14),
        )
        self.alarm = cloudwatch.Alarm(
            self,
            "Alarm",
            alarm_description=(
                f"{subject}: a function failed three times on an event, so a commit status, email or "
                "message is missing. The event and the error are in the queue "
                f"{self.queue.queue_name}. The alarm clears when the queue is empty."
            ),
            metric=self.queue.metric_approximate_number_of_messages_visible(
                period=cdk.Duration.minutes(5), statistic="Maximum"
            ),
            threshold=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            evaluation_periods=1,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        if topic is None:
            return
        self.alarm.add_alarm_action(cloudwatch_actions.SnsAction(topic))
        if isinstance(topic, sns.Topic):
            # enforce_ssl gives the topic a policy, which replaces the default one that lets the
            # account's own alarms publish.
            topic.add_to_resource_policy(
                iam.PolicyStatement(
                    sid="AlarmsPublish",
                    principals=[iam.ServicePrincipal("cloudwatch.amazonaws.com")],
                    actions=["sns:Publish"],
                    resources=[topic.topic_arn],
                    conditions={"StringEquals": {"aws:SourceAccount": cdk.Aws.ACCOUNT_ID}},
                )
            )
        else:
            cdk.Annotations.of(self).add_warning_v2(
                "specter-pipeline:alarm-topic-policy",
                "the alarm's topic is imported, so CDK cannot edit its policy: it must already allow "
                "cloudwatch.amazonaws.com to sns:Publish, or the alarm is silently dropped",
            )

    def destination(self) -> lambda_.IDestination:
        """For a function's ``on_failure=``."""
        return destinations.SqsDestination(self.queue)

    def target(self, function: lambda_.IFunction) -> targets.LambdaFunction:
        """``function`` as a rule's target: four more tries within the hour if it cannot be
        invoked, then the queue."""
        return targets.LambdaFunction(
            function,
            retry_attempts=4,
            max_event_age=cdk.Duration.hours(1),
            dead_letter_queue=self.queue,
        )
