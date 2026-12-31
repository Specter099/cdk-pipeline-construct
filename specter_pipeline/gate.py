"""Declarative description of a pipeline check and a post-deploy step.

A repo supplies *data* (``Gate`` / ``PostDeployStep`` objects) and the shared
construct turns it into CodeBuild buildspecs. This is the per-repo
customisation point: runtime, compute size, install commands, environment
variables and the commands themselves. Repo-specific logic should live in the
repo's own scripts (e.g. ``scripts/ci-local.sh``) and be *called* from here.

Lambda compute has no instance, so there is no user data. ``install`` is the
equivalent hook.
"""

from __future__ import annotations

import dataclasses
import posixpath
import re
import shlex
from collections.abc import Mapping, Sequence
from typing import ClassVar

from aws_cdk import aws_iam as iam

from .compute import Ec2, compute_type
from .runtimes import NODE_HOME, Runtime
from .soak import ALARMS_FLAG, DEPLOY_MINUTES, MINUTES_FLAG, Soak

#: Environment every step gets. CI=true makes scripts such as ci-local.sh use
#: the ambient interpreter instead of building their own .venv.
BASE_ENV = {"CI": "true"}

#: Permissions a gate may take onto pull requests, where the PR head's code can use them. Only calls
#: that read and change nothing in the account belong here. CheckNoPublicAccess judges the policy
#: text it is sent: the worst a pull request can do with it is spend a fraction of a cent per call.
PR_SAFE_ACTIONS = frozenset({"access-analyzer:CheckNoPublicAccess"})


def pr_safe(statement: iam.PolicyStatement) -> bool:
    """Whether the statement only allows actions in ``PR_SAFE_ACTIONS``."""
    return (
        statement.effect is iam.Effect.ALLOW
        and bool(statement.actions)
        and not statement.not_actions
        and set(statement.actions) <= PR_SAFE_ACTIONS
    )


#: ``make`` where a shell would run it: at the start of a command, by name or path, also after
#: variables, a keyword or a wrapper such as ``time``, and inside ``sh -c '...'``. Words such as
#: "make" in a message or a package list, and names such as cmake or make.py, do not count.
_MAKE = re.compile(
    r"""(?:^|[;&|(){}`!\n]|\b(?:ba)?sh\s+-\w*c\s+["'])\s*"""
    r"(?:(?:then|do|else|if|while|until|time|env|exec|command|nice|timeout\s+\w+|\w+=\S*)\s+)*"
    r"(?:[\w./-]*/)?g?make(?=$|[\s;&|)}`\"'])"
)


def runs_make(command: str) -> bool:
    """True when ``command`` runs make. A text match to catch a mistake early, not a shell parse:
    it cannot see into scripts or variables."""
    return bool(_MAKE.search(command))


def validate_name(kind: str, name: str) -> None:
    """Step names become CodePipeline action and CodeBuild project names."""
    if not name or not all(c.isascii() and (c.isalnum() or c in "-_") for c in name):
        raise ValueError(
            f"{kind} name must be ASCII alphanumeric, '-' or '_': {name!r}"
        )


