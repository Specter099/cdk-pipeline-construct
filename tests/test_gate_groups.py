"""Gate(group=...): small gates share one pipeline action, and none of them is lost in it."""

import shutil
import subprocess

import pytest
from aws_cdk import aws_iam as iam
from test_assembly import asm_build
from test_pipeline import POST, _step_build, build

from specter_pipeline import Ec2, Gate, Runtime
from specter_pipeline import testing as c
from specter_pipeline.commit_status import handler
from specter_pipeline.gate import pipeline_gates
from specter_pipeline.pipeline_email import notify
from specter_pipeline.presets import python_cdk_gates, terraform_gates
from specter_pipeline.runtimes import UV, pip_install

REPO = "Specter099/demo"


def _run(gates, cwd):
    (merged,) = pipeline_gates(gates)
    script = "\n".join([*merged.install, *merged.commands])
    return subprocess.run(["sh", "-c", script], check=False, cwd=cwd, capture_output=True, text=True, timeout=30)


def test_a_group_is_one_action_and_pull_requests_keep_a_check_per_gate():
    gates = python_cdk_gates(assembly=True)
    t = asm_build(gates=gates)
    c.assert_gates_present(t, gates)
    names = {r["Properties"]["Name"] for r in c.pr_projects(t, "demo").values()}
    assert names == {f"demo-pr-{g.name}" for g in gates if g.name != "access-analyzer"}
    assert [g.name for g in pipeline_gates(gates)] == ["quick-checks", "tests", "access-analyzer"]


def test_a_grouped_pipeline_passes_the_standard_contract():
    gates = python_cdk_gates()
    t = _step_build(gates=gates)
    c.assert_standard_contract(t, post_deploy=[POST], repo=REPO, gates=gates, node_gates=["tests", "cdk-synth"])


def test_the_contract_fails_when_a_gate_of_the_group_is_missing():
    gates = [Gate("a", ["true"], group="g"), Gate("b", ["true"], group="g")]
    t = build(gates=gates)
    c.assert_gates_present(t, gates)
    with pytest.raises(AssertionError, match="group"):
        c.assert_gates_present(t, [*gates, Gate("extra", ["true"], group="g")])


def test_group_none_keeps_the_preset_gates_apart():
    gates = python_cdk_gates(group=None)
    assert pipeline_gates(gates) == gates


@pytest.mark.skipif(shutil.which("sh") is None, reason="needs sh")
@pytest.mark.parametrize("bad", ["install", "first", "last", "chain", "exit", None])
def test_every_gate_runs_and_any_failure_fails_the_action(tmp_path, bad):
    failing = {
        "install": Gate("two", ["true"], install=["false"], group="g"),
        "first": Gate("two", ["false", "true"], group="g"),
        "last": Gate("two", ["true", "false"], group="g"),
        "chain": Gate("two", ["false && true", "true"], group="g"),
        "exit": Gate("two", ["exit 3", "true"], group="g"),
        None: Gate("two", ["true"], group="g"),
    }[bad]
    gates = [
        Gate("one", ["touch one"], group="g"),
        failing,
        Gate("three", ["touch three"], group="g"),
    ]
    r = _run(gates, tmp_path)
    assert (tmp_path / "one").exists() and (tmp_path / "three").exists(), r.stderr
    assert (r.returncode == 0) is (bad is None)
    assert ("failed: two" in r.stdout) is (bad is not None)


@pytest.mark.skipif(shutil.which("sh") is None, reason="needs sh")
def test_the_command_that_stops_the_action_names_the_failed_gate(tmp_path):
    """CodeBuild reports the command it stopped at; the email and the status read the gate from it."""
    (merged,) = pipeline_gates(
        [Gate("unit", ["true"], group="g"), Gate("unit-slow", ["false"], group="g"), Gate("z", ["true"], group="g")]
    )
    state, stopped = "", None
    for command in merged.commands:
        r = subprocess.run(["sh", "-c", f'{state}\n{command}\necho "STATE=$SPECTER_FAILED_GATES"'],
                           check=False, cwd=tmp_path, capture_output=True, text=True, timeout=30)
        if r.returncode:
            stopped = command
            break
        state = f'SPECTER_FAILED_GATES="{r.stdout.split("STATE=")[-1].rstrip(chr(10))}"'
    assert stopped is not None and "FAILED_GATE=unit-slow;" in stopped
    message = f"Build terminated with state: FAILED. Phase: BUILD, Code: INFO, Message: Error while executing command: {stopped}. Reason: exit status 1"
    failed = [{"status": "Failed", "stageName": "Gates", "actionName": "Gate-g",
               "output": {"executionResult": {"externalExecutionSummary": message}}}]
    assert notify.failure(failed) == ("Gates", "Gate-g failed: unit-slow failed")
    assert handler.failure_summary(failed) == "Gate-g failed: unit-slow failed"


