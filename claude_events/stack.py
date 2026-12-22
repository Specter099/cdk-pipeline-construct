"""PipelineEventsToClaude: one account-level stack that tells Claude about pipeline events.

Two EventBridge rules (every CodePipeline execution that ends FAILED or SUCCEEDED, and every
approval action that starts) invoke one function. It filters the events, adds the failed action
and its CodeBuild log tail, and POSTs each one to a Claude scheduled task's fire URL, which starts
a Claude session. See ``lambda/pipeline_events/handler.py`` for what is sent and when.

The fire URL and token are not in this public repository: they are one Secrets Manager secret,
JSON ``{"url": ..., "token": ...}``, that this stack only reads (default name
``claude/pipeline-events-fire``). Until it exists, events are logged and dropped.
"""

from __future__ import annotations

from pathlib import Path

import aws_cdk as cdk
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_events as events
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_secretsmanager as secretsmanager
from aws_cdk import aws_sns as sns
from constructs import Construct

from specter_pipeline.dead_letters import DeadLetters

HERE = Path(__file__).parent
DEFAULT_SECRET = "claude/pipeline-events-fire"


class PipelineEventsToClaudeStack(cdk.Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        secret_name: str = DEFAULT_SECRET,
        console_url: str | None = None,
        alarm_topic_arn: str | None = None,
        **kwargs,
    ) -> None:
        """``alarm_topic_arn``: an SNS topic told when an event could not be sent to Claude."""
        super().__init__(scope, construct_id, **kwargs)
        if console_url is not None and not console_url.startswith("https://"):
            raise ValueError(f"console_url must be an https:// URL, got {console_url!r}")

        table = dynamodb.Table(
            self,
            "State",
            partition_key=dynamodb.Attribute(name="pk", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            time_to_live_attribute="expires",
            removal_policy=cdk.RemovalPolicy.DESTROY,
        )
        secret = secretsmanager.Secret.from_secret_name_v2(self, "FireSecret", secret_name)

        self.dead_letters = DeadLetters(
            self,
            "DeadLetters",
            subject="Pipeline events to Claude",
            topic=sns.Topic.from_topic_arn(self, "AlarmTopic", alarm_topic_arn) if alarm_topic_arn else None,
        )
        self.function = lambda_.Function(
            self,
            "Function",
            description="Sends CodePipeline failures and approvals to a Claude scheduled task",
            runtime=lambda_.Runtime.PYTHON_3_13,
            architecture=lambda_.Architecture.ARM_64,
            handler="handler.handler",
            code=lambda_.Code.from_asset(
                str(HERE / "lambda" / "pipeline_events"), exclude=["**/__pycache__", "*.pyc"]
            ),
            memory_size=256,
            timeout=cdk.Duration.seconds(60),
            on_failure=self.dead_letters.destination(),
            environment={
                "TABLE_NAME": table.table_name,
                "SECRET_ID": secret_name,
                "CONSOLE_URL": console_url or "",
            },
            log_group=logs.LogGroup(
                self,
                "Logs",
                retention=logs.RetentionDays.ONE_MONTH,
                removal_policy=cdk.RemovalPolicy.DESTROY,
            ),
        )
        table.grant(
            self.function, "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:DeleteItem", "dynamodb:UpdateItem")
        secret.grant_read(self.function)
        any_pipeline = self.format_arn(service="codepipeline", resource="*")
        self.function.add_to_role_policy(
            iam.PolicyStatement(
                actions=[
                    "codepipeline:GetPipeline",
                    "codepipeline:GetPipelineExecution",
                    "codepipeline:ListActionExecutions",
                    "codepipeline:ListTagsForResource",
                ],
                resources=[any_pipeline],
            )
        )
        self.function.add_to_role_policy(
            iam.PolicyStatement(
                actions=["codebuild:BatchGetBuilds"],
                resources=[self.format_arn(service="codebuild", resource="project", resource_name="*")],
            )
        )
        self.function.add_to_role_policy(
            iam.PolicyStatement(
                actions=["logs:GetLogEvents"],
                resources=[
                    self.format_arn(
                        service="logs",
                        resource="log-group",
                        resource_name="/aws/codebuild/*:log-stream:*",
                        arn_format=cdk.ArnFormat.COLON_RESOURCE_NAME,
                    )
                ],
            )
        )

        target = self.dead_letters.target(self.function)
        events.Rule(
            self,
            "Executions",
            description="Pipeline runs that failed or succeeded, for Claude",
            event_pattern=events.EventPattern(
                source=["aws.codepipeline"],
                detail_type=["CodePipeline Pipeline Execution State Change"],
                detail={"state": ["FAILED", "SUCCEEDED"]},
            ),
            targets=[target],
        )
        events.Rule(
            self,
            "Approvals",
            description="Deploys waiting for approval, for Claude",
            event_pattern=events.EventPattern(
                source=["aws.codepipeline"],
                detail_type=["CodePipeline Action Execution State Change"],
                detail={"state": ["STARTED"], "type": {"category": ["Approval"]}},
            ),
            targets=[target],
        )