@dataclasses.dataclass(frozen=True)
class _Step:
    """Fields and validation every step shares. Subclasses change defaults only."""

    name: str
    commands: Sequence[str]
    runtime: Runtime = Runtime.PYTHON
    install: Sequence[str] = ()
    env: Mapping[str, str] = dataclasses.field(default_factory=dict)
    memory_gb: int = 2
    policy_statements: Sequence[iam.PolicyStatement] = ()
    #: Run on EC2 compute instead of Lambda (see ``compute.Ec2``). Keyword-only, so it does not
    #: shift the positional order of any step's fields.
    ec2: Ec2 | None = dataclasses.field(default=None, kw_only=True)
    #: Also put the pinned, hash-checked Go on PATH (see ``runtimes.go_prelude``), on any runtime,
    #: so Go steps run on Lambda compute, whose images have no Go. Keyword-only.
    go: bool = dataclasses.field(default=False, kw_only=True)

    _kind: ClassVar[str] = "step"

    def __post_init__(self) -> None:
        validate_name(self._kind, self.name)
        if isinstance(self.commands, str) or isinstance(self.install, str):
            raise TypeError(f"{self._kind} {self.name!r}: commands and install are lists of strings")
        # Frozen only guards attribute assignment; copy the sequences so a caller's later
        # list.append() cannot change a step (or add permissions) after validation.
        object.__setattr__(self, "commands", list(self.commands))
        object.__setattr__(self, "install", list(self.install))
        object.__setattr__(self, "policy_statements", tuple(self.policy_statements))
        object.__setattr__(self, "env", dict(self.env))
        if not self.commands and self._needs_commands():
            raise ValueError(f"{self._kind} {self.name!r} has no commands")
        if self.ec2 is not None and not isinstance(self.ec2, Ec2):
            raise TypeError(f"{self._kind} {self.name!r}: ec2 must be an Ec2(...) or None")
        if not isinstance(self.go, bool):
            raise TypeError(f"{self._kind} {self.name!r}: go must be True or False")
        if self.ec2 is None:
            compute_type(self.memory_gb)  # validates; on EC2 the size sets memory instead
            for command in [*self.install, *self.commands]:
                if runs_make(command):
                    raise ValueError(
                        f"{self._kind} {self.name!r}: {command!r} runs make, which cannot start "
                        "programs on Lambda compute (\"Operation not permitted\"). Write out the "
                        "commands the make target runs, or run the step on EC2 with ec2=Ec2(...)"
                    )

    def _needs_commands(self) -> bool:
        return True

    @property
    def environment(self) -> dict[str, str]:
        return {**BASE_ENV, **self.env}


@dataclasses.dataclass(frozen=True)
class Gate(_Step):
    """A check that must pass before deploy (and, by default, on pull requests).

    ``policy_statements`` grant the step's role extra AWS permissions (for example an
    analyzer API). The PR-check path runs the code of the PR head, so a gate that has its
    own AWS permissions is NOT run there: ``pull_request`` defaults to "yes if the gate has no
    policy statements". ``pull_request=True`` is refused for a gate with permissions, unless they
    are all in ``PR_SAFE_ACTIONS``; the PR check's role then gets them too.

    ``uses_assembly`` mounts the cloud assembly the pipeline deploys (``cdk.out``) into the
    gate's working directory, so the gate inspects the exact templates that ship instead of
    synthesizing its own. On a pull request there is no pipeline assembly: the PR project
    builds one first with the pipeline's assembly commands.

    ``approval_summary_file`` is a file whose first line the approver
    sees (cut to 300 characters): what the deploy will change, written by the gate's commands,
    as a Terraform root's plan summary already is. The pipeline fails if it is missing or empty.
    The path is read from the directory the gate's commands end in.

    ``group`` names one pipeline action that several small gates share. CodePipeline bills each
    action for at least a minute, so four ten-second checks cost four minutes apart and one
    together. Each gate still runs in a subshell of its own, all of them run even when one fails,
    and the action fails if any did, naming which. Pull requests are not affected: every gate
    keeps its own check and status there. The group runs on the smallest runtime that has every
    member's tools (Python and Node checks share Python+Node). Its gates run in the order given and
    share one venv, so put the one with the most dependencies, usually the tests, first.
    """

    pull_request: bool | None = None
    uses_assembly: bool = False
    approval_summary_file: str | None = None
    group: str | None = dataclasses.field(default=None, kw_only=True)

    _kind: ClassVar[str] = "gate"

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.pull_request is not None and not isinstance(self.pull_request, bool):
            raise TypeError(f"gate {self.name!r}: pull_request must be True, False or None")
        if self.uses_assembly and self.runtime is Runtime.TERRAFORM:
            raise ValueError(
                f"gate {self.name!r}: a Terraform gate cannot read the CDK assembly (its PR check "
                "synthesizes on Python+Node and would have no Terraform)"
            )
        if self.approval_summary_file is not None and (
            not re.fullmatch(r"[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*", self.approval_summary_file)
            or ".." in self.approval_summary_file.split("/")
            or self.approval_summary_file.startswith("-")
        ):
            raise ValueError(
                f"gate {self.name!r}: approval_summary_file must be a relative path below the "
                f"source, got {self.approval_summary_file!r}"
            )
        if self.pull_request and not all(pr_safe(s) for s in self.policy_statements):
            raise ValueError(
                f"gate {self.name!r} has its own IAM permissions and cannot run on pull requests: "
                f"that path executes the PR head's code (allowed there: {sorted(PR_SAFE_ACTIONS)})"
            )
        if self.group is not None:
            validate_name("gate group", self.group)
            if self.ec2 is not None or self.policy_statements or self.approval_summary_file:
                raise ValueError(
                    f"gate {self.name!r}: a gate with ec2, policy_statements or "
                    "approval_summary_file runs on its own and cannot join a group"
                )
            for key in self.env:
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                    raise ValueError(f"gate {self.name!r}: invalid environment variable name {key!r}")

    @property
    def runs_on_pull_requests(self) -> bool:
        if self.pull_request is None:
            return not self.policy_statements
        return self.pull_request


