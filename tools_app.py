#!/usr/bin/env python3
"""The IAM role Claude sessions use to look at pipelines. Deploy once per account:

    cdk -a "python3 tools_app.py" deploy

Optional context: ``-c role_name=...`` and ``-c trusted=<arn>[,<arn>...]`` (who may assume the
role; the account itself when left out). Account and region come from CDK context or the CLI's
``CDK_DEFAULT_*`` environment.
"""

import os

import aws_cdk as cdk

from specter_pipeline import PipelineToolsStack
from specter_pipeline.tools_role import DEFAULT_ROLE_NAME

app = cdk.App()
trusted = [a.strip() for a in (app.node.try_get_context("trusted") or "").split(",") if a.strip()]
try:
    PipelineToolsStack(
        app,
        "ClaudePipelineTools",
        role_name=app.node.try_get_context("role_name") or DEFAULT_ROLE_NAME,
        trusted_principals=trusted,
        env=cdk.Environment(
            account=app.node.try_get_context("account") or os.environ.get("CDK_DEFAULT_ACCOUNT"),
            region=app.node.try_get_context("region") or os.environ.get("CDK_DEFAULT_REGION"),
        ),
        description="IAM role for Claude sessions: read pipelines and logs, never approve",
        # No assets, so no bootstrap bucket; CloudFormation still deploys through the account's
        # CDK bootstrap roles.
        synthesizer=cdk.BootstraplessSynthesizer(),
    )
except ValueError as error:
    raise SystemExit(f"pipeline tools: {error}") from None
app.synth()
