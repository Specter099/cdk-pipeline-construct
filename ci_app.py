#!/usr/bin/env python3
"""This repo's own pull-request checks and history backup. Deploy once from a machine with AWS access:

    cdk -a "python3 ci_app.py" deploy -c connection_arn=arn:aws:codeconnections:...

Add ``-c alarm_topic_arn=<SNS topic>`` to hear about a result that could not be posted or a failed
history backup.

The connection is the shared one from ``app.py`` (``SpecterGitHubConnection``). Account and region
come from CDK context or the CLI's ``CDK_DEFAULT_*`` environment.
"""

import os

import aws_cdk as cdk

from ci.ci_stack import LibraryCiStack

app = cdk.App()
connection_arn = app.node.try_get_context("connection_arn")
if not connection_arn:
    raise SystemExit("pass -c connection_arn=<the shared GitHub connection ARN>")
LibraryCiStack(
    app,
    "CdkPipelineConstructCi",
    connection_arn=connection_arn,
    alarm_topic_arn=app.node.try_get_context("alarm_topic_arn"),
    env=cdk.Environment(
        account=app.node.try_get_context("account") or os.environ.get("CDK_DEFAULT_ACCOUNT"),
        region=app.node.try_get_context("region") or os.environ.get("CDK_DEFAULT_REGION"),
    ),
    # The default synthesizer, not a bootstrapless one: the commit-status function is an asset, so
    # the account's CDK bootstrap bucket is needed as well as its roles.
)
app.synth()