#: Collects the names of a group's failed gates while the others still run.
_GROUP_FAILED = "SPECTER_FAILED_GATES"


def _grouped_commands(gate: Gate) -> str:
    """One gate of a group as one shell command that never fails itself, but records a failure.

    The checks follow each command one by one, as CodeBuild itself does. ``set -e`` would not do:
    it ignores a failure on the left of ``&&``."""
    lines = [f"echo {shlex.quote(f'=== {gate.name}')}", "("]
    lines += [f"export {key}={shlex.quote(value)}" for key, value in gate.env.items()]
    for command in [*gate.install, *gate.commands]:
        lines += [command, "rc=$?; [ $rc -eq 0 ] || exit $rc"]
    lines += [")", f'[ $? -eq 0 ] || {_GROUP_FAILED}="${_GROUP_FAILED} {gate.name}"']
    return "\n".join(lines)


def _fail_as(name: str) -> str:
    """Stop the action if this gate failed. CodeBuild's error quotes the command that stopped it, so
    the failure email and the GitHub status can say which gate it was (they look for
    ``FAILED_GATE=``)."""
    return f'FAILED_GATE={name}; case "${_GROUP_FAILED} " in *" $FAILED_GATE "*) exit 1;; esac'


#: The runtimes whose tools each runtime has.
_HAS_TOOLS_OF = {
    Runtime.PYTHON: {Runtime.PYTHON},
    Runtime.NODE: {Runtime.NODE},
    Runtime.TERRAFORM: {Runtime.TERRAFORM, Runtime.PYTHON},
    Runtime.PYTHON_NODE: {Runtime.PYTHON_NODE, Runtime.PYTHON, Runtime.NODE},
}


def _group_runtime(group: str, members: Sequence[Gate]) -> Runtime:
    """The smallest runtime with the tools of every member."""
    needed = {member.runtime for member in members}
    for runtime, tools in _HAS_TOOLS_OF.items():
        if needed <= tools:
            return runtime
    raise ValueError(
        f"gate group {group!r}: no runtime has the tools of all of "
        f"{sorted(runtime.value for runtime in needed)}"
    )


