#!/usr/bin/env python3
"""CDK app for PipelineEventsToClaude. Run from the repository root:

cdk -a "python3 claude_events/app.py" deploy

Optional context: -c console_url=https://<your pipeline console> -c secret_name=<name>
-c alarm_topic_arn=<SNS topic told when an event could not be sent>.
Account and region come from context (-c account=... -c region=...) or the CLI's environment.
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import aws_cdk as cdk

from claude_events.stack import DEFAULT_SECRET, PipelineEventsToClaudeStack

app = cdk.App()
PipelineEventsToClaudeStack(
    app,
    "PipelineEventsToClaude",
    secret_name=app.node.try_get_context("secret_name") or DEFAULT_SECRET,
    console_url=app.node.try_get_context("console_url"),
    alarm_topic_arn=app.node.try_get_context("alarm_topic_arn"),
    env=cdk.Environment(
        account=app.node.try_get_context("account") or os.environ.get("CDK_DEFAULT_ACCOUNT"),
        region=app.node.try_get_context("region") or os.environ.get("CDK_DEFAULT_REGION"),
    ),
    description="Sends CodePipeline failures and approvals to Claude",
)
app.synth()
