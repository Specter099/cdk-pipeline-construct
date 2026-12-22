"""CommitStatusReporter: pipeline and PR-check results as GitHub commit statuses.

A deploy through CodePipeline is otherwise visible only in AWS. This construct posts each run's
result to the commit it deployed, so it reads like GitHub Actions did:

* ``specter/pipeline``          the whole execution: pending, then success, failure or error
* ``specter/pipeline/<Stage>``  each stage (Source, Build, UpdatePipeline, Assets, Gates, Deploy);
                                the deploy stage says when it is waiting for approval
* ``specter/<gate>``            each PR check (CodeBuild's own status, which it posts under its
                                default name, is kept as well)

The run's status is ``pipeline``, not ``deploy``: a run on the branch goes through Source, Build
and Gates before anything deploys, and only ``specter/pipeline/Deploy`` is the deploy itself.

Every status ends in success, failure or error, including runs that are superseded, stopped,
cancelled or rejected at approval (see ``commit_status/handler.py``). For an agent or script::

    gh api repos/OWNER/REPO/commits/SHA/status   # combined state, and every context

Set-up, once per account: a GitHub App with "Commit statuses: write" and "Pull requests: read",
installed on the pipeline repos, whose private key is imported into a KMS signing key under the
alias ``DEFAULT_APP_KEY`` and tagged ``GitHubAppId=<app id>``. ``scripts/create_status_app.py``
does all of it in one run. The function can only ask KMS to sign; nobody can read the key back.
Until the key exists (or the app is installed on the repo) the function logs an error per event and
posts nothing; the pipeline itself is unaffected.

Why an app of our own: CodeBuild's built-in reporting covers only CodeBuild webhook builds,
CodePipeline has none, and the token of the CodeConnections app (AWS's own GitHub App) cannot be
obtained by a Lambda function: GetConnectionToken is a permission, not an API.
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
from constructs import Construct

from .dead_letters import DeadLetters

#: The KMS alias of the GitHub App's signing key. One per account, shared by every pipeline in it.
DEFAULT_APP_KEY = "alias/specter-pipeline-github-status"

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
        app_key: str = DEFAULT_APP_KEY,
        console_url: str | None = None,
        pr_checks: Mapping[str, str] | None = None,
        dead_letters: DeadLetters | None = None,
    ) -> None:
        """``pipeline_name`` is the CodePipeline's name (None: PR checks only); ``pr_checks``
        maps each PR-check CodeBuild project name to its gate name. ``console_url`` (for example
        the pipeline console's https://host) is where each deploy status links; without it, the
        AWS console's execution page. ``dead_letters`` keeps the events that fail for good, default
        a queue and alarm of its own, which no topic hears."""
        super().__init__(scope, construct_id)
        if console_url is not None and not console_url.startswith("https://"):
            raise ValueError(f"console_url must be an https:// URL, got {console_url!r}")
        stack = cdk.Stack.of(self)
        checks = dict(pr_checks or {})
        if pipeline_name is None and not checks:
            raise ValueError("nothing to report: give a pipeline_name, pr_checks or both")
        if "pipeline" in checks.values():
            # Its status, specter/pipeline, would be the same context as the pipeline run's.
            raise ValueError("a PR check cannot be named 'pipeline': specter/pipeline is the run's")
        subject = pipeline_name or repo
        self.dead_letters = dead_letters or DeadLetters(self, "DeadLetters", subject=subject)

        if not app_key.startswith("alias/"):
            raise ValueError(f"app_key must be a KMS alias (alias/...), got {app_key!r}")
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
            on_failure=self.dead_letters.destination(),
            environment={
                "REPO": repo,
                "APP_KEY": app_key,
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
        # Sign with the app's key, and read its id from the key's tag: only the key behind the
        # alias (whichever key that is after a rotation).
        self.function.add_to_role_policy(
            iam.PolicyStatement(
                actions=["kms:Sign", "kms:DescribeKey", "kms:ListResourceTags"],
                resources=[stack.format_arn(service="kms", resource="key", resource_name="*")],
                conditions={"ForAnyValue:StringEquals": {"kms:ResourceAliases": [app_key]}},
            )
        )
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

        target = self.dead_letters.target(self.function)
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
