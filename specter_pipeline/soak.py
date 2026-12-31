"""Soak: watch the application after a deploy, and undo the deploy if it breaks.

``DeployStep(..., soak=Soak([HealthCheck("https://app.example.com/health")]))`` does two things:

* The pipeline's stack gets a small function that asks each URL once a minute, and an alarm that
  goes off after three bad minutes in a row (``SiteCheck``).
* The deploy hands that alarm to CloudFormation as a *rollback trigger*. CloudFormation then keeps
  the update open for ``minutes`` after the last resource changed. If the alarm goes off, it puts
  every resource of that stack back as it was, and the deploy fails like any other failed update.

CloudFormation does the undoing, not CodePipeline. CodePipeline can also roll a stage back, but only
to a run from the same version of the pipeline, and it runs the stage's actions again, of which the
manual approval is one.

What a rollback does not undo: data that was written or deleted, stacks that finished earlier in the
same deploy, and post-deploy steps. (A ``PostDeployStep`` starts only after the soak.)

If an alarm is already on when the deploy starts, the application was broken before it. There is
nothing good to go back to, and the deploy may be the repair, so it goes ahead without a soak and
says so in the build log.
"""

from __future__ import annotations

import dataclasses
import json
import re
import shlex
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import urlsplit

import aws_cdk as cdk
from aws_cdk import aws_cloudwatch as cloudwatch
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_sns as sns
from constructs import Construct

from .dead_letters import notify_of_alarm

HANDLER_DIR = Path(__file__).parent / "site_check"

#: CloudFormation takes at most five rollback triggers.
MAX_ALARMS = 5
#: The function must finish two rounds of every URL within its minute.
MAX_CHECKS = 4
#: The alarm needs three bad minutes, plus a minute or two for the metric to arrive.
MIN_MINUTES = 5
#: What a deploy may need besides the soak.
DEPLOY_MINUTES = 15
#: The oldest CDK CLI known to have the two flags below.
MIN_CLI_VERSION = (2, 1149, 0)

ALARMS_FLAG = "--rollback-trigger-alarm-arns"
MINUTES_FLAG = "--monitoring-time-minutes"

#: Exists while the deploy must go ahead without a soak.
SOAK_OFF_FILE = "/tmp/soak-off"


@dataclasses.dataclass(frozen=True)
class HealthCheck:
    """A URL that must answer with ``status``, and with ``contains`` somewhere in the page if given.

    Pick one that shows the application works and that no cache answers for it: CloudFront can keep
    serving a good copy of a page whose origin is broken. Redirects are not followed."""

    url: str
    status: int = 200
    contains: str = ""

    def __post_init__(self) -> None:
        parts = urlsplit(self.url)
        if parts.scheme != "https" or not parts.hostname or parts.username or cdk.Token.is_unresolved(self.url):
            raise ValueError(f"a health check takes a plain https:// URL, got {self.url!r}")
        if isinstance(self.status, bool) or not isinstance(self.status, int) or not 200 <= self.status <= 599:
            raise ValueError(f"health check status must be an HTTP status, got {self.status!r}")


@dataclasses.dataclass(frozen=True)
class Soak:
    """How long a deploy is watched, and by what.

    ``checks`` are asked once a minute, by a function in the pipeline's stack. ``alarms`` are the
    names of metric alarms that already exist in the pipeline's account and region, for example on
    the application's own errors. At least one of the two is needed.

    ``minutes=0`` turns the soak off again. CloudFormation remembers a stack's rollback triggers and
    fails every later update once their alarm is gone, so deploy once with ``Soak(minutes=0)``, which
    makes it forget them, before you remove ``soak=`` altogether.
    """

    checks: Sequence[HealthCheck] = ()
    alarms: Sequence[str] = ()
    minutes: int = 10

    def __post_init__(self) -> None:
        if isinstance(self.checks, HealthCheck) or isinstance(self.alarms, str):
            raise TypeError("soak checks and alarms are lists")
        object.__setattr__(self, "checks", tuple(self.checks))
        object.__setattr__(self, "alarms", tuple(self.alarms))
        if not all(isinstance(c, HealthCheck) for c in self.checks):
            raise TypeError("soak checks are HealthCheck(...) objects")
        if isinstance(self.minutes, bool) or not isinstance(self.minutes, int):
            raise TypeError(f"soak minutes must be a whole number, got {self.minutes!r}")
        if self.minutes == 0:
            if self.checks or self.alarms:
                raise ValueError("Soak(minutes=0) turns the soak off and takes no checks or alarms")
            return
        if not MIN_MINUTES <= self.minutes <= 180:
            raise ValueError(
                f"soak minutes must be {MIN_MINUTES} to 180 (a shorter soak ends before the alarm "
                f"can go off), or 0 for none, got {self.minutes}"
            )
        if not self.checks and not self.alarms:
            raise ValueError("a soak needs something to watch: checks=[...] or alarms=[...]")
        if len(self.checks) > MAX_CHECKS:
            raise ValueError(f"a soak takes at most {MAX_CHECKS} checks: they share one minute")
        for alarm in self.alarms:
            if not re.fullmatch(r"[A-Za-z0-9_./-]+", alarm):
                raise ValueError(f"soak alarms are alarm names, got {alarm!r}")
        if len(self.alarms) + bool(self.checks) > MAX_ALARMS:
            raise ValueError(f"CloudFormation watches at most {MAX_ALARMS} alarms (the checks are one)")

    def alarm_names(self, pipeline: str) -> list[str]:
        """Every alarm this soak watches. ``pipeline`` is the name AWS resources start with."""
        return [*([site_alarm_name(pipeline)] if self.checks else []), *self.alarms]


