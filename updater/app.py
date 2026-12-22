#!/usr/bin/env python3
"""CDK app for PipelinePinUpdater. Deploy once per account, from the repository root:

cdk -a "python3 updater/app.py" deploy -c connection_arn=arn:aws:codeconnections:... \
    -c notification_emails=<address>[,<address>]

Account and region come from context (-c account=... -c region=...) or the CLI's environment.
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import aws_cdk as cdk

from updater.stack import PipelinePinUpdaterStack

app = cdk.App()
connection_arn = app.node.try_get_context("connection_arn")
if not connection_arn:
    raise SystemExit("pass -c connection_arn=<the shared GitHub connection ARN>")
emails = app.node.try_get_context("notification_emails") or ""
PipelinePinUpdaterStack(
    app,
    "PipelinePinUpdater",
    connection_arn=connection_arn,
    notification_emails=[e.strip() for e in emails.split(",") if e.strip()],
    env=cdk.Environment(
        account=app.node.try_get_context("account") or os.environ.get("CDK_DEFAULT_ACCOUNT"),
        region=app.node.try_get_context("region") or os.environ.get("CDK_DEFAULT_REGION"),
    ),
    description="Opens PRs that move pipeline repos to the latest specter-pipeline release",
    # No assets, so no bootstrap bucket (the script is in the buildspec).
    synthesizer=cdk.BootstraplessSynthesizer(),
)
app.synth()
