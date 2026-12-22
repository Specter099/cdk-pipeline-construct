"""PipelineEmails: readable emails for a failed run and for a deploy waiting for approval.

CodeStar notification rules publish their event to SNS as JSON, and an email subscription shows
that JSON as it is. This construct sends the same two events (execution failed, manual approval
needed) to a small function that writes a plain-text email and publishes it to the pipeline's
notification topic, so the people subscribed there get, for example::

    Subject: [demo-pipeline] FAILED at Gates: 1a2b3c4 Fix the login redirect

    demo-pipeline failed in the Gates stage.

    Pipeline: demo-pipeline
    Stage:    Gates
    Result:   FAILED
    Why:      unit failed: Build terminated with state: FAILED
    Commit:   1a2b3c4  Fix the login redirect
              https://github.com/OWNER/demo/commit/1a2b3c4...
    When:     Fri Dec 4, 2026 9:46 AM EST
    Run:      11111111

    Details: https://<console>/#pipeline/demo-pipeline

See ``pipeline_email/notify.py`` for the message itself.
"""

from __future__ import annotations

from pathlib import Path

import aws_cdk as cdk
import jsii
from aws_cdk import aws_events as events
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_sns as sns
from constructs import Construct, IConstruct

from .dead_letters import DeadLetters

HANDLER_DIR = Path(__file__).parent / "pipeline_email"

DEFAULT_TIME_ZONE = "America/New_York"

#: Id of the "nobody gets the alerts" warning, for ``Annotations.acknowledge_warning``.
UNHEARD_WARNING = "specter-pipeline:no-alert-subscribers"


@jsii.implements(cdk.IAspect)
class _WarnIfUnheard:
    """Runs at synth, so it also sees subscriptions added after the pipeline was constructed."""

    def __init__(self, scope: Construct, topic: sns.Topic) -> None:
        self._scope, self._topic = scope, topic

    def visit(self, node: IConstruct) -> None:
        if node.node.path != self._topic.node.path:
            return  # the topic's own children
        if any(
            isinstance(found, sns.CfnSubscription) and found.topic_arn == self._topic.topic_arn
            for found in cdk.Stack.of(self._topic).node.find_all()
        ):
            return
        cdk.Annotations.of(self._scope).add_warning_v2(
            UNHEARD_WARNING,
            "nobody is subscribed to this pipeline's notification topic, so failed runs and deploys "
            "waiting for approval alert no one. Pass notification_emails=[...], or "
            "notification_topic= for a topic you already watch. If AWS Chatbot or something outside this "
            "stack listens to it, silence this with "
            f"Annotations.of(pipeline).acknowledge_warning({UNHEARD_WARNING!r})",
        )


def warn_if_unheard(scope: Construct, topic: sns.Topic) -> None:
    """Warn on ``scope`` at synth when nothing in the stack subscribes to ``topic``."""
    cdk.Aspects.of(topic).add(_WarnIfUnheard(scope, topic))


class PipelineEmails(Construct):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        pipeline_name: str,
        topic: sns.ITopic,
        repo: str,
        approvals: bool = True,
        approval_minutes: int | None = None,
        console_url: str | None = None,
        time_zone: str = DEFAULT_TIME_ZONE,
        dead_letters: DeadLetters | None = None,
    ) -> None:
        """``pipeline_name`` is the CodePipeline's name; emails go to ``topic``. ``approvals``
        also emails when a deploy waits for approval, with the time it expires after
        ``approval_minutes``. ``console_url`` (for example https://<your pipeline console>) is
        where each email links; without it, the run in the AWS console. ``dead_letters`` keeps the events
        that fail for good, default a queue of its own with an alarm to ``topic``."""
        super().__init__(scope, construct_id)
        if console_url is not None and not console_url.startswith("https://"):
            raise ValueError(f"console_url must be an https:// URL, got {console_url!r}")
        if not time_zone or " " in time_zone:
            raise ValueError(f"time_zone must be an IANA name like America/New_York, got {time_zone!r}")

        self.dead_letters = dead_letters or DeadLetters(
            self, "DeadLetters", subject=pipeline_name, topic=topic
        )
        self.function = lambda_.Function(
            self,
            "Function",
            description=f"Emails {pipeline_name} failures and approvals as readable text",
            runtime=lambda_.Runtime.PYTHON_3_13,
            architecture=lambda_.Architecture.ARM_64,
            handler="notify.handler",
            code=lambda_.Code.from_asset(
                str(HANDLER_DIR), exclude=["__init__.py", "**/__pycache__", "*.pyc"]
            ),
            memory_size=128,
            timeout=cdk.Duration.seconds(30),
            on_failure=self.dead_letters.destination(),
            environment={
                "TOPIC_ARN": topic.topic_arn,
                "REPO": repo,
                "CONSOLE_URL": console_url or "",
                "TIME_ZONE": time_zone,
                "APPROVAL_MINUTES": str(approval_minutes or ""),
            },
            log_group=logs.LogGroup(
                self,
                "Logs",
                retention=logs.RetentionDays.ONE_MONTH,
                removal_policy=cdk.RemovalPolicy.DESTROY,
            ),
        )
        topic.grant_publish(self.function)
        self.function.add_to_role_policy(
            iam.PolicyStatement(
                actions=["codepipeline:GetPipelineExecution", "codepipeline:ListActionExecutions"],
                resources=[cdk.Stack.of(self).format_arn(service="codepipeline", resource=pipeline_name)],
            )
        )

        target = self.dead_letters.target(self.function)
        events.Rule(
            self,
            "Failed",
            description=f"{pipeline_name}: email a failed run",
            event_pattern=events.EventPattern(
                source=["aws.codepipeline"],
                detail_type=["CodePipeline Pipeline Execution State Change"],
                detail={"pipeline": [pipeline_name], "state": ["FAILED"]},
            ),
            targets=[target],
        )
        if approvals:
            events.Rule(
                self,
                "ApprovalNeeded",
                description=f"{pipeline_name}: email a deploy waiting for approval",
                event_pattern=events.EventPattern(
                    source=["aws.codepipeline"],
                    detail_type=["CodePipeline Action Execution State Change"],
                    detail={
                        "pipeline": [pipeline_name],
                        "state": ["STARTED"],
                        "type": {"category": ["Approval"]},
                    },
                ),
                targets=[target],
            )
