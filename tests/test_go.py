"""go=True: the pinned Go on any runtime, so that Go steps run on Lambda compute."""

import json
import re

import pytest
from test_assembly import asm_build
from test_pipeline import POST, build

from specter_pipeline import Arch, Assembly, Ec2, Gate, PostDeployStep, Runtime
from specter_pipeline import testing as c
from specter_pipeline.runtimes import (
    DEFAULT_GO_VERSION,
    GO_LINUX_SHA256,
    go_prelude,
    prelude,
)

REPO = "Specter099/demo"
GO_GATE = Gate("go-tests", ["go test ./..."], go=True)


def _cmds(t, step: str) -> list[str]:
    if "-pr-" not in step:
        return c.step_commands(t, step)
    (project,) = [
        r["Properties"] for r in c.pr_projects(t, "demo").values() if r["Properties"]["Name"] == step
    ]
    return json.loads(project["Source"]["BuildSpec"])["phases"]["build"]["commands"]


def _has(cmds: list[str], arch: Arch) -> bool:
    want = go_prelude(arch)
    return any(cmds[i : i + len(want)] == want for i in range(len(cmds)))


def test_every_go_version_has_a_real_hash_per_architecture():
    assert DEFAULT_GO_VERSION in GO_LINUX_SHA256
    for version, hashes in GO_LINUX_SHA256.items():
        assert set(hashes) == {"amd64", "arm64"}, version
        assert all(re.fullmatch(r"[0-9a-f]{64}", h) for h in hashes.values()), version
        assert len(set(hashes.values())) == 2, version


def test_go_is_checked_before_it_is_unpacked():
    cmds = go_prelude(Arch.ARM64)
    check = cmds.index(f'echo "{GO_LINUX_SHA256[DEFAULT_GO_VERSION]["arm64"]}  /tmp/go.tgz" | sha256sum -c -')
    assert check < next(i for i, x in enumerate(cmds) if "tar -xzf" in x)
    with pytest.raises(ValueError, match="no committed SHA-256 for Go"):
        go_prelude(version="1.0.0")


@pytest.mark.parametrize("runtime", list(Runtime))
def test_go_adds_to_a_runtime_and_changes_nothing_else(runtime):
    plain = prelude(runtime, arch=Arch.ARM64)
    assert prelude(runtime, arch=Arch.ARM64, go=True) == [*plain, *go_prelude(Arch.ARM64)]


def test_a_go_gate_runs_on_arm_lambda_in_the_pipeline_and_on_pull_requests():
    gates = [GO_GATE, Gate("unit", ["pytest"])]
    t = build(gates=gates)
    for step in ("Gate-go-tests", "demo-pr-go-tests"):
        assert _has(_cmds(t, step), Arch.ARM64), step
    for step in ("Gate-unit", "demo-pr-unit"):
        assert not _has(_cmds(t, step), Arch.ARM64), step
    c.assert_standard_contract(t, post_deploy=[POST], repo=REPO, gates=gates, deploy_stage="Prod")


def test_the_contract_fails_when_a_declared_go_is_missing():
    t = build(gates=[Gate("go-tests", ["go test ./..."])])
    with pytest.raises(AssertionError):
        c.assert_standard_contract(t, post_deploy=[POST], repo=REPO, gates=[GO_GATE], deploy_stage="Prod")


def test_an_ec2_step_gets_the_go_of_its_own_architecture():
    gates = [Gate("go-tests", ["go test ./..."], go=True, ec2=Ec2("small", 30))]
    t = build(gates=gates)
    assert _has(_cmds(t, "Gate-go-tests"), Arch.X86_64)
    c.assert_standard_contract(t, post_deploy=[POST], repo=REPO, gates=gates, deploy_stage="Prod")


def test_a_go_assembly_gives_go_to_the_pr_checks_that_build_it():
    assembly = Assembly(install=["pip install -r requirements.txt"], go=True)
    gates = [Gate("scan", ["./scan.sh cdk.out"], uses_assembly=True), Gate("unit", ["pytest"])]
    post = PostDeployStep("smoke", ["go run ./smoke"], go=True)
    t = asm_build(assembly=assembly, gates=gates, post_deploy=[post])
    for step, go in ((assembly.name, True), ("demo-pr-scan", True), ("Post-smoke", True),
                     ("Gate-scan", False), ("demo-pr-unit", False)):
        assert _has(_cmds(t, step), Arch.ARM64) is go, step


def test_go_must_be_a_flag():
    with pytest.raises(TypeError, match="go must be True or False"):
        Gate("a", ["x"], go="1.27.5")
