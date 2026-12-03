#!/usr/bin/env python3
"""CDK app for the pipeline console. Run from the repository root:

cdk -a "python3 console/app.py" deploy -c user_pool_id=... -c auth_domain=... \\
    [-c domain_name=... -c hosted_zone_name=...]
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import aws_cdk as cdk

from console.stack import PipelineConsoleStack

app = cdk.App()


def required(key: str) -> str:
    value = app.node.try_get_context(key)
    if not value:
        raise SystemExit(f"pass -c {key}=...")
    return value


PipelineConsoleStack(
    app,
    "PipelineConsole",
    user_pool_id=required("user_pool_id"),
    auth_domain=required("auth_domain"),
    approvers_group=app.node.try_get_context("approvers_group") or "approvers",
    domain_name=app.node.try_get_context("domain_name"),
    hosted_zone_name=app.node.try_get_context("hosted_zone_name"),
    # us-east-1: where CloudFront certificates live
    env=cdk.Environment(account=os.environ.get("CDK_DEFAULT_ACCOUNT"), region="us-east-1"),
    description="Read-only web console over CodePipeline",
)
app.synth()
