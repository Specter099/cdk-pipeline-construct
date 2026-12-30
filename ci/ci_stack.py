"""This repo's own CI: the library's PullRequestChecks, pointed at itself.

Every pull request to Specter099/cdk-pipeline-construct gets a commit status per check, from the
same webhook path that consuming repos use: ``specter/<check>`` from ``CommitStatusReporter`` (it
needs the GitHub App set up). CodeBuild posts its own status as well. Nothing here deploys anything,
and the PR-check roles hold only CloudWatch Logs and the GitHub connection token.

The repo has no pipeline, so the daily backup of its Git history (every branch and tag, see
``specter_pipeline/backup.py``) runs from this stack too. Its role may only put objects under this
repo's own prefix in the shared backup bucket.

The ``ec2-smoke`` check doubles as the live test of EC2 compute: on the Amazon Linux 2023 standard
6.0 image it must find Python 3.12 (selected through pyenv) and the pinned Node 22.
"""

from __future__ import annotations

import aws_cdk as cdk
from aws_cdk import aws_sns as sns
from constructs import Construct

from specter_pipeline import (
    CommitStatusReporter,
    DeadLetters,
    Ec2,
    Gate,
    PullRequestChecks,
    Runtime,
    SourceBackup,
)
from specter_pipeline.backup import GitHistoryBackup
from specter_pipeline.costs import COST_TAG_KEY
from specter_pipeline.presets import PIP_AUDIT
from specter_pipeline.retention import expire_build_logs

REPO = "Specter099/cdk-pipeline-construct"
NAME_PREFIX = "cdk-pipeline-construct"

#: The shared backup bucket (same account, versioned). Bundles go to pipeline-history/<REPO>/.
HISTORY_BACKUP = SourceBackup(
    bucket="github-repo-backup-1b114b0d7fd4",
    history_schedule="cron(7 3 * * ? *)",  # 03:07 UTC daily (spread from other repos)
)
DEV_INSTALL = ["pip install -r requirements-dev.txt -c constraints-dev.txt"]
LINT_INSTALL = "pip install ruff -c constraints-dev.txt"

#: Advisories the audit skips, all in docutils 0.19 (fixed in 0.23.1). It comes with awscli, whose
#: newest release (1.46.3) allows no later docutils, and awscli is a test dependency only: nothing
#: that installs specter-pipeline gets it. Remove both once awscli accepts docutils 0.23.1.
IGNORED_ADVISORIES = ("CVE-2026-144963", "CVE-2026-144966")

CI_GATES = [
    # Lint needs ruff alone, not aws-cdk-lib and the rest of the dev install. The constraints
    # file pins it, so this is the same ruff the dev install would bring.
    Gate("lint", ["ruff check ."], Runtime.PYTHON, install=[LINT_INSTALL]),
    # The tests import aws_cdk, whose jsii runtime needs Node. On Lambda at its largest size: the
    # suite is about five minutes of CPU, and `-n auto` runs one pytest-xdist worker per vCPU (6
    # at 10 GB), so it should end well inside Lambda's 15 minutes (it took about 2.5 on an EC2
    # medium). Lambda bills by the second, $0.006 a minute at this size; the medium billed $0.01 for
    # each started minute. If the suite ever nears 15 minutes, split it into two gates before going back to EC2.
    Gate("tests", ["pytest -q -n auto"], Runtime.PYTHON_NODE, install=DEV_INSTALL, memory_gb=10),
    Gate(
        "dependency-audit",
        [" ".join(["pip-audit --skip-editable", *(f"--ignore-vuln {v}" for v in IGNORED_ADVISORIES)])],
        Runtime.PYTHON,
        # pip-audit audits the whole venv, pip included: the pip that venv bundles has known
        # advisories, so bring it up to date first.
        install=["python -m pip install --upgrade pip", *DEV_INSTALL, f"pip install {PIP_AUDIT}"],
    ),
    Gate(
        "ec2-smoke",
        [
            'python --version 2>&1 | grep -E "^Python 3\\.12\\." || { echo "not Python 3.12"; exit 1; }',
            'node --version | grep -E "^v22\\." || { echo "not the pinned Node 22"; exit 1; }',
            "command -v node | grep -q '^/tmp/nodejs/bin/node$' || { echo \"node is not the pinned tarball\"; exit 1; }",
            "python -c 'import sys; print(sys.executable)'",
        ],
        Runtime.PYTHON_NODE,
        ec2=Ec2("small", 15),
    ),
]


class LibraryCiStack(cdk.Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        connection_arn: str,
        alarm_topic_arn: str | None = None,
        **kwargs,
    ) -> None:
        """``alarm_topic_arn``: an SNS topic told when a check's result could not be posted or the
        history backup failed. Its policy must let ``cloudwatch.amazonaws.com`` and
        ``events.amazonaws.com`` publish."""
        super().__init__(scope, construct_id, **kwargs)
        # As a pipeline tags itself: without it these checks show up in the bill under no name.
        cdk.Tags.of(self).add(COST_TAG_KEY, NAME_PREFIX)
        alarm_topic = (
            sns.Topic.from_topic_arn(self, "AlarmTopic", alarm_topic_arn) if alarm_topic_arn else None
        )
        self.checks = PullRequestChecks(
            self,
            "PullRequestChecks",
            repo=REPO,
            base_branch="main",
            connection_arn=connection_arn,
            gates=CI_GATES,
            name_prefix=NAME_PREFIX,
            # The reporter below posts specter/<check>. CodeBuild ignores this for webhook builds
            # and posts its own status too (see PullRequestChecks).
            report_build_status=False,
        )
        # Results as specter/<check>: CodeBuild reports its own under its default name only.
        self.statuses = CommitStatusReporter(
            self,
            "CommitStatuses",
            repo=REPO,
            pipeline_name=None,
            pr_checks=self.checks.gate_by_project,
            dead_letters=DeadLetters(
                self,
                "DeadLetters",
                subject=REPO,
                topic=alarm_topic,
            ),
        )
        if alarm_topic is None:
            cdk.Annotations.of(self).add_warning_v2(
                "specter-pipeline-ci:no-alarm-topic",
                "nobody hears a failed history backup: pass -c alarm_topic_arn=<SNS topic>",
            )
        self.history_backup = GitHistoryBackup(
            self,
            "HistoryBackup",
            repo=REPO,
            branch="main",
            connection_arn=connection_arn,
            backup=HISTORY_BACKUP,
            topic=alarm_topic or sns.Topic(self, "Alarms", enforce_ssl=True),
            name_prefix=NAME_PREFIX,
        )
        # The checks do this for themselves; the backup is outside them.
        expire_build_logs(self.history_backup)
