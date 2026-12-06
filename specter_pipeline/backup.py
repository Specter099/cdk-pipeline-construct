"""Source backup: each pipeline run copies the commit's code to an S3 bucket you name.

The Build stage gets a second action beside Synth, ``Backup``, so a run backs up its code before
anything else can fail it (a broken synth or self-mutation still leaves a backup). It is a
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
"""

from __future__ import annotations

import dataclasses
import re

import aws_cdk as cdk
from aws_cdk import aws_iam as iam

#: The action's name in the Build stage, and the step name in its project's description.
BACKUP_ACTION = "Backup"
#: The commit CodePipeline fetched, passed to the action as a pipeline variable.
COMMIT_ENV = "SOURCE_COMMIT_ID"
BUCKET_ENV = "SOURCE_BACKUP_BUCKET"
PREFIX_ENV = "SOURCE_BACKUP_PREFIX"
OWNER_ENV = "SOURCE_BACKUP_BUCKET_OWNER"
#: The backup's local file (in /tmp, so it never packs itself).
ARCHIVE = "/tmp/source.tar.gz"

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

    For a bucket in another account, its bucket policy must also allow ``s3:PutObject`` under
    the prefix to the backup project's role (``StandardPipeline.source_backup.role``)."""

    bucket: str
    prefix: str | None = None
    bucket_owner: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.bucket, str):
            raise TypeError(f"SourceBackup bucket must be a bucket name, got {self.bucket!r}")
        if not cdk.Token.is_unresolved(self.bucket) and (
            not _BUCKET.fullmatch(self.bucket) or ".." in self.bucket or _IP.fullmatch(self.bucket)
        ):
            raise ValueError(
                f"SourceBackup bucket must be an S3 bucket name (no s3://, no path), got {self.bucket!r}"
            )
        if self.prefix is not None and (
            not isinstance(self.prefix, str)
            or not _PREFIX.fullmatch(self.prefix)
            or any(part in (".", "..") for part in self.prefix.split("/"))
        ):
            raise ValueError(
                "SourceBackup prefix must be one or more folders ending in '/', such as "
                f"'backups/my-repo/' (letters, digits, _ . = -; no leading '/'), got {self.prefix!r}"
            )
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

    def owner(self) -> str:
        """The account that must own the bucket."""
        return self.bucket_owner if self.bucket_owner is not None else cdk.Aws.ACCOUNT_ID

    def environment(self, repo: str) -> dict[str, str]:
        """The backup project's variables (besides ``CI=true``); the commit comes from the action."""
        return {
            BUCKET_ENV: self.bucket,
            PREFIX_ENV: self.key_prefix(repo),
            OWNER_ENV: self.owner(),
        }

    def policy_statements(self, repo: str) -> list[iam.PolicyStatement]:
        """Put objects under the repo's prefix, in a bucket the expected account owns. Nothing
        else in the backup bucket: no read, list or delete. (AbortMultipartUpload lets a failed
        large upload clean up its parts; it cannot touch a stored object.)"""
        return [
            iam.PolicyStatement(
                actions=["s3:PutObject", "s3:AbortMultipartUpload"],
                resources=[f"arn:{cdk.Aws.PARTITION}:s3:::{self.bucket}/{self.key_prefix(repo)}*"],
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
        (
            f'aws s3 cp --only-show-errors --expected-bucket-owner "${OWNER_ENV}" {ARCHIVE} '
            f'"s3://${BUCKET_ENV}/${PREFIX_ENV}${COMMIT_ENV}.tar.gz"'
        ),
        f'echo "backed up to s3://${BUCKET_ENV}/${PREFIX_ENV}${COMMIT_ENV}.tar.gz"',
    ]
