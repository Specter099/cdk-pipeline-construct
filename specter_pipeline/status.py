"""CommitStatusReporter: pipeline and PR-check results as GitHub commit statuses.

A deploy through CodePipeline is otherwise visible only in AWS. This construct posts each run's
result to the commit it deployed, so it reads like GitHub Actions did:

* ``specter/deploy``          the whole execution: pending, then success, failure or error
* ``specter/deploy/<Stage>``  each stage (Source, Build, UpdatePipeline, Assets, Gates, Deploy);
                              the deploy stage says when it is waiting for approval
* ``specter/<gate>``          each PR check (CodeBuild's own status, which it posts under its
                              default name, is kept as well)

Every status ends in success, failure or error, including runs that are superseded, stopped,
cancelled or rejected at approval (see ``commit_status/handler.py``). For an agent or script::

    gh api repos/OWNER/REPO/commits/SHA/status   # combined state, and every context

Set-up, once per account: a GitHub token that may write commit statuses, in Secrets Manager under
``DEFAULT_TOKEN_SECRET`` (a fine-grained token with "Commit statuses: Read and write" on the repos,
nothing else). Until the secret exists the function logs an error per event and posts nothing; the
pipeline itself is unaffected.

Why a token: CodeBuild's built-in reporting covers only CodeBuild webhook builds, CodePipeline has
none, and the CodeConnections token cannot be fetched by a Lambda function.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

import aws_cdk as cdk
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_secretsmanager as secretsmanager
from constructs import Construct

#: The Secrets Manager secret (name) holding the GitHub token. One per account, shared by every
#: pipeline in it. A plain token, or JSON ``{"token": "..."}``.
DEFAULT_TOKEN_SECRET = "specter-pipeline/github-status-token"

HANDLER_DIR = Path(__file__).parent / "commit_status"

#: The CodePipeline events that change a status.
PIPELINE_EVENTS = [
    "CodePipeline Pipeline Execution State Change",
    "CodePipeline Stage Execution State Change",
]
APPROVAL_EVENT = "CodePipeline Action Execution State Change"
BUILD_EVENT = "CodeBuild Build State Change"


class CommitStatusReporter(Construct):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        repo: str,
        pipeline_name: str | None,
        token_secret: str = DEFAULT_TOKEN_SECRET,
        console_url: str | None = None,
        pr_checks: Mapping[str, str] | None = None,
    ) -> None:
        """``pipeline_name`` is the CodePipeline's name (None: PR checks only); ``pr_checks``
        maps each PR-check CodeBuild project name to its gate name. ``console_url`` (for example
        the pipeline console's https://host) is where each deploy status links; without it, the
        AWS console's execution page."""
        super().__init__(scope, construct_id)
        if console_url is not None and not console_url.startswith("https://"):
            raise ValueError(f"console_url must be an https:// URL, got {console_url!r}")
        stack = cdk.Stack.of(self)
        checks = dict(pr_checks or {})
        if pipeline_name is None and not checks:
            raise ValueError("nothing to report: give a pipeline_name, pr_checks or both")
        subject = pipeline_name or repo

        secret = secretsmanager.Secret.from_secret_name_v2(self, "Token", token_secret)
        self.function = lambda_.Function(
            self,
            "Function",
            description=f"Posts {subject} results to GitHub as commit statuses",
            runtime=lambda_.Runtime.PYTHON_3_13,
            architecture=lambda_.Architecture.ARM_64,
            handler="handler.handler",
            code=lambda_.Code.from_asset(
                str(HANDLER_DIR), exclude=["__init__.py", "**/__pycache__", "*.pyc"]
            ),
            memory_size=128,
            timeout=cdk.Duration.seconds(30),
            environment={
                "REPO": repo,
                "TOKEN_SECRET": token_secret,
                "CONSOLE_URL": console_url or "",
                "PR_CHECKS": json.dumps(checks, sort_keys=True),
            },
            log_group=logs.LogGroup(
                self,
                "Logs",
                retention=logs.RetentionDays.ONE_MONTH,
                removal_policy=cdk.RemovalPolicy.DESTROY,
            ),
        )
        secret.grant_read(self.function)
        if checks:
            self.function.add_to_role_policy(
                iam.PolicyStatement(
                    actions=["codebuild:BatchGetBuilds"],
                    resources=[
                        stack.format_arn(service="codebuild", resource="project", resource_name=name)
                        for name in sorted(checks)
                    ],
                )
            )

        target = targets.LambdaFunction(
            self.function,
            retry_attempts=4,
            max_event_age=cdk.Duration.hours(1),
        )
        if pipeline_name is not None:
            self._pipeline_rules(pipeline_name, target)
        if checks:
            events.Rule(
                self,
                "PullRequestEvents",
                description=f"{subject}: PR-check results to GitHub",
                event_pattern=events.EventPattern(
                    source=["aws.codebuild"],
                    detail_type=[BUILD_EVENT],
                    detail={"project-name": sorted(checks)},
                ),
                targets=[target],
            )

    def _pipeline_rules(self, pipeline_name: str, target: targets.LambdaFunction) -> None:
        self.function.add_to_role_policy(
            iam.PolicyStatement(
                actions=["codepipeline:GetPipelineExecution", "codepipeline:ListActionExecutions"],
                resources=[cdk.Stack.of(self).format_arn(service="codepipeline", resource=pipeline_name)],
            )
        )
        events.Rule(
            self,
            "PipelineEvents",
            description=f"{pipeline_name}: execution and stage results to GitHub",
            event_pattern=events.EventPattern(
                source=["aws.codepipeline"],
                detail_type=PIPELINE_EVENTS,
                detail={"pipeline": [pipeline_name]},
            ),
            targets=[target],
        )
        events.Rule(
            self,
            "ApprovalEvents",
            description=f"{pipeline_name}: say on GitHub when a deploy waits for approval",
            event_pattern=events.EventPattern(
                source=["aws.codepipeline"],
                detail_type=[APPROVAL_EVENT],
                detail={"pipeline": [pipeline_name], "type": {"category": ["Approval"]}},
            ),
            targets=[target],
        )
