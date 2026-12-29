#!/usr/bin/env python3
"""CDK app for the dead-letter queue and alarm that pipelines share. Deploy once per account and
region, before the first pipeline with shared_dead_letters=True, from the repository root:

cdk -a "python3 shared_alarm/app.py" deploy -c notification_emails=<address>[,<address>]

Account and region come from context (-c account=... -c region=...) or the CLI's environment.
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import aws_cdk as cdk

from specter_pipeline import SharedDeadLettersStack

app = cdk.App()
emails = app.node.try_get_context("notification_emails") or ""
SharedDeadLettersStack(
    app,
    "PipelineSharedDeadLetters",
    notification_emails=[e.strip() for e in emails.split(",") if e.strip()],
    env=cdk.Environment(
        account=app.node.try_get_context("account") or os.environ.get("CDK_DEFAULT_ACCOUNT"),
        region=app.node.try_get_context("region") or os.environ.get("CDK_DEFAULT_REGION"),
    ),
    description="One dead-letter queue and alarm for every pipeline that shares them",
)
app.synth()
