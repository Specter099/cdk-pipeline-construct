"""The MicroVM override (experimental): what it synthesizes, and that the contract still refuses it."""

import pytest
from aws_cdk import App, Stack
from aws_cdk import aws_codebuild as codebuild
from aws_cdk.assertions import Template
from test_pipeline import build

from specter_pipeline import testing as c
from specter_pipeline.microvm import use_microvm

IMAGE = "aws/codebuild/amazonlinux-aarch64-lambda-microvm-standard:python3.12"


def _project(stack: Stack, **env) -> codebuild.Project:
    return codebuild.Project(
        stack, "P",
        build_spec=codebuild.BuildSpec.from_object(
            {"version": "0.2", "phases": {"build": {"commands": ["uname -m"]}}}
        ),
        environment=codebuild.BuildEnvironment(**env),
    )


@pytest.mark.parametrize("env", [
    {},
    {"build_image": codebuild.LinuxLambdaBuildImage.AMAZON_LINUX_2023_PYTHON_3_12,
     "compute_type": codebuild.ComputeType.LAMBDA_2GB},
])
def test_the_override_replaces_the_whole_environment(env):
    stack = Stack(App(), "S")
    use_microvm(_project(stack, **env), "python3.12", "4GB", 90)
    (res,) = Template.from_stack(stack).find_resources("AWS::CodeBuild::Project").values()
    assert res["Properties"]["Environment"] == {
        "Type": "ARM_LAMBDA_MICROVM",
        "ComputeType": "BUILD_MICROVM_BASE_4GB",
        "Image": IMAGE,
        "ImagePullCredentialsType": "CODEBUILD",
        "PrivilegedMode": False,
    }
    assert res["Properties"]["TimeoutInMinutes"] == 90


@pytest.mark.parametrize("kw", [{"base_memory": "16GB"}, {"timeout_minutes": 4},
                                {"timeout_minutes": 481}, {"timeout_minutes": True}])
def test_bad_settings_are_refused(kw):
    with pytest.raises(ValueError):
        use_microvm(_project(Stack(App(), "S")), "python3.12", **kw)


def test_an_imported_project_is_refused():
    imported = codebuild.Project.from_project_name(Stack(App(), "S"), "I", "other")
    with pytest.raises(TypeError, match="imported"):
        use_microvm(imported, "python3.12")


def test_the_pipeline_contract_still_refuses_a_microvm_step():
    template = build().to_json()
    env = next(
        r["Properties"]["Environment"] for r in template["Resources"].values()
        if r["Type"] == "AWS::CodeBuild::Project"
    )
    env["Type"] = "ARM_LAMBDA_MICROVM"
    with pytest.raises(AssertionError, match="not on Lambda compute"):
        c.assert_lambda_compute(Template.from_json(template))