def pipeline_gates(gates: Sequence[Gate]) -> list[Gate]:
    """The gates as the pipeline runs them: each ``group`` becomes one gate named after it, where
    its first member was. The action gets a runtime with every member's tools, and the largest
    memory any of them asks for."""
    groups: dict[str, list[Gate]] = {}
    for gate in gates:
        if gate.group is not None:
            groups.setdefault(gate.group, []).append(gate)
    alone = {gate.name for gate in gates if gate.group is None}
    merged: list[Gate] = []
    for gate in gates:
        if gate.group is None:
            merged.append(gate)
            continue
        members = groups[gate.group]
        if gate is not members[0]:
            continue
        if gate.group in alone:
            raise ValueError(f"gate group {gate.group!r} has the name of a gate outside it")
        merged.append(
            Gate(
                gate.group,
                [
                    f"{_GROUP_FAILED}=",
                    *(_grouped_commands(member) for member in members),
                    f'test -z "${_GROUP_FAILED}" || echo "failed:${_GROUP_FAILED}"',
                    *(_fail_as(member.name) for member in members),
                ],
                _group_runtime(gate.group, members),
                memory_gb=max(member.memory_gb for member in members),
                uses_assembly=any(member.uses_assembly for member in members),
                go=any(member.go for member in members),
            )
        )
    return merged


#: What the console shows of one summary, and short enough that several fit in an approval.
SUMMARY_LIMIT = 300


def summary_commands(path: str, variable: str) -> list[str]:
    """Export the first line of ``path`` as ``variable``, for the approval and the console."""
    missing = shlex.quote(f"{path}: the gate wrote no summary for the approver")
    return [
        f"test -s {shlex.quote(path)} || {{ echo {missing}; exit 1; }}",
        f"{variable}=$(head -n 1 {shlex.quote(path)} | cut -c 1-{SUMMARY_LIMIT})",
        f'test -n "${variable}" || {{ echo {missing}; exit 1; }}',
        f"export {variable}",
        f'echo "${variable}"',
    ]


@dataclasses.dataclass(frozen=True)
class Assembly(_Step):
    """Synthesize the application once; gates and the deploy consume the result.

    Only for ``deploy_step`` pipelines: with ``application_stage`` the pipeline's own Synth
    step already builds the assembly that is deployed. The step gets Node and the pinned CDK
    CLI. Its ``output_dir`` (default ``cdk.out``) becomes an artifact that is linked at the
    same path for every gate with ``uses_assembly=True``, and is the only input of the
    construct-only deploy action, which snapshots it and deploys the snapshot
    (``DeployStep(stacks=[...])``).
    """

    name: str = "Assemble"
    commands: Sequence[str] = ("cdk synth",)
    runtime: Runtime = Runtime.PYTHON_NODE
    memory_gb: int = 4
    output_dir: str = "cdk.out"

    _kind: ClassVar[str] = "assembly"

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.policy_statements:
            raise ValueError(
                "the assembly step takes no IAM permissions: synthesis must not need AWS "
                "(commit cdk.context.json instead of looking values up)"
            )
        if self.runtime is not Runtime.PYTHON_NODE:
            raise ValueError("the assembly step runs the CDK CLI and needs Runtime.PYTHON_NODE")
        raw = self.output_dir
        norm = posixpath.normpath(raw) if raw else ""
        # Stored normalised: the value becomes a CodeBuild artifact directory and the target of
        # CDK Pipelines' `ln -s`, which fails on "cdk.out/" or "./cdk.out".
        if (
            not re.fullmatch(r"(\./)?[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*/?", raw or "")
            or ".." in raw.split("/")
            or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*(/[A-Za-z0-9_.-]+)*", norm)
        ):
            raise ValueError(
                f"assembly output_dir must be a relative path below the source, got {raw!r}"
            )
        object.__setattr__(self, "output_dir", norm)
        if self.name.startswith(("Gate-", "Deploy-", "Post-", "Approve-")):
            raise ValueError(f"assembly name {self.name!r} collides with the pipeline's step names")


