#!/usr/bin/env python3
"""CDK app for the pipeline console. Run from the repository root:

cdk -a "python3 console/app.py" deploy

Parameters come from console/settings.toml, or from the file named by -c settings=<path>.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import aws_cdk as cdk

from console import settings
from console.stack import PipelineConsoleStack

app = cdk.App()
try:
    config = settings.load(app.node.try_get_context("settings") or settings.DEFAULT_PATH)
except (OSError, ValueError) as error:
    raise SystemExit(f"pipeline console: {error}") from None
PipelineConsoleStack(
    app,
    config.stack_name,
    config=config,
    env=cdk.Environment(account=config.account, region=config.region),
    description="Read-only web console over CodePipeline",
)
app.synth()
