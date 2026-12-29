"""Every CDK app in this repo synthesizes when run the way the CDK CLI runs it.

The stack tests build each stack themselves, so they cannot see a mistake in the app file: ci_app.py
gave its stack a synthesizer that refuses assets after the stack had gained a Lambda function, and
could not be deployed while every test passed.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ACCOUNT = "0" * 12
CONN = f"arn:aws:codeconnections:us-east-1:{ACCOUNT}:connection/abc"

#: Each app file, the context its docstring asks for, and the stack it deploys.
APPS = {
    "app.py": ({}, "SpecterGitHubConnection"),
    "ci_app.py": ({"connection_arn": CONN}, "CdkPipelineConstructCi"),
    "tools_app.py": ({}, "ClaudePipelineTools"),
    "claude_events/app.py": ({}, "PipelineEventsToClaude"),
    "shared_alarm/app.py": ({"notification_emails": "a@example.com"}, "PipelineSharedDeadLetters"),
    "updater/app.py": ({"connection_arn": CONN}, "PipelinePinUpdater"),
    "console/app.py": ({"settings": "console/settings.example.toml"}, "PipelineConsole"),
}


def test_every_app_file_is_covered():
    tracked = {
        str(p.relative_to(ROOT))
        for pattern in ("*app.py", "*/app.py")
        for p in ROOT.glob(pattern)
    }
    assert tracked == set(APPS), "add the new app to APPS, so that a broken one fails here"


@pytest.mark.parametrize("app", APPS)
def test_the_app_synthesizes(app, tmp_path):
    context, stack = APPS[app]
    # What `cdk -a "python3 <app>" synth -c key=value` sets for the app; no CLI and no AWS access.
    env = {
        **os.environ,
        "CDK_OUTDIR": str(tmp_path),
        "CDK_CONTEXT_JSON": json.dumps(context),
        "CDK_DEFAULT_ACCOUNT": ACCOUNT,
        "CDK_DEFAULT_REGION": "us-east-1",
    }
    run = subprocess.run(
        [sys.executable, app],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=300, check=False,
    )
    assert run.returncode == 0, run.stderr[-3000:]
    assert json.loads((tmp_path / f"{stack}.template.json").read_text())["Resources"]