@dataclasses.dataclass(frozen=True)
class DeployStep(_Step):
    """Deploy the application by running the repo's own deploy command.

    Use this instead of ``application_stage`` for a stack that is already live.
    Wrapping an existing stack in a CDK Pipelines ``Stage`` changes the
    construct path that Lambda permissions and event-source mappings embed in
    their logical IDs, so CloudFormation would delete and recreate them on the
    first deploy. Running ``cdk deploy <stack>`` from the repo's own app keeps
    every logical ID exactly as it is.

    The step's role must be allowed to assume the CDK bootstrap roles (the
    construct grants ``sts:AssumeRole`` on ``cdk-*`` roles for this account).

    With an ``Assembly`` (build once) give ``stacks`` instead of a deploy command. The deploy
    is then a construct-only action: its only input is the assembly artifact (no source, so no
    repo code or ``cdk.json`` runs there), and it runs the pinned CLI by absolute path:
    ``cdk deploy --app <snapshot> <stacks> <deploy_args>`` (``--require-approval never`` is
    added unless ``deploy_args`` sets ``--require-approval``). The deploy may assume the CDK
    bootstrap roles of this pipeline's account and region, plus those of each
    ``(account, region)`` in ``deploy_environments`` (for cross-account or cross-region stacks,
    whose environments must be bootstrapped to trust this account). ``install``/``commands``, if any,
    run before it in a separate ``PreDeploy-<name>`` action that holds ``policy_statements``
    but cannot assume the CDK deploy roles; they may not use the CDK CLI.

    ``soak`` watches the application after the deploy and undoes the deploy if it breaks (see
    ``soak.py``). The deploy action waits for it, once per stack that changed, so it needs
    ``ec2=Ec2(timeout_minutes=...)`` with room for that.

    ``release_report`` tells the approver whether fixed rules would have let this deploy go out
    without asking (see ``release_report.py``). It only reports: the approval stays. The rules count
    on a rollback, so it needs a ``soak``.
    """

    commands: Sequence[str] = ()
    runtime: Runtime = Runtime.PYTHON_NODE
    memory_gb: int = 4
    stacks: Sequence[str] = ()
    deploy_args: Sequence[str] = ()
    deploy_environments: Sequence[tuple[str, str]] = ()
    soak: Soak | None = dataclasses.field(default=None, kw_only=True)
    release_report: bool = dataclasses.field(default=False, kw_only=True)

    _kind: ClassVar[str] = "deploy step"

    def __post_init__(self) -> None:
        for field in ("stacks", "deploy_args"):
            if isinstance(getattr(self, field), str):
                raise TypeError(f"deploy step {self.name!r}: {field} is a list of strings")
            object.__setattr__(self, field, tuple(getattr(self, field)))
        super().__post_init__()
        object.__setattr__(
            self, "deploy_environments", tuple(tuple(e) for e in self.deploy_environments)
        )
        for env in self.deploy_environments:
            if (
                len(env) != 2
                or not all(isinstance(x, str) for x in env)
                or not re.fullmatch(r"\d{12}", env[0])
                or not re.fullmatch(r"[a-z]{2}(-[a-z]+)+-\d", env[1])
            ):
                raise ValueError(
                    f"deploy step {self.name!r}: deploy_environments entries are "
                    f"(12-digit account, region), got {env!r}"
                )
        for stack in self.stacks:
            if not re.fullmatch(r"[A-Za-z0-9*][A-Za-z0-9_*/.-]*", stack):
                raise ValueError(f"deploy step {self.name!r}: invalid stack name {stack!r}")
        for arg in self.deploy_args:
            if owns_deploy_flag(arg):
                raise ValueError(
                    f"deploy step {self.name!r}: {arg!r} sets --app, --build or --output, "
                    "which the construct sets, not deploy_args"
                )
        self._check_soak()
        self._check_release_report()

    def _check_release_report(self) -> None:
        what = f"deploy step {self.name!r}"
        if not isinstance(self.release_report, bool):
            raise TypeError(f"{what}: release_report must be True or False")
        if not self.release_report:
            return
        if self.soak is None or self.soak.minutes == 0:
            raise ValueError(f"{what}: release_report needs a soak: its rules count on a rollback")
        for stack in self.stacks:
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]*", stack):
                raise ValueError(f"{what}: release_report needs plain stack names, got {stack!r}")

    def _check_soak(self) -> None:
        if self.soak is None:
            return
        what = f"deploy step {self.name!r}"
        if not isinstance(self.soak, Soak):
            raise TypeError(f"{what}: soak must be a Soak(...) or None")
        if not self.stacks:
            raise ValueError(f"{what}: a soak needs stacks=[...], the build-once deploy")
        if any(_long_flag(a) in (ALARMS_FLAG, MINUTES_FLAG) for a in self.deploy_args):
            raise ValueError(f"{what}: soak sets {ALARMS_FLAG} and {MINUTES_FLAG}, not deploy_args")
        if self.soak.minutes == 0:
            return
        if self.deploy_environments:
            raise ValueError(
                f"{what}: CloudFormation can only watch alarms in a stack's own account and region, "
                "so a soak cannot be combined with deploy_environments"
            )
        needed = DEPLOY_MINUTES + self.soak.minutes * len(self.stacks)
        if self.ec2 is None or self.ec2.timeout_minutes < needed:
            raise ValueError(
                f"{what}: the deploy waits {self.soak.minutes} minutes for each stack that changed, "
                f"which Lambda compute cannot. Use ec2=Ec2(timeout_minutes={needed}) or more"
            )

    def _needs_commands(self) -> bool:
        return not self.stacks


