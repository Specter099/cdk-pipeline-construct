"""Every build log expires, under a name CodeBuild has not already taken."""

import re

import aws_cdk as cdk
import pytest
from aws_cdk import aws_codebuild as codebuild
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3_assets as s3_assets
from aws_cdk.assertions import Template
from test_pipeline import CONN, ENV, GATES, POST, AppStage, build
from test_terraform_apply import ROOT, tf_build

from ci.ci_stack import LibraryCiStack
from specter_pipeline import SourceBackup, StandardPipeline
from specter_pipeline.retention import expire_build_logs
from specter_pipeline.testing import assert_standard_contract

REPO = "Specter099/demo"
BACKUP = SourceBackup(bucket="backup-bucket-test", history_schedule="cron(0 3 * * ? *)")


def _groups(t: Template) -> dict[str, str]:
    """{project logical id: its log group's name}, after checking that the group expires."""
    groups = t.find_resources("AWS::Logs::LogGroup")
    found = {}
    for lid, project in t.find_resources("AWS::CodeBuild::Project").items():
        settings = project["Properties"]["LogsConfig"]["CloudWatchLogs"]
        assert settings["Status"] == "ENABLED"
        group = groups[settings["GroupName"]["Ref"]]
        assert group["Properties"]["RetentionInDays"] == 90, lid
        assert group["DeletionPolicy"] == "Delete", lid  # or a second deploy could not create it
        found[lid] = group["Properties"]["LogGroupName"]
    return found


class AssetStage(AppStage):
    """An application with an asset, so CDK Pipelines adds its asset-publishing project."""

    def __init__(self, scope, stage_id, **kwargs):
        super().__init__(scope, stage_id, **kwargs)
        s3_assets.Asset(self.node.find_child("AppStack"), "A", path=__file__)


@pytest.fixture(scope="module")
def everything() -> Template:
    """Every kind of project the construct makes: steps, plan, apply, PR checks, drift, backups."""
    return tf_build(gates=GATES, drift_schedule="rate(1 day)", source_backup=BACKUP)


def test_every_project_has_its_own_group_that_expires(everything):
    names = list(_groups(everything).values())
    assert len(names) == len(set(names)) == 16
    assert set(names) >= {
        "/aws/codebuild/demo-pipeline/Build/Synth",
        "/aws/codebuild/demo-pipeline/Build/Backup",
        "/aws/codebuild/demo-pipeline/Build/Compare-pipeline",
        "/aws/codebuild/demo-pipeline/UpdatePipeline/Update-pipeline",
        "/aws/codebuild/demo-pipeline/Gates/Gate-unit",
        "/aws/codebuild/demo-pipeline/Deploy/Deploy-main",
        "/aws/codebuild/demo-pr-unit/builds",
        "/aws/codebuild/demo-drift-main/builds",
        "/aws/codebuild/demo-history-backup/builds",
    }


def test_no_group_takes_a_name_codebuild_creates_itself(everything):
    """CodeBuild made /aws/codebuild/<project> for every project that has run. A project name has
    no slash, so a name with one more slash is never taken."""
    for name in _groups(everything).values():
        assert re.fullmatch(r"/aws/codebuild/[^/]+/[^/]+(/[^/]+)?", name), name


def test_asset_publishing_is_covered():
    app = cdk.App()
    stack = cdk.Stack(app, "PipelineStack", env=ENV)
    StandardPipeline(
        stack, "P", repo=REPO, connection_arn=CONN, gates=GATES, synth_commands=["cdk synth"],
        application_stage=AssetStage(app, "Prod", env=ENV),
    )
    assert any("/Assets/" in n for n in _groups(Template.from_stack(stack)).values())


def test_each_project_may_write_to_its_own_group_and_no_other(everything):
    ids = {k for k in everything.find_resources("AWS::Logs::LogGroup") if "BuildLogs" in k}
    writable: dict[str, set[str]] = {}
    for policy in everything.find_resources("AWS::IAM::Policy").values():
        for st in policy["Properties"]["PolicyDocument"]["Statement"]:
            resources = st["Resource"] if isinstance(st["Resource"], list) else [st["Resource"]]
            hit = {r["Fn::GetAtt"][0] for r in resources if "Fn::GetAtt" in r} & ids
            for role in policy["Properties"]["Roles"] if hit else ():
                writable.setdefault(role["Ref"], set()).update(hit)
    for project in everything.find_resources("AWS::CodeBuild::Project").values():
        role = project["Properties"]["ServiceRole"]["Fn::GetAtt"][0]
        own = project["Properties"]["LogsConfig"]["CloudWatchLogs"]["GroupName"]["Ref"]
        assert writable[role] == {own}


def test_two_pipelines_in_one_stack_do_not_share_a_name():
    app = cdk.App()
    stack = cdk.Stack(app, "PipelineStack", env=ENV)
    for name in ("one", "two"):
        StandardPipeline(
            stack, name, repo=f"Specter099/{name}", connection_arn=CONN, gates=GATES,
            application_stage=AppStage(app, f"Prod-{name}", env=ENV), synth_commands=["cdk synth"],
        )
    names = list(_groups(Template.from_stack(stack)).values())
    assert len(names) == len(set(names))


def test_a_dotted_repo_name_is_a_valid_group_name():
    for name in _groups(build(repo="Specter099/my.site")).values():
        assert re.fullmatch(r"[A-Za-z0-9._/#-]{1,512}", name), name


def test_this_repos_own_checks_and_history_backup_expire_too():
    stack = LibraryCiStack(cdk.App(), "S", connection_arn=CONN, env=ENV)
    names = set(_groups(Template.from_stack(stack)).values())
    assert len(names) == 5  # four checks and the backup
    assert "/aws/codebuild/cdk-pipeline-construct-history-backup/builds" in names


def test_a_project_with_its_own_log_settings_is_left_alone():
    stack = cdk.Stack(cdk.App(), "S", env=ENV)
    mine = logs.LogGroup(stack, "Mine", log_group_name="/mine")
    codebuild.Project(
        stack, "P", build_spec=codebuild.BuildSpec.from_object({"version": "0.2"}),
        logging=codebuild.LoggingOptions(cloud_watch=codebuild.CloudWatchLoggingOptions(log_group=mine)),
    )
    expire_build_logs(stack)
    Template.from_stack(stack).resource_count_is("AWS::Logs::LogGroup", 1)


def test_the_contract_accepts_the_log_settings(everything):
    assert_standard_contract(
        everything, repo=REPO, gates=GATES, terraform=ROOT, drift=True, post_deploy=[POST],
        source_backup=BACKUP,
    )
