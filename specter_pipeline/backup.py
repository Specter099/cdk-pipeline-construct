"""Source backup: each pipeline run copies the commit's code to an S3 bucket you name.

The Build stage gets a second action beside Synth, ``Backup``, so a run backs up its code before
anything else can fail it (a broken synth or pipeline update still leaves a backup). It is a
CodeBuild project on Lambda compute whose commands only the construct writes: it packs the
source artifact (the files at the commit, as CodePipeline fetched them; no ``.git`` history) into
a tar.gz and uploads it to

    s3://<bucket>/<prefix><commit>.tar.gz        prefix default: pipeline-source/<owner>/<name>/

Why not CodePipeline's own S3 deploy action: its object key documents only ``{datetime}`` and
``{uuid}``, not the commit, and CDK grants its role ``s3:DeleteObject*`` on the whole bucket.

The project's role may put objects under that prefix only, and only into a bucket owned by the
expected account (an IAM condition, and the CLI's ``--expected-bucket-owner``, so a bucket name
that changed hands never receives the code). It cannot read, list or delete anything in the
backup bucket. A re-run of the same commit writes the same key again: keep versioning on in the
bucket so no backup is ever lost to an overwrite.

Git history (``history_schedule=``): the source artifact has no ``.git``, so history comes from a
separate CodeBuild project on a schedule, like the Terraform drift check. It clones the pipeline's
branch with full history through the shared connection and refuses a shallow clone. CodeBuild's
clone keeps every other branch as ``refs/remotes/origin/*``, so each is first made a local branch;
then every branch and tag is packed with ``git bundle create``, verified, and uploaded to

    s3://<bucket>/<history prefix><date>-<commit>.bundle   default: pipeline-history/<owner>/<name>/

Restore with ``git clone --mirror <file>.bundle``: every branch and tag comes back as it is on
GitHub. Same put-only, owner-pinned role as the per-run backup,
plus the connection token for its own checkout. A failed run is published to the pipeline's topic.
"""

from __future__ import annotations

import dataclasses
import re

import aws_cdk as cdk
from aws_cdk import aws_codebuild as codebuild
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_sns as sns
from constructs import Construct

from .compute import build_environment, project_prefix
from .runtimes import Arch, Runtime

#: The action's name in the Build stage, and the step name in its project's description.
BACKUP_ACTION = "Backup"
#: The commit CodePipeline fetched, passed to the action as a pipeline variable.
COMMIT_ENV = "SOURCE_COMMIT_ID"
BUCKET_ENV = "SOURCE_BACKUP_BUCKET"
PREFIX_ENV = "SOURCE_BACKUP_PREFIX"
OWNER_ENV = "SOURCE_BACKUP_BUCKET_OWNER"
#: The backup's local file (in /tmp, so it never packs itself).
ARCHIVE = "/tmp/source.tar.gz"
#: The history backup's local file.
BUNDLE = "/tmp/history.bundle"
#: Build states of the history backup reported to the notification topic.
_REPORTED = ("FAILED", "STOPPED", "TIMED_OUT", "FAULT")

_BUCKET = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
_IP = re.compile(r"\d+\.\d+\.\d+\.\d+")
_PREFIX = re.compile(r"(?:[A-Za-z0-9_.=-]+/)+")
_ACCOUNT = re.compile(r"\d{12}")