@dataclasses.dataclass(frozen=True)
class PostDeployStep(_Step):
    """A step that runs after the application stage deploys successfully."""

    runtime: Runtime = Runtime.NODE
    memory_gb: int = 4

    _kind: ClassVar[str] = "post-deploy step"


# --- build once: the deploy step deploys a snapshot of the assembly --------------------------

#: Where the construct-only deploy action copies the assembly before deploying it.
SNAPSHOT_DIR = "/tmp/assembly"

#: The pinned CDK CLI, run by absolute path so a PATH change cannot swap it.
CDK_BIN = f"{NODE_HOME}/bin/cdk"

#: Flags the construct sets on the deploy itself. --build and --output would run or redirect a
#: synthesis; --app is the snapshot.
_OWNED_LONG = ("--app", "--build", "--output")

#: Where the CLI runs: a fresh empty directory, so no ./cdk.json (and its "build" hook) is read.
DEPLOY_WORKDIR = "/tmp/deploy"


def _long_flag(arg: str) -> str:
    """The canonical spelling of a long option as the CLI parses it: --requireApproval and
    --require-approval are one flag; --no-app negates --app."""
    flag = arg.split("=", 1)[0]
    if not flag.startswith("--"):
        return flag
    flag = "--" + re.sub(r"(?<=[a-z0-9])([A-Z])", r"-\1", flag[2:]).lower()
    return "--" + flag[5:] if flag.startswith("--no-") else flag


def owns_deploy_flag(arg: str) -> bool:
    """``--app``/``--build``/``--output`` in any spelling the CLI accepts (``--app=x``,
    ``--no-app``, ``--outputDir``-style camelCase) or a short-flag cluster holding ``-a`` or
    ``-o`` (``-va``)."""
    if _long_flag(arg) in _OWNED_LONG:
        return True
    return bool(re.fullmatch(r"-[A-Za-z]*[ao][A-Za-z]*(=.*)?", arg))


#: The CDK CLI in any spelling a shell could run: cdk, aws-cdk (also as a path such as
#: node_modules/aws-cdk/bin/cdk.js), cdk@2, .../bin/cdk, in a loop, subshell, backticks or
#: wrapper. Not cdk.out, cdk.json, aws-cdk-lib, @aws-cdk/* packages, cdk_nag, cdk8s or a cdk/
#: directory in a path.
#: A bare word "cdk" (`cd cdk`, `--prefix cdk`) is still refused.
_CDK_CLI = re.compile(
    r"(?<![\w.@-])aws-cdk(@[\w.^~*-]*)?(?![\w.-])"
    r"|(?<![\w.-])cdk(@[\w.^~*-]*)?(?![\w./-])"
)


