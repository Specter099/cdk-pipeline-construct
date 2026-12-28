"""Gate(approval_summary_file=...): the approver sees what a non-Terraform deploy will change."""

import json
import subprocess

import pytest
from test_pipeline import build

from specter_pipeline import DeployStep, Gate
from specter_pipeline import testing as contract
from specter_pipeline.gate import summary_commands

PLAN = Gate("plan", ["./plan.sh"], approval_summary_file="out/plan-summary.txt")
GATES = [Gate("unit", ["pytest -q"]), PLAN]
DEPLOY = DeployStep("app", ["./deploy.sh"])


def _build(**overrides):
    return build(
        gates=GATES, application_stage=None, deploy_step=DEPLOY, post_deploy=[], **overrides
    )


def _actions(tpl):
    return {a["Name"]: a for s in contract.pipeline(tpl)["Stages"] for a in s["Actions"]}


def test_the_approval_shows_the_summary_of_that_gate():
    tpl = _build()
    actions = _actions(tpl)
    namespace = actions["Gate-plan"]["Namespace"]
    text = json.dumps(actions["Approve-Deploy"]["Configuration"]["CustomData"])
    assert f"#{{{namespace}.TF_PLAN_SUMMARY}}" in text
    contract.assert_standard_contract(tpl, repo="Specter099/demo", gates=GATES, deploy_step=DEPLOY)


def test_only_the_gate_that_asks_exports_and_its_pull_request_check_does_not():
    tpl = _build()
    exports = {
        res["Properties"]["Description"].rpartition("/")[2]
        for res in contract.projects(tpl).values()
        if "TF_PLAN_SUMMARY" in json.dumps(res["Properties"]["Source"])
    }
    # Compare-pipeline exports its own, for the approval of a pipeline update
    assert exports == {"Gate-plan", "Compare-pipeline"}


def test_the_summary_is_read_after_the_gates_own_commands():
    commands = contract.step_commands(_build(), "Gate-plan")
    after = summary_commands("out/plan-summary.txt", "TF_PLAN_SUMMARY")
    assert commands[-len(after) - 1:] == ["./plan.sh", *after]


def test_a_summary_with_nobody_to_read_it_is_refused():
    with pytest.raises(ValueError, match="no approval"):
        _build(require_approval=False)


@pytest.mark.parametrize("path", ["", "/etc/x", "../x", "a/../../x", "a b", "$(id)", "-n", "a/"])
def test_paths_outside_the_source_are_refused(path):
    with pytest.raises(ValueError, match="approval_summary_file"):
        Gate("plan", ["true"], approval_summary_file=path)


def _run(tmp_path, text):
    if text is not None:
        (tmp_path / "s.txt").write_text(text)
    script = "\n".join(["set -e", *summary_commands("s.txt", "V"), "printenv V > exported"])
    result = subprocess.run(["bash", "-c", script], check=False, cwd=tmp_path, capture_output=True, text=True)
    exported = tmp_path / "exported"
    return result.returncode, exported.read_text() if exported.exists() else None


def test_the_first_line_is_exported_literally_and_cut(tmp_path):
    assert _run(tmp_path, "Org: Modify $(id) `x`\nsecond\n") == (0, "Org: Modify $(id) `x`\n")
    assert _run(tmp_path, "x" * 400) == (0, "x" * 300 + "\n")


@pytest.mark.parametrize("text", [None, "", "\nsecond line\n"])
def test_no_summary_fails_the_gate(tmp_path, text):
    code, exported = _run(tmp_path, text)
    assert code != 0 and exported is None
