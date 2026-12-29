"""StandardPipeline(arch=Arch.ARM64): every Lambda step on ARM (half the price, the default), EC2 steps on x86."""

import pytest
from test_assembly import ASM_GATES, asm_build
from test_pipeline import GATES, POST, build

from specter_pipeline import Arch, DeployStep, Ec2, Gate, Runtime
from specter_pipeline import testing as c
from specter_pipeline.compute import EC2_IMAGE
from specter_pipeline.runtimes import (
    DEFAULT_NODE_VERSION,
    NODE_LINUX_ARM64_SHA256,
    NODE_LINUX_X64_SHA256,
    node_tarball_prelude,
    prelude,
)

REPO = "Specter099/demo"
ARM_IMAGES = {
    "aws/codebuild/amazonlinux-aarch64-lambda-standard:python3.12",
    "aws/codebuild/amazonlinux-aarch64-lambda-standard:nodejs22",
}


def _envs(t):
    return {c._project_step_name(r["Properties"]): r["Properties"]["Environment"] for r in c.projects(t).values()}


def test_the_default_is_arm():
    for step, env in _envs(build()).items():
        assert env["Type"] == "ARM_LAMBDA_CONTAINER", step
        assert env["Image"] in ARM_IMAGES, step


def test_a_pipeline_can_stay_on_x86():
    t = build(arch=Arch.X86_64)
    for step, env in _envs(t).items():
        assert env["Type"] == "LINUX_LAMBDA_CONTAINER", step
        assert "x86_64" in env["Image"], step
    c.assert_standard_contract(t, post_deploy=[POST], repo=REPO, gates=GATES, deploy_stage="Prod",
                               node_gates=["synth-check", "lint"])


def test_arm_puts_every_lambda_project_on_arm_including_cdk_pipelines_own():
    envs = _envs(build(arch=Arch.ARM64))
    # synth, compare, update, gates, post-deploy and PR checks
    assert len(envs) == 10
    for step, env in envs.items():
        assert env["Type"] == "ARM_LAMBDA_CONTAINER", step
        assert env["Image"] in ARM_IMAGES, (step, env["Image"])
        assert env["ComputeType"].startswith("BUILD_LAMBDA_"), step


def test_arm_pipeline_passes_the_standard_contract():
    t = build(arch=Arch.ARM64)
    c.assert_standard_contract(t, post_deploy=[POST], repo=REPO, gates=GATES, deploy_stage="Prod",
                               node_gates=["synth-check", "lint"])


def test_arm_assembly_pipeline_passes_the_standard_contract_and_deploys_on_arm_node():
    t = asm_build(arch=Arch.ARM64, deploy_step=DeployStep("app", ["./pre.sh"], stacks=["AppStack"]))
    c.assert_standard_contract(t, post_deploy=[POST], repo=REPO, gates=ASM_GATES, node_gates=["synth-check", "lint"])
    assert _envs(t)["Deploy-app"]["Image"] == "aws/codebuild/amazonlinux-aarch64-lambda-standard:nodejs22"


def test_arm_steps_fetch_the_arm64_node_checked_against_its_own_committed_hash():
    t = build(arch=Arch.ARM64)
    cmds = "\n".join(c.step_commands(t, "Gate-synth-check"))
    assert f"node-{DEFAULT_NODE_VERSION}-linux-arm64.tar.gz" in cmds
    assert NODE_LINUX_ARM64_SHA256[DEFAULT_NODE_VERSION] in cmds
    assert NODE_LINUX_X64_SHA256[DEFAULT_NODE_VERSION] not in cmds
    (pr,) = [r["Properties"] for r in c.pr_projects(t, "demo").values()
             if r["Properties"]["Name"] == "demo-pr-synth-check"]
    assert "linux-arm64" in "\n".join(c._buildspec_commands(pr))


def test_ec2_steps_stay_x86_on_an_arm_pipeline():
    t = build(arch=Arch.ARM64, gates=[*GATES, Gate("tf-plan", ["terraform plan"], ec2=Ec2("medium", 90))])
    for step in ("Gate-tf-plan", "demo-pr-tf-plan"):
        env = _envs(t)[step]
        assert env["Type"] == "LINUX_CONTAINER" and env["Image"] == EC2_IMAGE.image_id
    assert prelude(Runtime.PYTHON_NODE, ec2=True, arch=Arch.ARM64) == prelude(Runtime.PYTHON_NODE, ec2=True)


def test_arm_terraform_runtime_uses_the_arm64_terraform_hash():
    cmds = "\n".join(prelude(Runtime.TERRAFORM, arch=Arch.ARM64))
    assert "terraform_1.17.2_linux_arm64.zip" in cmds


def test_unknown_arm_node_version_is_refused():
    with pytest.raises(ValueError, match="linux-arm64"):
        node_tarball_prelude("v99.0.0", Arch.ARM64)


def test_arch_must_be_an_arch():
    with pytest.raises(TypeError, match="arch must be an Arch"):
        build(arch="arm64")
