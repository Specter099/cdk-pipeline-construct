"""An IAM role for Claude sessions that work on pipelines: read everything, never approve.

A session that debugs a pipeline needs the pipeline's state, its build logs and the
CloudFormation events of the stacks it deploys. It does not need to approve a deploy, change a
pipeline or read a secret, and "the session was told not to" is not a control. This role puts
that rule into IAM, where CloudTrail records every call under the role's name:

* **Read**: pipeline definitions, state, executions and action executions; CodeBuild builds and
  their logs; CloudFormation stack status and events.
* **Start a run**: only on pipelines that opt in with the tag ``specter:claude-start = allow``
  (``StandardPipeline(claude_can_start=True)``). A started run still stops at the pipeline's
  manual approval.
* **Never**: ``codepipeline:PutApprovalResult``, and everything else. One explicit Deny covers
  every action that is not on the list above, so a policy attached to the role later cannot widen
  it, and the same document is the role's permissions boundary.

Deploy once per account::

    cdk -a "python3 tools_app.py" deploy

Then use it from a profile that assumes the role (``role_arn`` + ``source_profile``).
"""

from __future__ import annotations

import re
from collections.abc import Sequence

import aws_cdk as cdk
from aws_cdk import aws_iam as iam
from constructs import Construct

#: A pipeline carries this tag, with :data:`START_TAG_VALUE`, to let the role start its runs.
START_TAG_KEY = "specter:claude-start"
START_TAG_VALUE = "allow"

DEFAULT_ROLE_NAME = "claude-pipeline-tools"

#: The one write the role has, and only on a tagged pipeline.
START_ACTION = "codepipeline:StartPipelineExecution"

#: Reads that take a pipeline ARN.
PIPELINE_READS = (
    "codepipeline:GetPipeline",
    "codepipeline:GetPipelineExecution",
    "codepipeline:GetPipelineState",
    "codepipeline:ListActionExecutions",
    "codepipeline:ListPipelineExecutions",
    "codepipeline:ListRuleExecutions",
    "codepipeline:ListTagsForResource",
)
#: Reads that take a CodeBuild project ARN.
BUILD_READS = (
    "codebuild:BatchGetBuilds",
    "codebuild:BatchGetProjects",
    "codebuild:ListBuildsForProject",
)
#: Reads of CodeBuild's log groups. Other log groups stay closed.
LOG_READS = (
    "logs:DescribeLogStreams",
    "logs:FilterLogEvents",
    "logs:GetLogEvents",
)
#: Reads that take a stack ARN: why a deploy failed is in the stack's events.
STACK_READS = (
    "cloudformation:DescribeStackEvents",
    "cloudformation:DescribeStackResources",
    "cloudformation:DescribeStacks",
    "cloudformation:ListStackResources",
)
#: List calls that have no resource to scope to.
ACCOUNT_LISTS = (
    "cloudformation:ListStacks",
    "codebuild:ListProjects",
    "codepipeline:ListPipelines",
    "logs:DescribeLogGroups",
    "sts:GetCallerIdentity",
)

#: Every action the role can ever use. The Deny statement refuses all others.
ALLOWED_ACTIONS = tuple(
    sorted({*PIPELINE_READS, *BUILD_READS, *LOG_READS, *STACK_READS, *ACCOUNT_LISTS, START_ACTION})
)

#: Named in their own Deny so the intent is readable in the console and in CloudTrail denials.
#: The catch-all Deny already covers them.
NEVER_ACTIONS = (
    "codepipeline:DisableStageTransition",
    "codepipeline:EnableStageTransition",
    "codepipeline:OverrideStageCondition",
    "codepipeline:PutApprovalResult",
    "codepipeline:RetryStageExecution",
    "codepipeline:RollbackStage",
    "codepipeline:TagResource",
    "codepipeline:UntagResource",
    "codepipeline:UpdatePipeline",
)

_ROLE_NAME = re.compile(r"[\w+=,.@-]{1,56}")
_PRINCIPAL = re.compile(r"arn:aws[a-z-]*:(iam|sts)::\d{12}:[\w+=.@/-]+")


