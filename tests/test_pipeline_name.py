"""``name=``: a short pipeline name for repos whose name is too long for the AWS resource names.

Everything the pipeline names (pipeline, buckets, CodeBuild projects, cost tag, budget) starts with
``name``; everything that points at GitHub (source, commit statuses, backups' S3 keys) keeps the
real repo."""

import re

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template
from test_pipeline import CONN, ENV, GATES, POST, build
from test_terraform_apply import ROOT, tf_build

from specter_pipeline import PullRequestChecks, SourceBackup
from specter_pipeline.costs import COST_TAG_KEY
from specter_pipeline.testing import (
    assert_source,
    assert_standard_contract,
    pr_projects,
)

LONG = "Specter099/claude-code-remote-environment"  # 30 chars: "...-pipeline" exceeds the bucket limit
BACKUP = SourceBackup(bucket="backup-bucket-test", history_schedule="cron(0 3 * * ? *)")


def test_a_long_repo_name_is_refused_without_name():
    with pytest.raises(ValueError, match="too long for the artifact bucket"):
        build(repo=LONG)


def test_name_shortens_every_aws_name_and_keeps_the_real_repo():
    t = build(repo=LONG, name="claude-remote-env", monthly_budget_usd=5, source_backup=BACKUP)
    assert_standard_contract(
        t, repo=LONG, name="claude-remote-env", gates=GATES, deploy_stage="Prod", post_deploy=[POST],
        source_backup=BACKUP,
    )
    (pipeline,) = t.find_resources("AWS::CodePipeline::Pipeline").values()
    assert pipeline["Properties"]["Name"] == "claude-remote-env-pipeline"
    assert set(pr_projects(t, "claude-remote-env")) and not pr_projects(t, "claude-code-remote-environment")
    (budget,) = t.find_resources("AWS::Budgets::Budget").values()
    assert budget["Properties"]["Budget"]["BudgetName"] == "claude-remote-env-pipeline-monthly"
    assert {"Key": COST_TAG_KEY, "Value": "claude-remote-env"} in pipeline["Properties"]["Tags"]
    assert_source(t, LONG, "main")
    # commit statuses go to the real repo
    fns = t.find_resources("AWS::Lambda::Function")
    repos = {f["Properties"].get("Environment", {}).get("Variables", {}).get("REPO") for f in fns.values()} - {None}
    assert repos == {LONG}


def test_the_contract_notices_a_name_mismatch():
    t = build(name="demo-short")
    with pytest.raises(AssertionError):
        assert_standard_contract(t, repo="Specter099/demo", gates=GATES, deploy_stage="Prod", post_deploy=[POST])


@pytest.mark.parametrize("bad", ["Claude", "has_underscore", "-leading", "dots.no", ""])
def test_name_must_be_usable_in_aws_names(bad):
    with pytest.raises(ValueError, match="name must be lowercase"):
        build(name=bad)


#: What CodeBuild accepts as a project name (AWS::CodeBuild::Project, Name).
PROJECT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9\-_]{1,254}")


def _project_names(t) -> set[str]:
    found = t.find_resources("AWS::CodeBuild::Project").values()
    return {r["Properties"]["Name"] for r in found if "Name" in r["Properties"]}


def test_a_dotted_repo_gets_project_names_codebuild_accepts():
    """GitHub allows my.site; CodeBuild refuses my.site-pr-lint, so the deploy failed."""
    repo = "Specter099/my.site"
    t = tf_build(repo=repo, gates=GATES, drift_schedule="rate(1 day)", source_backup=BACKUP)
    names = _project_names(t)
    assert names == {
        *(f"my-site-pr-{g.name}" for g in GATES), f"my-site-drift-{ROOT.name}", "my-site-history-backup"
    }
    assert all(PROJECT_NAME.fullmatch(n) for n in names)
    assert_standard_contract(
        t, repo=repo, gates=GATES, terraform=ROOT, drift=True, post_deploy=[POST], source_backup=BACKUP,
    )


def test_a_dotted_repo_keeps_its_pipeline_name_and_github_values():
    """CodePipeline allows dots, and a new name would replace a pipeline that already exists."""
    t = build(repo="Specter099/my.site")
    (pipeline,) = t.find_resources("AWS::CodePipeline::Pipeline").values()
    assert pipeline["Properties"]["Name"] == "my.site-pipeline"
    assert_source(t, "Specter099/my.site", "main")


def test_checks_used_on_their_own_accept_a_dotted_prefix_too():
    stack = cdk.Stack(cdk.App(), "S", env=ENV)
    checks = PullRequestChecks(
        stack, "C", repo="Specter099/my.site", base_branch="main", connection_arn=CONN, gates=GATES,
        name_prefix="my.site",
    )
    assert _project_names(Template.from_stack(stack)) == set(checks.gate_by_project)
    assert all(PROJECT_NAME.fullmatch(n) for n in checks.gate_by_project)


def test_without_name_nothing_changes():
    assert build().to_json() == build(name="demo").to_json()
