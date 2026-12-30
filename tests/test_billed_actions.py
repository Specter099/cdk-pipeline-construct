"""What a run pays for: CodePipeline bills each action by the started minute."""

import pytest
from test_contract import NODE_GATES, REPO
from test_pipeline import GATES, POST, build

from specter_pipeline import testing as c
from specter_pipeline.presets import python_cdk_gates


def _cloudformation(template) -> list[dict]:
    return [
        a
        for stage in c.pipeline(template)["Stages"]
        for a in stage["Actions"]
        if a["ActionTypeId"]["Provider"] == "CloudFormation"
    ]


def test_a_stack_is_prepared_and_deployed_in_two_actions_by_default():
    assert [a["Name"] for a in _cloudformation(build())] == ["AppStack.Prepare", "AppStack.Deploy"]


def test_without_change_sets_a_stack_deploys_in_one_action_after_the_approval():
    template = build(use_change_sets=False)
    (deploy,) = _cloudformation(template)
    assert deploy["Name"] == "AppStack.Deploy"
    assert deploy["Configuration"]["ActionMode"] == "CREATE_UPDATE"
    (prod,) = [s for s in c.pipeline(template)["Stages"] if s["Name"] == "Prod"]
    (approval,) = [a for a in prod["Actions"] if a["ActionTypeId"]["Category"] == "Approval"]
    assert approval["RunOrder"] < deploy["RunOrder"]
    # the whole contract still holds: approval first, one assembly, post-deploy after the deploy
    c.assert_standard_contract(
        template, repo=REPO, gates=GATES, node_gates=NODE_GATES, deploy_stage="Prod", post_deploy=[POST]
    )


def test_without_change_sets_a_run_pays_for_one_action_fewer():
    assert len(c.billed_actions(build())) - len(c.billed_actions(build(use_change_sets=False))) == 1


def test_use_change_sets_must_be_a_bool():
    with pytest.raises(TypeError, match="use_change_sets"):
        build(use_change_sets="no")


def test_billed_actions_leave_out_approvals_and_the_skipped_update_stage():
    template = build()
    billed = c.billed_actions(template)
    assert "Prod/Approve-Prod" not in billed
    assert "UpdatePipeline/Update-pipeline" not in billed
    assert billed[:3] == ["Source/Specter099_demo", "Build/Synth", "Build/Compare-pipeline"]
    with_update = c.billed_actions(template, pipeline_update=True)
    assert set(with_update) - set(billed) == {"UpdatePipeline/Update-pipeline"}


def test_the_preset_pipeline_pays_for_six_actions_at_its_leanest():
    # Source, Synth, Compare-pipeline, quick-checks with the tests, access-analyzer, one deploy
    template = build(
        gates=python_cdk_gates(assembly=True, group_tests=True), post_deploy=[], use_change_sets=False
    )
    assert len(c.billed_actions(template)) == 6


def test_the_allowance_passes_at_the_number_and_fails_one_below_naming_the_actions():
    template = build()
    count = len(c.billed_actions(template))
    c.assert_billed_actions(template, count)
    with pytest.raises(AssertionError, match=r"pays for \d+ actions.*Gates/Gate-lint"):
        c.assert_billed_actions(template, count - 1)


def test_the_contract_checks_the_allowance_only_when_given():
    template = build()
    kw = {"repo": REPO, "gates": GATES, "node_gates": NODE_GATES, "deploy_stage": "Prod", "post_deploy": [POST]}
    c.assert_standard_contract(template, **kw)
    c.assert_standard_contract(template, max_billed_actions=10, **kw)
    with pytest.raises(AssertionError, match="more than the 3 allowed"):
        c.assert_standard_contract(template, max_billed_actions=3, **kw)