def policy_document(scope: Construct) -> iam.PolicyDocument:
    """The role's whole permission set. Used as its policy and as its permissions boundary."""
    stack = cdk.Stack.of(scope)
    prefix = f"arn:{stack.partition}"
    account = stack.account
    pipelines = f"{prefix}:codepipeline:*:{account}:*"
    start_tag = {f"aws:ResourceTag/{START_TAG_KEY}": START_TAG_VALUE}
    return iam.PolicyDocument(
        statements=[
            iam.PolicyStatement(
                sid="ReadPipelines", actions=list(PIPELINE_READS), resources=[pipelines]
            ),
            iam.PolicyStatement(
                sid="ReadBuilds",
                actions=list(BUILD_READS),
                resources=[f"{prefix}:codebuild:*:{account}:project/*"],
            ),
            iam.PolicyStatement(
                sid="ReadBuildLogs",
                actions=list(LOG_READS),
                resources=[f"{prefix}:logs:*:{account}:log-group:/aws/codebuild/*"],
            ),
            iam.PolicyStatement(
                sid="ReadStacks",
                actions=list(STACK_READS),
                resources=[f"{prefix}:cloudformation:*:{account}:stack/*"],
            ),
            iam.PolicyStatement(sid="ListAccount", actions=list(ACCOUNT_LISTS), resources=["*"]),
            iam.PolicyStatement(
                sid="StartOptedInPipelines",
                actions=[START_ACTION],
                resources=[pipelines],
                conditions={"StringEquals": start_tag},
            ),
            # StringNotEquals is also true when the pipeline has no such tag.
            iam.PolicyStatement(
                sid="NeverStartOtherPipelines",
                effect=iam.Effect.DENY,
                actions=[START_ACTION],
                resources=["*"],
                conditions={"StringNotEquals": start_tag},
            ),
            iam.PolicyStatement(
                sid="NeverApproveOrChangePipelines",
                effect=iam.Effect.DENY,
                actions=list(NEVER_ACTIONS),
                resources=["*"],
            ),
            iam.PolicyStatement(
                sid="NothingElse",
                effect=iam.Effect.DENY,
                not_actions=list(ALLOWED_ACTIONS),
                resources=["*"],
            ),
        ]
    )


class PipelineToolsRole(Construct):
    """The role and its policy. ``trusted_principals`` are the ARNs allowed to assume it.

    With no ``trusted_principals`` the account itself is trusted, which leaves the decision to
    the IAM policies of the account's own users and roles.
    """

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        role_name: str = DEFAULT_ROLE_NAME,
        trusted_principals: Sequence[str] = (),
    ) -> None:
        super().__init__(scope, construct_id)
        if not _ROLE_NAME.fullmatch(role_name):
            raise ValueError(f"role_name must be 1 to 56 IAM name characters, got {role_name!r}")
        # one string would otherwise be read as a list of its characters
        principals = (
            [trusted_principals] if isinstance(trusted_principals, str) else list(trusted_principals)
        )
        for arn in principals:
            if not _PRINCIPAL.fullmatch(arn):
                raise ValueError(f"trusted_principals takes IAM or STS ARNs, got {arn!r}")

        self.policy = iam.ManagedPolicy(
            self,
            "Policy",
            managed_policy_name=f"{role_name}-policy",
            description="Read pipelines, builds, logs and stacks. Never approve. Also the boundary.",
            document=policy_document(self),
        )
        principal: iam.IPrincipal = (
            iam.CompositePrincipal(*(iam.ArnPrincipal(arn) for arn in principals))
            if principals
            else iam.AccountRootPrincipal()
        )
        self.role = iam.Role(
            self,
            "Role",
            role_name=role_name,
            description="Claude sessions working on pipelines: read state and logs, never approve",
            assumed_by=principal,
            max_session_duration=cdk.Duration.hours(1),
            managed_policies=[self.policy],
            permissions_boundary=self.policy,
        )


class PipelineToolsStack(cdk.Stack):
    """One per account. IAM is global, so the region only decides where the stack lives."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        role_name: str = DEFAULT_ROLE_NAME,
        trusted_principals: Sequence[str] = (),
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)
        self.tools = PipelineToolsRole(
            self, "Tools", role_name=role_name, trusted_principals=trusted_principals
        )
        cdk.CfnOutput(
            self,
            "RoleArn",
            value=self.tools.role.role_arn,
            description="Set as role_arn in the AWS profile that Claude sessions use",
        )
