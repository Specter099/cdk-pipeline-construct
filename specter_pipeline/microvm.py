"""EXPERIMENTAL: put a CodeBuild project on Lambda MicroVM compute before the CDK supports it.

aws-cdk-lib (2.279.0) has no MicroVM environment or compute type, so ``use_microvm`` overrides them
on the generated ``AWS::CodeBuild::Project``. Nothing in ``StandardPipeline`` uses this yet, and
``testing.assert_lambda_compute`` rejects a project on it. Not yet proven by a real deploy.

MicroVM compute is ARM only, takes only CodeBuild's own images, builds run as root, and it has no
VPC, local cache or batch builds:
https://docs.aws.amazon.com/codebuild/latest/userguide/lambda-microvm.html
"""

from __future__ import annotations

from aws_cdk import aws_codebuild as codebuild

ENVIRONMENT_TYPE = "ARM_LAMBDA_MICROVM"
IMAGE_REPOSITORY = "aws/codebuild/amazonlinux-aarch64-lambda-microvm-standard"

#: By base memory; a build can use up to 4 times its base while it needs it.
COMPUTE_TYPES = {
    "512MB": "BUILD_MICROVM_BASE_512MB",
    "1GB": "BUILD_MICROVM_BASE_1GB",
    "2GB": "BUILD_MICROVM_BASE_2GB",
    "4GB": "BUILD_MICROVM_BASE_4GB",
    "8GB": "BUILD_MICROVM_BASE_8GB",
}


def use_microvm(
    project: codebuild.IProject, runtime: str, base_memory: str = "2GB", timeout_minutes: int = 60
) -> None:
    """Run ``project`` on MicroVM compute. ``runtime`` is an image tag such as ``python3.12``."""
    if base_memory not in COMPUTE_TYPES:
        raise ValueError(f"base_memory must be one of {list(COMPUTE_TYPES)}, got {base_memory!r}")
    if (
        not isinstance(timeout_minutes, int)
        or isinstance(timeout_minutes, bool)
        or not 5 <= timeout_minutes <= 480
    ):
        raise ValueError(f"timeout_minutes must be an integer from 5 to 480, got {timeout_minutes!r}")
    cfn = project.node.default_child
    if not isinstance(cfn, codebuild.CfnProject):
        raise TypeError("use_microvm needs a project this app creates, not an imported one")
    cfn.add_property_override("Environment.Type", ENVIRONMENT_TYPE)
    cfn.add_property_override("Environment.ComputeType", COMPUTE_TYPES[base_memory])
    cfn.add_property_override("Environment.Image", f"{IMAGE_REPOSITORY}:{runtime}")
    cfn.add_property_override("Environment.ImagePullCredentialsType", "CODEBUILD")
    cfn.add_property_override("TimeoutInMinutes", timeout_minutes)
