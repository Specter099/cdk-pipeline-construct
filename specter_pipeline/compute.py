"""Where a step runs: CodeBuild Lambda compute (the default) or EC2 compute (opt-in per step).

Lambda compute starts fast and is cheap, but has a hard 15-minute limit, no Docker, no caching and
no custom timeout. A step that can outlive that limit -- a Terraform plan or apply, a large deploy
-- must not run there: if it is killed mid-apply, the state is left locked and half-applied. Such a
step opts in with ``ec2=Ec2(...)``. It then runs on the Amazon Linux 2023 standard 6.0 image with
an explicit timeout, never privileged except a deploy that builds Docker images (``docker=True``,
the construct-only deploy action of a build-once pipeline, only). The toolchain is the same as on Lambda: the pinned,
hash-checked Node tarball and a venv built from python3.12, not the image's defaults. What does
differ: EC2 builds run as root with HOME=/root (Lambda: a non-root user, HOME=/tmp), and the image
tag is AWS-maintained, so its OS packages are patched under the same tag.
"""

from __future__ import annotations

import dataclasses

from aws_cdk import Duration
from aws_cdk import aws_codebuild as codebuild

from .runtimes import Arch, Runtime

_LAMBDA = {
    1: codebuild.ComputeType.LAMBDA_1GB,
    2: codebuild.ComputeType.LAMBDA_2GB,
    4: codebuild.ComputeType.LAMBDA_4GB,
    8: codebuild.ComputeType.LAMBDA_8GB,
    10: codebuild.ComputeType.LAMBDA_10GB,
}

#: EC2 sizes by CodeBuild's names: small 2 vCPU/3 GB, medium 4/7, large 8/15, xlarge 36/72,
#: 2xlarge 72/144.
_EC2 = {
    "small": codebuild.ComputeType.SMALL,
    "medium": codebuild.ComputeType.MEDIUM,
    "large": codebuild.ComputeType.LARGE,
    "xlarge": codebuild.ComputeType.X_LARGE,
    "2xlarge": codebuild.ComputeType.X2_LARGE,
}

#: Memory in GB of each EC2 size, for choosing one that is at least a Lambda size.
_EC2_MEMORY_GB = {"small": 3, "medium": 7, "large": 15, "xlarge": 72, "2xlarge": 144}

#: Lambda compute's hard limit, the time a Lambda step can take.
LAMBDA_LIMIT_MINUTES = 15

#: The image every EC2 step runs on: one major version. AWS republishes the tag with patches, so
#: the toolchain steps rely on is installed by the step itself (see runtimes.prelude).
EC2_IMAGE = codebuild.LinuxBuildImage.AMAZON_LINUX_2023_6

#: The ARM (Graviton) counterpart, for ``Ec2(arch=Arch.ARM64)``: the construct-only deploy action
#: only, so a deploy that builds ``linux/arm64`` Docker images builds them natively (no QEMU).
EC2_ARM_IMAGE = codebuild.LinuxArmBuildImage.AMAZON_LINUX_2023_STANDARD_4_0

#: Every EC2 image a step may run on, by CPU.
EC2_IMAGES = {Arch.X86_64: EC2_IMAGE, Arch.ARM64: EC2_ARM_IMAGE}


def project_prefix(name: str) -> str:
    """``name`` as the start of a CodeBuild project name, which allows letters, digits, hyphens and
    underscores but no dots. Same rule as the bucket names: dots become hyphens."""
    return name.replace(".", "-")


def compute_type(memory_gb: int) -> codebuild.ComputeType:
    """The Lambda compute type for ``memory_gb``."""
    try:
        return _LAMBDA[memory_gb]
    except KeyError:
        raise ValueError(
            f"Lambda compute memory must be one of {sorted(_LAMBDA)} GB, got {memory_gb}"
        ) from None


