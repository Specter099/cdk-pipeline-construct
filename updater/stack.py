"""PipelinePinUpdater: a daily CodeBuild run that moves consumer repos to the latest release, on
the rollout days (twice a month) or at once when the release is marked ``[urgent]``.

It replaces a GitHub Actions workflow that every consumer had to carry, which could not open its
pull request unless a setting was changed in each repo, and which took a branch left by such a
failure for a finished job.

GitHub access is the shared CodeConnections connection: CodeBuild hands a build the token it cloned
the source with (``git-credential-helper``). That token reaches every repo the connection's app is
installed on, as it does in every project that uses the connection. So the commands come only from
the deployed template: the build never runs a file from its checkout, and nothing starts it but the
schedule or someone with AWS access. In AWS the role can read pipeline definitions, write its own
log and nothing else.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import aws_cdk as cdk
from aws_cdk import aws_codebuild as codebuild
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sns_subscriptions as subscriptions
from constructs import Construct

from specter_pipeline import Runtime
from specter_pipeline.compute import build_environment
from specter_pipeline.retention import expire_build_logs

CONSTRUCT = "Specter099/cdk-pipeline-construct"
PROJECT_NAME = "specter-pipeline-updater"
#: Every day at 14:23 UTC. The script sends ordinary releases only on DEFAULT_ROLLOUT_DAYS and
#: an ``[urgent]`` one on any day, so the daily run is how an urgent release gets out quickly.
DEFAULT_SCHEDULE = "cron(23 14 * * ? *)"
#: Twice a month, each time with two more days in case a run fails (a second run changes nothing).
#: Every repo's update costs its checks, a pipeline run and an approval, so releases are batched.
DEFAULT_ROLLOUT_DAYS = (1, 2, 3, 15, 16, 17)
SCRIPT = Path(__file__).with_name("update.py")
_END = "END_OF_UPDATE_PY"


def commands() -> list[str]:
    script = SCRIPT.read_text()
    assert _END not in script
    return [f"cat > /tmp/update.py <<'{_END}'\n{script}{_END}", "python3 /tmp/update.py"]


class PipelinePinUpdaterStack(cdk.Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        connection_arn: str,
        schedule: str = DEFAULT_SCHEDULE,
        rollout_days: Sequence[int] = DEFAULT_ROLLOUT_DAYS,
        notification_emails: Sequence[str] = (),
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)
        if any(isinstance(day, bool) or not isinstance(day, int) or not 1 <= day <= 31 for day in rollout_days):
            raise ValueError(f"rollout_days are days of the month (1 to 31), got {list(rollout_days)!r}")
        owner, _, name = CONSTRUCT.partition("/")
        self.project = codebuild.Project(
            self,
            "Project",
            project_name=PROJECT_NAME,
            description="Opens PRs that move pipeline repos to the latest specter-pipeline release",
            # The checkout is not used: a source is what gives the build its GitHub credential.
            source=codebuild.Source.git_hub(
                owner=owner, repo=name, branch_or_ref="main", clone_depth=1, webhook=False,
                report_build_status=False,
            ),
            environment=build_environment(Runtime.PYTHON, 1, None),
            environment_variables={
                "CONSTRUCT": codebuild.BuildEnvironmentVariable(value=CONSTRUCT),
                # Start a build with DRY_RUN=true to see what it would do.
                "DRY_RUN": codebuild.BuildEnvironmentVariable(value="false"),
                # Start a build with ROLLOUT_DAYS=any to send the latest release now.
                "ROLLOUT_DAYS": codebuild.BuildEnvironmentVariable(
                    value=",".join(str(day) for day in sorted(set(rollout_days)))
                ),
            },
            build_spec=codebuild.BuildSpec.from_object({
                "version": "0.2",
                "env": {"git-credential-helper": "yes"},
                "phases": {"build": {"commands": commands()}},
            }),
        )
        cfn = self.project.node.default_child
        cfn.add_property_override(
            "Source.Auth", {"Type": "CODECONNECTIONS", "Resource": connection_arn}
        )
        self.project.add_to_role_policy(
            # ListPipelines takes no narrower resource than every pipeline of the region.
            iam.PolicyStatement(
                actions=["codepipeline:ListPipelines", "codepipeline:GetPipeline"],
                resources=[self.format_arn(service="codepipeline", resource="*")],
            )
        )
        # Its own policy, ordered before the project: CodeBuild checks the grant at CreateProject
        # time (see specter_pipeline/drift.py).
        assert self.project.role is not None
        grant = iam.Policy(
            self,
            "ConnectionGrant",
            roles=[self.project.role],
            statements=[
                iam.PolicyStatement(
                    actions=["codeconnections:GetConnectionToken", "codeconnections:GetConnection"],
                    resources=[connection_arn],
                )
            ],
        )
        cfn.node.add_dependency(grant)
        expire_build_logs(self)
        events.Rule(
            self, "Schedule",
            description="Move pipeline repos to the latest specter-pipeline release",
            schedule=events.Schedule.expression(schedule),
            targets=[targets.CodeBuildProject(self.project)],
        )

        self.topic = sns.Topic(self, "Failures", display_name="Pipeline updater", enforce_ssl=True)
        for email in notification_emails:
            self.topic.add_subscription(subscriptions.EmailSubscription(email))
        if not notification_emails:
            cdk.Annotations.of(self).add_warning_v2(
                "specter:updater-no-subscribers",
                "nobody hears about a failed run: pass -c notification_emails=<address>[,<address>]",
            )
        events.Rule(
            self, "Failed",
            description="The specter-pipeline updater did not finish",
            event_pattern=events.EventPattern(
                source=["aws.codebuild"],
                detail_type=["CodeBuild Build State Change"],
                detail={
                    "build-status": ["FAILED", "STOPPED", "TIMED_OUT", "FAULT"],
                    "project-name": [PROJECT_NAME],
                },
            ),
            targets=[targets.SnsTopic(self.topic, message=events.RuleTargetInput.from_text(
                "The specter-pipeline updater ended "
                f"{events.EventField.from_path('$.detail.build-status')}: at least one repo did not "
                "get its update. The build log says which: "
                f"{events.EventField.from_path('$.detail.build-id')}"
            ))],
        )