def site_alarm_name(pipeline: str) -> str:
    return f"{pipeline}-site-check"


def soak_args(alarm_arns: Sequence[str], minutes: int) -> list[str]:
    """The deploy's flags for this soak. With no alarms: the ones that make CloudFormation forget
    the triggers of an earlier soak. One ``--flag=value`` each, so that neither can take in the
    argument after it."""
    if not alarm_arns:
        return [f"{ALARMS_FLAG}=none"]
    return [*(f"{ALARMS_FLAG}={arn}" for arn in alarm_arns), f"{MINUTES_FLAG}={minutes}"]


def before_deploy_command(alarms: Sequence[str]) -> str:
    """Look at the alarms before the deploy. One that is on turns the soak off for this deploy; one
    that is missing or cannot be read stops the deploy, because the soak would then prove nothing."""
    names = " ".join(shlex.quote(a) for a in alarms)
    return "\n".join(
        [
            f"rm -f {SOAK_OFF_FILE}",
            f"for ALARM in {names}; do",
            ('  STATE=$(aws cloudwatch describe-alarms --alarm-types MetricAlarm --alarm-names "$ALARM"'
            " --query 'MetricAlarms[0].StateValue' --output text)"
            ' || { echo "cannot read the alarm $ALARM"; exit 1; }'),
            '  case "$STATE" in',
            '    OK|INSUFFICIENT_DATA) echo "$ALARM is $STATE" ;;',
            ('    ALARM) echo "WARNING: $ALARM was on before this deploy: deploying WITHOUT a soak"; '
            f"touch {SOAK_OFF_FILE} ;;"),
            '    *) echo "there is no alarm $ALARM"; exit 1 ;;',
            "  esac",
            "done",
        ]
    )


def either_command(without_soak: str, with_soak: str) -> str:
    return f"if [ -e {SOAK_OFF_FILE} ]; then {without_soak}; else {with_soak}; fi"


def split_either(command: str) -> tuple[str, str] | None:
    """The two deploys of an ``either_command``, or None if it is not one."""
    head, middle, tail = f"if [ -e {SOAK_OFF_FILE} ]; then ", "; else ", "; fi"
    if not command.startswith(head) or not command.endswith(tail) or command.count(middle) != 1:
        return None
    without_soak, with_soak = command[len(head) : -len(tail)].split(middle)
    return without_soak, with_soak


class SiteCheck(Construct):
    """The function that asks the URLs, and the alarm on its failures."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        name: str,
        checks: Sequence[HealthCheck],
        topic: sns.ITopic,
    ) -> None:
        """``name`` is what the pipeline's AWS names start with. ``topic`` hears when the alarm goes
        off, also when no deploy is running: the check never stops."""
        super().__init__(scope, construct_id)
        self.function = lambda_.Function(
            self,
            "Function",
            description=f"Asks once a minute whether what {name}-pipeline deploys still answers",
            runtime=lambda_.Runtime.PYTHON_3_13,
            architecture=lambda_.Architecture.ARM_64,
            handler="check.handler",
            code=lambda_.Code.from_asset(
                str(HANDLER_DIR), exclude=["__init__.py", "**/__pycache__", "*.pyc"]
            ),
            memory_size=128,
            # Two rounds of every URL, each up to its timeout.
            timeout=cdk.Duration.seconds(10 + 10 * len(checks)),
            # A retry would count one bad minute three times, in later minutes.
            retry_attempts=0,
            environment={"CHECKS": json.dumps([dataclasses.asdict(c) for c in checks])},
            log_group=logs.LogGroup(
                self,
                "Logs",
                retention=logs.RetentionDays.ONE_MONTH,
                removal_policy=cdk.RemovalPolicy.DESTROY,
            ),
        )
        events.Rule(
            self,
            "EveryMinute",
            description=f"{name}-pipeline: check what it deploys",
            schedule=events.Schedule.rate(cdk.Duration.minutes(1)),
            targets=[targets.LambdaFunction(self.function, retry_attempts=0)],
        )
        self.alarm = cloudwatch.Alarm(
            self,
            "Alarm",
            alarm_name=site_alarm_name(name),
            alarm_description=(
                f"What {name}-pipeline deploys has not answered as it should for three minutes: "
                + ", ".join(c.url for c in checks)
                + ". A deploy that is still being watched is rolled back. The reason is in the log "
                f"group of {name}-pipeline's site check."
            ),
            metric=self.function.metric_errors(period=cdk.Duration.minutes(1), statistic="Sum"),
            threshold=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            evaluation_periods=3,
            # A check that does not run proves nothing, so silence counts as broken.
            treat_missing_data=cloudwatch.TreatMissingData.BREACHING,
        )
        notify_of_alarm(self, self.alarm, topic)


def alarm_arn(stack: cdk.Stack, alarm: str) -> str:
    return stack.format_arn(
        service="cloudwatch",
        resource="alarm",
        resource_name=alarm,
        arn_format=cdk.ArnFormat.COLON_RESOURCE_NAME,
    )


def read_alarms_statement(arns: Sequence[str]) -> iam.PolicyStatement:
    return iam.PolicyStatement(actions=["cloudwatch:DescribeAlarms"], resources=list(arns))