@dataclasses.dataclass(frozen=True)
class SourceBackup:
    """Back up each run's source to ``s3://{bucket}/{prefix}{commit}.tar.gz``.

    ``bucket`` is an existing bucket's name, in any account or region, or a CDK token for one
    made in the same app. ``prefix`` defaults to ``pipeline-source/<owner>/<name>/``, so many
    repos can share one bucket and each role writes under its own repo only. ``bucket_owner`` is
    the 12-digit account that owns the bucket, default the pipeline's own account; the upload is
    refused if anyone else owns it.

    ``history_schedule`` (``cron(...)`` or ``rate(...)``, EventBridge syntax, UTC) adds a scheduled
    backup of the Git history as a ``git bundle`` under ``history_prefix`` (default
    ``pipeline-history/<owner>/<name>/``).

    For a bucket in another account, its bucket policy must also allow ``s3:PutObject`` under
    the prefix to the backup project's role (``StandardPipeline.source_backup.role``), and under
    the history prefix to ``StandardPipeline.history_backup.project.role``."""

    bucket: str
    prefix: str | None = None
    bucket_owner: str | None = None
    #: ``cron(...)`` or ``rate(...)``: also back up the Git history on this schedule.
    history_schedule: str | None = None
    #: Where history bundles go; default ``pipeline-history/<owner>/<name>/``.
    history_prefix: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.bucket, str):
            raise TypeError(f"SourceBackup bucket must be a bucket name, got {self.bucket!r}")
        if not cdk.Token.is_unresolved(self.bucket) and (
            not _BUCKET.fullmatch(self.bucket) or ".." in self.bucket or _IP.fullmatch(self.bucket)
        ):
            raise ValueError(
                f"SourceBackup bucket must be an S3 bucket name (no s3://, no path), got {self.bucket!r}"
            )
        for field in ("prefix", "history_prefix"):
            value = getattr(self, field)
            if value is not None and (
                not isinstance(value, str)
                or not _PREFIX.fullmatch(value)
                or any(part in (".", "..") for part in value.split("/"))
            ):
                raise ValueError(
                    f"SourceBackup {field} must be one or more folders ending in '/', such as "
                    f"'backups/my-repo/' (letters, digits, _ . = -; no leading '/'), got {value!r}"
                )
        if self.history_schedule is not None and not (
            isinstance(self.history_schedule, str)
            and self.history_schedule.startswith(("cron(", "rate("))
            and self.history_schedule.endswith(")")
        ):
            raise ValueError(
                f"SourceBackup history_schedule must be a cron(...) or rate(...) expression, "
                f"got {self.history_schedule!r}"
            )
        if self.history_prefix is not None and self.history_schedule is None:
            raise ValueError("SourceBackup history_prefix needs history_schedule")
        if self.bucket_owner is not None and not (
            isinstance(self.bucket_owner, str)
            and (cdk.Token.is_unresolved(self.bucket_owner) or _ACCOUNT.fullmatch(self.bucket_owner))
        ):
            raise ValueError(
                f"SourceBackup bucket_owner must be a 12-digit account id, got {self.bucket_owner!r}"
            )

    def key_prefix(self, repo: str) -> str:
        """Where this repo's backups go: the given prefix, or ``pipeline-source/<owner>/<name>/``."""
        return self.prefix if self.prefix is not None else f"pipeline-source/{repo}/"

    def history_key_prefix(self, repo: str) -> str:
        """Where this repo's history bundles go."""
        return self.history_prefix if self.history_prefix is not None else f"pipeline-history/{repo}/"

    def owner(self) -> str:
        """The account that must own the bucket."""
        return self.bucket_owner if self.bucket_owner is not None else cdk.Aws.ACCOUNT_ID

    def environment(self, repo: str, *, history: bool = False) -> dict[str, str]:
        """A backup project's variables (besides ``CI=true``); the commit comes from the action
        (per run) or the checkout (history)."""
        return {
            BUCKET_ENV: self.bucket,
            PREFIX_ENV: self.history_key_prefix(repo) if history else self.key_prefix(repo),
            OWNER_ENV: self.owner(),
        }

    def policy_statements(self, repo: str, *, history: bool = False) -> list[iam.PolicyStatement]:
        """Put objects under the repo's prefix, in a bucket the expected account owns. Nothing
        else in the backup bucket: no read, list or delete. The upload is one ``PutObject``
        (``aws s3api put-object``, up to 5 GB), so no multipart permission is needed."""
        return [
            iam.PolicyStatement(
                actions=["s3:PutObject"],
                resources=[f"arn:{cdk.Aws.PARTITION}:s3:::{self.bucket}/{self.environment(repo, history=history)[PREFIX_ENV]}*"],
                conditions={"StringEquals": {"aws:ResourceAccount": self.owner()}},
            )
        ]


def backup_commands() -> list[str]:
    """The backup project's only commands. Nothing from the repo runs: its files are data."""
    return [
        # The commit CodePipeline fetched. An unresolved variable would otherwise name the object.
        (
            f'printf "%s\\n" "${COMMIT_ENV}" | grep -Eqx "[0-9a-f]{{40}}([0-9a-f]{{24}})?" '
            f'|| {{ echo "not a commit id: ${COMMIT_ENV}"; exit 1; }}'
        ),
        # tar stores symlinks as links and never follows one out of the checkout.
        f'tar -czf {ARCHIVE} -C "$CODEBUILD_SRC_DIR" .',
        # s3api, not `aws s3 cp`: only the s3api commands take --expected-bucket-owner.
        (
            f'aws s3api put-object --expected-bucket-owner "${OWNER_ENV}" --bucket "${BUCKET_ENV}" '
            f'--key "${PREFIX_ENV}${COMMIT_ENV}.tar.gz" --body {ARCHIVE} --output text --query ETag'
        ),
        f'echo "backed up to s3://${BUCKET_ENV}/${PREFIX_ENV}${COMMIT_ENV}.tar.gz"',
    ]