@dataclasses.dataclass(frozen=True)
class Ec2:
    """Run a step on EC2 compute.

    ``timeout_minutes`` is the CodeBuild build timeout (5 to 480; 480 is CodePipeline's limit
    for a CodeBuild action), default 60. Pick it from the step's worst case, not its usual run:
    a timeout during an apply has the same effect as Lambda's limit. ``memory_gb`` is ignored
    for an EC2 step; the size sets memory.

    ``docker=True`` runs the step privileged, with a Docker daemon, so ``cdk deploy`` can build and
    publish Docker image assets. ``arch=Arch.ARM64`` runs it on Graviton (the AL2023 aarch64
    standard image), so ``linux/arm64`` images build natively. Both are for the construct-only
    deploy action of a build-once pipeline (``DeployStep(stacks=..., ec2=...)`` with an
    ``Assembly``) and nothing else: that action's only input is the assembly, it is never a PR
    check, and it runs only after the approval. ``StandardPipeline`` refuses them anywhere else.
    """

    size: str = "small"
    timeout_minutes: int = 60
    arch: Arch = Arch.X86_64
    docker: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.arch, Arch):
            raise TypeError(f"EC2 arch must be an Arch, got {self.arch!r}")
        if not isinstance(self.docker, bool):
            raise TypeError(f"EC2 docker must be True or False, got {self.docker!r}")
        if not isinstance(self.size, str) or self.size not in _EC2:
            raise ValueError(f"EC2 size must be one of {sorted(_EC2)}, got {self.size!r}")
        if (
            not isinstance(self.timeout_minutes, int)
            or isinstance(self.timeout_minutes, bool)
            or not 5 <= self.timeout_minutes <= 480
        ):
            raise ValueError(
                f"EC2 timeout_minutes must be an integer from 5 to 480, got {self.timeout_minutes!r}"
            )

    def larger(self, other: Ec2 | None) -> Ec2:
        """The bigger of two sizes, with room for both timeouts (capped at 480): for a step
        that does another step's work first, as an assembly gate's PR check does."""
        if other is None:
            return self
        assert self.plain and other.plain, "only plain x86 EC2 settings combine"
        order = list(_EC2)
        size = max(self.size, other.size, key=order.index)
        return Ec2(size, min(480, self.timeout_minutes + other.timeout_minutes))

    @classmethod
    def at_least(cls, memory_gb: int, timeout_minutes: int = LAMBDA_LIMIT_MINUTES) -> Ec2:
        """The smallest EC2 size with at least ``memory_gb``: the EC2 equal of a Lambda step."""
        size = next(n for n, gb in _EC2_MEMORY_GB.items() if gb >= memory_gb)
        return cls(size, max(5, timeout_minutes))

    @property
    def plain(self) -> bool:
        """x86 and unprivileged: what every EC2 step but a Docker deploy must be."""
        return self.arch is Arch.X86_64 and not self.docker

    @property
    def image(self) -> codebuild.IBuildImage:
        return EC2_IMAGES[self.arch]

    @property
    def compute_type(self) -> codebuild.ComputeType:
        return _EC2[self.size]

    @property
    def timeout(self) -> Duration:
        return Duration.minutes(self.timeout_minutes)


def build_environment(
    runtime: Runtime, memory_gb: int, ec2: Ec2 | None, arch: Arch = Arch.X86_64
) -> codebuild.BuildEnvironment:
    """The CodeBuild environment of a step: Lambda (on ``arch``) unless it opted into EC2, which
    is x86 and unprivileged unless the ``Ec2`` says otherwise (a Docker deploy only)."""
    if ec2 is None:
        return codebuild.BuildEnvironment(
            build_image=runtime.lambda_image(arch), compute_type=compute_type(memory_gb)
        )
    return codebuild.BuildEnvironment(
        build_image=ec2.image, compute_type=ec2.compute_type, privileged=ec2.docker
    )


def build_timeout(ec2: Ec2 | None) -> Duration | None:
    """CodeBuild rejects a timeout on Lambda compute; EC2 steps always set theirs."""
    return ec2.timeout if ec2 is not None else None
