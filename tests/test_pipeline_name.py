"""``name=``: a short pipeline name for repos whose name is too long for the AWS resource names.

Everything the pipeline names (pipeline, buckets, CodeBuild projects, cost tag, budget) starts with
``name``; everything that points at GitHub (source, commit statuses, backups' S3 keys) keeps the
real repo."""

import pytest
from test_pipeline import GATES, POST, build

from specter_pipeline import SourceBackup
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


def test_without_name_nothing_changes():
    assert build().to_json() == build(name="demo").to_json()
