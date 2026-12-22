"""Build logs that expire.

A CodeBuild project with no log settings writes to ``/aws/codebuild/<project>``, a log group that
CodeBuild creates itself and CloudWatch keeps forever. ``expire_build_logs`` gives each project a
log group of its own that CloudFormation manages, with a retention.

The names stay under ``/aws/codebuild/``, which is where the read-only tools role and the Claude
events function may read. They always hold one more "/" than CodeBuild's own name for the project
could: that group already exists for a project that has run, and creating it again would fail.
"""

from __future__ import annotations

import aws_cdk as cdk
from aws_cdk import aws_codebuild as codebuild
from aws_cdk import aws_logs as logs
from constructs import IConstruct

#: How long build logs are kept: past the longest wait for an approval (60 days), so the plan
#: behind a deploy can still be read when it is approved, and for some time after.
BUILD_LOG_RETENTION = logs.RetentionDays.THREE_MONTHS

LOG_PREFIX = "/aws/codebuild/"


def _group_name(project: codebuild.CfnProject, pipeline_name: str | None) -> str:
    # CDK Pipelines describes a step's project as "Pipeline step <...>/<stage>/<step>". The first
    # part is the stack's, and the same for two pipelines in one stack: use the pipeline's name.
    description = project.description or ""
    if pipeline_name and description.startswith("Pipeline step "):
        _, stage, step = description.rsplit("/", 2)
        return f"{LOG_PREFIX}{pipeline_name}/{stage}/{step}"
    if project.name:
        return f"{LOG_PREFIX}{project.name}/builds"
    return f"{LOG_PREFIX}{cdk.Names.unique_id(project)}/builds"


def expire_build_logs(scope: IConstruct, pipeline_name: str | None = None) -> None:
    """Give every CodeBuild project under ``scope`` that has no log settings a log group that
    expires. Call it last: it only sees projects that exist. ``pipeline_name`` is the
    CodePipeline's, when ``scope`` holds one."""
    for project in scope.node.find_all():
        if not isinstance(project, codebuild.Project):
            continue
        cfn = project.node.default_child
        if cfn.logs_config is not None:
            continue
        group = logs.LogGroup(
            project,
            "BuildLogs",
            log_group_name=_group_name(cfn, pipeline_name),
            retention=BUILD_LOG_RETENTION,
            removal_policy=cdk.RemovalPolicy.DESTROY,
        )
        group.grant_write(project)
        cfn.logs_config = codebuild.CfnProject.LogsConfigProperty(
            cloud_watch_logs=codebuild.CfnProject.CloudWatchLogsConfigProperty(
                status="ENABLED", group_name=group.log_group_name
            )
        )