def history_commands() -> list[str]:
    """The history project's only commands. Nothing from the repo runs: git only reads it."""
    return [
        # On Lambda compute the checkout may belong to another user; git would refuse to read it.
        'git config --global --add safe.directory "$CODEBUILD_SRC_DIR"',
        (
            '[ "$(git rev-parse --is-shallow-repository)" = false ] '
            '|| { echo "shallow clone: the history is incomplete"; exit 1; }'
        ),
        # The clone has only the checked-out branch under refs/heads; the others are remote-tracking
        # refs, which a restore would not bring back as branches. Make each one a local branch.
        (
            "git for-each-ref --format='%(refname:lstrip=3)' refs/remotes/origin/ | while read -r b; do "
            '[ "$b" = HEAD ] || git update-ref "refs/heads/$b" "refs/remotes/origin/$b" || exit 1; done'
        ),
        # What the bundle holds, in the log: every branch and tag.
        "git for-each-ref --format='%(refname) %(objectname:short)' refs/heads refs/tags",
        f"git bundle create {BUNDLE} HEAD --branches --tags",
        f"git bundle verify {BUNDLE}",
        (
            f'aws s3api put-object --expected-bucket-owner "${OWNER_ENV}" --bucket "${BUCKET_ENV}" '
            f'--key "${PREFIX_ENV}$(date -u +%Y-%m-%d)-$(git rev-parse HEAD).bundle" --body {BUNDLE} '
            "--output text --query ETag"
        ),
        f'echo "history backed up to s3://${BUCKET_ENV}/${PREFIX_ENV}"',
    ]


class GitHistoryBackup(Construct):
    """A scheduled ``git bundle`` of the pipeline's repo to S3 (see the module docstring)."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        repo: str,
        branch: str,
        connection_arn: str,
        backup: SourceBackup,
        topic: sns.ITopic,
        name_prefix: str,
        arch: Arch = Arch.X86_64,
    ) -> None:
        super().__init__(scope, construct_id)
        assert backup.history_schedule is not None
        owner, _, repo_name = repo.partition("/")
        self.project = codebuild.Project(
            self,
            "Project",
            project_name=f"{project_prefix(name_prefix)}-history-backup",
            description=f"Git history backup for {repo}",
            # Full history: CodeBuild clones every commit when no depth is set.
            source=codebuild.Source.git_hub(
                owner=owner, repo=repo_name, branch_or_ref=branch, webhook=False,
                report_build_status=False,
            ),
            environment=build_environment(Runtime.PYTHON, 1, None, arch),
            environment_variables={
                key: codebuild.BuildEnvironmentVariable(value=value)
                for key, value in {"CI": "true", **backup.environment(repo, history=True)}.items()
            },
            build_spec=codebuild.BuildSpec.from_object(
                {"version": "0.2", "phases": {"build": {"commands": history_commands()}}}
            ),
        )
        cfn = self.project.node.default_child
        cfn.add_property_override(
            "Source.Auth", {"Type": "CODECONNECTIONS", "Resource": connection_arn}
        )
        for statement in backup.policy_statements(repo, history=True):
            self.project.add_to_role_policy(statement)
        # Its own policy, ordered before the project: CodeBuild checks the grant at CreateProject
        # time (see drift.py).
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
        events.Rule(
            self, "Schedule", schedule=events.Schedule.expression(backup.history_schedule),
            description=f"Git history backup for {repo}",
            targets=[targets.CodeBuildProject(self.project)],
        )
        events.Rule(
            self, "Failed",
            description=f"Git history backup for {repo} did not finish",
            event_pattern=events.EventPattern(
                source=["aws.codebuild"],
                detail_type=["CodeBuild Build State Change"],
                detail={"build-status": list(_REPORTED), "project-name": [self.project.project_name]},
            ),
            targets=[targets.SnsTopic(topic, message=events.RuleTargetInput.from_text(
                f"Git history backup for {repo} ended "
                f"{events.EventField.from_path('$.detail.build-status')}. The build log says why: "
                f"{events.EventField.from_path('$.detail.build-id')}"
            ))],
        )