@pytest.mark.skipif(shutil.which("sh") is None, reason="needs sh")
def test_a_gate_cannot_change_the_directory_or_environment_of_the_next(tmp_path):
    (tmp_path / "sub").mkdir()
    gates = [
        Gate("one", ["cd sub", 'test "$X" = "it\'s \\$1"', "export Y=1"], env={"X": "it's $1"}, group="g"),
        Gate("two", ["test -d sub", 'test -z "$X$Y"'], group="g"),
    ]
    r = _run(gates, tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr


def test_the_group_gets_what_its_hungriest_gate_needs():
    (merged,) = pipeline_gates(
        [Gate("a", ["true"], memory_gb=1, group="g"), Gate("b", ["true"], memory_gb=4, go=True, group="g")]
    )
    assert merged.memory_gb == 4 and merged.go and not merged.uses_assembly


@pytest.mark.parametrize(
    "kwargs",
    [
        {"ec2": Ec2("small", 30)},
        {"approval_summary_file": "plan.txt"},
        {"policy_statements": [iam.PolicyStatement(actions=["s3:ListBucket"], resources=["*"])]},
    ],
)
def test_a_gate_with_its_own_compute_or_permissions_cannot_join(kwargs):
    with pytest.raises(ValueError, match="cannot join a group"):
        Gate("a", ["true"], group="g", **kwargs)


def test_groups_that_make_no_sense_are_refused():
    with pytest.raises(ValueError, match="no runtime has the tools"):
        pipeline_gates([Gate("a", ["x"], Runtime.TERRAFORM, group="g"), Gate("b", ["x"], Runtime.NODE, group="g")])
    with pytest.raises(ValueError, match="name of a gate outside it"):
        pipeline_gates([Gate("a", ["x"], group="g"), Gate("g", ["x"])])
    with pytest.raises(ValueError):
        Gate("a", ["x"], group="Not Valid!")
    with pytest.raises(ValueError, match="environment variable name"):
        Gate("a", ["x"], env={"A-B": "1"}, group="g")


@pytest.mark.parametrize(
    ("runtimes", "expected"),
    [
        ([Runtime.PYTHON, Runtime.PYTHON], Runtime.PYTHON),
        ([Runtime.NODE, Runtime.NODE], Runtime.NODE),
        ([Runtime.PYTHON, Runtime.NODE], Runtime.PYTHON_NODE),
        ([Runtime.PYTHON, Runtime.PYTHON_NODE], Runtime.PYTHON_NODE),
        ([Runtime.TERRAFORM, Runtime.PYTHON], Runtime.TERRAFORM),
    ],
)
def test_a_group_runs_on_a_runtime_with_every_members_tools(runtimes, expected):
    gates = [Gate(f"g{i}", ["true"], runtime, group="g") for i, runtime in enumerate(runtimes)]
    (merged,) = pipeline_gates(gates)
    assert merged.runtime is expected


def test_the_preset_can_put_the_tests_first_in_the_group():
    gates = python_cdk_gates(assembly=True, group_tests=True)
    assert [g.name for g in pipeline_gates(gates)] == ["quick-checks", "access-analyzer"]
    assert gates[0].name == "tests"
    t = asm_build(gates=gates)
    c.assert_gates_present(t, gates)
    names = {r["Properties"]["Name"] for r in c.pr_projects(t, "demo").values()}
    assert names == {f"demo-pr-{g.name}" for g in gates if g.name != "access-analyzer"}


def test_the_terraform_preset_runs_format_and_validate_in_one_action():
    assert [g.name for g in pipeline_gates(terraform_gates())] == ["tf-static", "tf-checkov"]
    assert pipeline_gates(terraform_gates(group=None)) == terraform_gates(group=None)


@pytest.mark.skipif(shutil.which("sh") is None, reason="needs sh")
@pytest.mark.parametrize(("uv", "pip_runs"), [("exit 0", False), ("exit 2", True)])
def test_pip_installs_when_uv_cannot(tmp_path, uv, pip_runs):
    for name, body in (("uv", uv), ("pip", 'echo "$@" >> pip.log')):
        tool = tmp_path / name
        tool.write_text(f"#!/bin/sh\n{body}\n")
        tool.chmod(0o755)
    script = "\n".join(["set -e", *pip_install("-r a.txt", "-r b.txt")])
    r = subprocess.run(["sh", "-c", script], check=False, cwd=tmp_path, capture_output=True, text=True,
                       env={"PATH": f"{tmp_path}:/usr/bin:/bin"}, timeout=30)
    assert r.returncode == 0, r.stderr
    calls = (tmp_path / "pip.log").read_text().splitlines()
    assert calls == [f"install {UV}", *(["install -r a.txt", "install -r b.txt"] if pip_runs else [])]