def mentions_cdk_cli(command: str) -> bool:
    """True when ``command`` could run the CDK CLI. A plain text match, not a shell parse, so
    nothing a shell can express hides it; it cannot see into scripts or variables."""
    return bool(_CDK_CLI.search(command))


def snapshot_commands(mount: str) -> list[str]:
    """Copy the assembly at ``mount`` to SNAPSHOT_DIR and refuse one that carries a cdk.json
    (whose "build" hook the CLI would run before loading the snapshot). Fails if the assembly is
    missing or empty."""
    src = shlex.quote(f"{mount}/.")
    manifest = shlex.quote(f"{mount}/manifest.json")
    return [
        f'test -f {manifest} || {{ echo "no cloud assembly at {mount}"; exit 1; }}',
        f"rm -rf {SNAPSHOT_DIR} && mkdir -p {SNAPSHOT_DIR} && cp -R {src} {SNAPSHOT_DIR}/",
        f'test ! -e {SNAPSHOT_DIR}/cdk.json || {{ echo "the assembly contains a cdk.json; refusing"; exit 1; }}',
    ]


def deploy_command(stacks: Sequence[str], deploy_args: Sequence[str]) -> str:
    """Run the pinned CLI from a fresh empty directory against the snapshot."""
    args = list(deploy_args)
    if not any(_long_flag(a) == "--require-approval" for a in args):
        args += ["--require-approval", "never"]  # no TTY: a prompt would fail the deploy
    cli = shlex.join([CDK_BIN, "deploy", "--app", SNAPSHOT_DIR, *stacks, *args])
    return f"rm -rf {DEPLOY_WORKDIR} && mkdir -p {DEPLOY_WORKDIR} && cd {DEPLOY_WORKDIR} && {cli}"


#: What may appear outside quotes in a deploy command: shlex.quote's output never needs more.
_SAFE_UNQUOTED = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_./:=@%+,- ")


def _only_safe_unquoted(cli: str) -> bool:
    """True when everything outside single quotes is a plain word character or a space, and
    double quotes appear only in shlex.quote's '"'"' idiom. So no operator, expansion ($, `,
    globs, ~), comment or newline can act, while quoted arguments may hold anything."""
    i, n = 0, len(cli)
    while i < n:
        ch = cli[i]
        if ch == "'":
            end = cli.find("'", i + 1)
            if end < 0:
                return False
            i = end + 1
        elif ch == '"':
            end = cli.find('"', i + 1)
            if end < 0 or cli[i + 1 : end] != "'":
                return False
            i = end + 1
        elif ch in _SAFE_UNQUOTED:
            i += 1
        else:
            return False
    return True


def split_deploy_command(command: str) -> list[str] | None:
    """The CLI tokens of a ``deploy_command`` string, or None if it is not one."""
    prefix = f"rm -rf {DEPLOY_WORKDIR} && mkdir -p {DEPLOY_WORKDIR} && cd {DEPLOY_WORKDIR} && "
    if not command.startswith(prefix):
        return None
    cli = command[len(prefix):]
    if not _only_safe_unquoted(cli):
        return None
    try:
        tokens = shlex.split(cli)
    except ValueError:
        return None
    if tokens[:4] != [CDK_BIN, "deploy", "--app", SNAPSHOT_DIR]:
        return None
    return tokens


def names_path(command: str, path: str) -> bool:
    """True when ``command`` names ``path`` (or ``./path``) as a whole path: alone, or as the
    leading directory of a longer one, not as part of another name (cdk.out is not named by
    infra/cdk.out or cdk.outdated)."""
    p = re.escape(posixpath.normpath(path))
    return bool(re.search(rf"(?<![\w.~/$-])(\./)?{p}(?![\w.-])", command))
