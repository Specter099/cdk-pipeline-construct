"""Reusable contract assertions for pipelines built with ``StandardPipeline``.

Every consuming repo needs to prove the same things about its synthesized pipeline
stack. Those invariants live here so a repo's own test file is a handful of lines plus
whatever is specific to that repo (for example, that its deploy command matches its
CI workflow). Each function raises ``AssertionError`` with a message that names the
violated invariant; none depends on pytest.

    from specter_pipeline.testing import assert_standard_contract

    def test_pipeline_contract():
        assert_standard_contract(template, gates=GATES, name_prefix="my-repo")

Every invariant here was either found by a real defect or measured against a live
pipeline; the comments say which.
"""

from __future__ import annotations

import copy
import fnmatch
import json
import re
import shlex
import weakref
from collections.abc import Iterable, Mapping, Sequence

from aws_cdk.assertions import Template

from .backup import (
    BACKUP_ACTION,
    BUCKET_ENV,
    COMMIT_ENV,
    OWNER_ENV,
    PREFIX_ENV,
    SourceBackup,
    backup_commands,
    history_commands,
)
from .brief import (
    BRIEF_LINE_VAR,
    BRIEF_MODEL_ENV,
    BRIEF_PLAN_ENV,
    BRIEF_VAR,
    DEFAULT_BRIEF_MODEL,
    brief_commands,
)
from .compute import EC2_ARM_IMAGE, EC2_IMAGE, project_prefix
from .drift import drift_commands
from .gate import (
    PR_SAFE_ACTIONS,
    SNAPSHOT_DIR,
    Assembly,
    DeployStep,
    Gate,
    PostDeployStep,
    mentions_cdk_cli,
    names_path,
    owns_deploy_flag,
    pipeline_gates,
    snapshot_commands,
    split_deploy_command,
)
from .integrity import ASSEMBLY_SHA256_VAR, check_command, seal_commands
from .pipeline import artifact_bucket_purpose
from .release_report import JUDGE_ACTION, VERDICT_VAR, judge_commands
from .runtimes import (
    NODE_LINUX_X64_SHA256,
    TERRAFORM_LINUX_SHA256,
    Arch,
    Runtime,
    cdk_cli_install,
    node_tarball_prelude,
    pip_install,
    prelude,
    python_prelude,
    terraform_prelude,
)
from .self_update import (
    APPROVE_ACTION,
    CHANGED_VAR,
    COMPARE_ACTION,
    SHA256_VAR,
    UPDATE_ACTION,
    UPDATE_STAGE,
    compare_commands,
    update_commands,
)
from .soak import (
    ALARMS_FLAG,
    MINUTES_FLAG,
    before_deploy_command,
    site_alarm_name,
    split_either,
)
from .terraform import (
    APPROVED_PLAN_ENV,
    CHECK_PLAN_ENV,
    PLAN_BUCKET_ENV,
    PLAN_FILE,
    PLAN_JSON,
    PLAN_SHA256_VAR,
    PLAN_SUMMARY_VAR,
    TerraformRoot,
    apply_commands,
    plan_check_commands,
    plan_commands,
    secret_base_arn,
    secrets_buildspec,
)
from .terraform import CHECKOV as TF_CHECKOV

#: The exact actions a PR-check role may hold (measured on a synthesized pipeline): its own
#: logs, the report permissions CodeBuild adds for the project's own report group, and the
#: connection token. Anything else, including a wider action under an allowed prefix, fails.
_PR_ROLE_ALLOWED_ACTIONS = frozenset(
    {
        "logs:CreateLogGroup",
        "logs:CreateLogStream",
        "logs:PutLogEvents",
        "codebuild:CreateReportGroup",
        "codebuild:CreateReport",
        "codebuild:UpdateReport",
        "codebuild:BatchPutTestCases",
        "codebuild:BatchPutCodeCoverages",
        "codeconnections:GetConnectionToken",
        "codeconnections:GetConnection",
    }
)


#: A Template never changes once made, but every ``find_resources``/``to_json`` call is a round
#: trip into the jsii Node process that serializes the whole template again: measured at about
#: 94% of a contract check's time. Read it across once per Template and filter in Python.
_TEMPLATE_JSON: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def _template_json(template: Template) -> dict:
    """The template's JSON, read once per ``Template``. Callers must not mutate it. Anything
    else that quacks like a Template (a test's editable stand-in) is read every time."""
    if not isinstance(template, Template):
        return template.to_json()
    try:
        return _TEMPLATE_JSON[template]
    except KeyError:
        doc = _TEMPLATE_JSON[template] = template.to_json()
        return doc


def _find_resources(template: Template, cfn_type: str) -> dict:
    """``template.find_resources(cfn_type)`` from the cached JSON. Each result is a copy, as
    jsii's is, so a caller that edits it cannot change what the next check reads."""
    if not isinstance(template, Template):
        return template.find_resources(cfn_type)
    return {
        lid: copy.deepcopy(res)
        for lid, res in (_template_json(template).get("Resources") or {}).items()
        if res.get("Type") == cfn_type
    }


def _as_list(value) -> list:
    return value if isinstance(value, list) else [value]


def _is_wildcard_resource(resource) -> bool:
    """'*' itself, or an ARN whose resource field is exactly '*' (for example arn:aws:s3:::*).
    An intrinsic Fn::Join is flattened with '_' standing in for its non-literal parts."""
    if isinstance(resource, dict):
        join = resource.get("Fn::Join")
        if not join:
            return False
        resource = join[0].join(p if isinstance(p, str) else "_" for p in join[1])
    if not isinstance(resource, str):
        return False
    if resource == "*":
        return True
    parts = resource.split(":", 5)
    return resource.startswith("arn:") and len(parts) == 6 and parts[5] == "*"


def _role_policy_statements(template: Template, role_ids: set[str]) -> list[tuple[str, dict]]:
    """(role id, statement) for every statement that reaches one of ``role_ids``: standalone
    AWS::IAM::Policy resources and the role's own inline policies. A role with managed policies
    attached is itself a failure here, so it never reaches the caller silently."""
    out: list[tuple[str, dict]] = []
    roles = _find_resources(template, "AWS::IAM::Role")
    for rid in role_ids:
        props = roles[rid]["Properties"]
        assert not props.get("ManagedPolicyArns"), f"{rid} has managed policies attached"
        for inline in props.get("Policies", []):
            out += [(rid, st) for st in _as_list(inline["PolicyDocument"]["Statement"])]
    for pol in _find_resources(template, "AWS::IAM::Policy").values():
        attached = {r["Ref"] for r in pol["Properties"].get("Roles", []) if "Ref" in r}
        for rid in attached & role_ids:
            out += [(rid, st) for st in _as_list(pol["Properties"]["PolicyDocument"]["Statement"])]
    for rid, st in out:
        assert "NotAction" not in st and "NotResource" not in st, (
            f"{rid} uses NotAction/NotResource: {st}"
        )
    return out


def pipeline(template: Template) -> dict:
    """Properties of the single CodePipeline in ``template``."""
    found = _find_resources(template, "AWS::CodePipeline::Pipeline")
    assert len(found) == 1, f"expected exactly one pipeline, found {len(found)}"
    return next(iter(found.values()))["Properties"]


def projects(template: Template) -> dict:
    return _find_resources(template, "AWS::CodeBuild::Project")


def billed_actions(template: Template, *, pipeline_update: bool = False) -> list[str]:
    """``Stage/Action`` of every action an ordinary run pays for.

    CodePipeline V2 bills each action by the started minute, so a five-second action costs as much
    as a 59-second one, and the number of actions is the floor of what a run costs. Manual
    approvals are free and left out. The ``UpdatePipeline`` stage is skipped unless the commit
    changes the pipeline, so its action counts only with ``pipeline_update=True``."""
    return [
        f"{stage['Name']}/{action['Name']}"
        for stage in pipeline(template)["Stages"]
        if pipeline_update or stage["Name"] != UPDATE_STAGE
        for action in stage["Actions"]
        if action["ActionTypeId"]["Category"] != "Approval"
    ]


def assert_billed_actions(template: Template, at_most: int, *, pipeline_update: bool = False) -> None:
    """An ordinary run pays for ``at_most`` actions or fewer (see ``billed_actions``). Put the
    repo's current number in its contract test, so a step added later has to be a decision."""
    found = billed_actions(template, pipeline_update=pipeline_update)
    assert len(found) <= at_most, (
        f"a run pays for {len(found)} actions, more than the {at_most} allowed. CodePipeline bills "
        "each one at least a minute: give a small check a Gate(group=...) so it shares an action, "
        f"or raise the allowance on purpose. They are: {', '.join(found)}"
    )


def _read_buildspec(props: dict) -> dict | None:
    """A project's inline buildspec as a dict, or None if it has none we can read. A buildspec
    holding CDK tokens is an Fn::Join; its non-literal parts read as TOKEN."""
    source = props.get("Source")
    spec = source.get("BuildSpec") if isinstance(source, dict) else None
    try:
        if isinstance(spec, dict) and "Fn::Join" in spec:
            sep, parts = spec["Fn::Join"]
            spec = sep.join(p if isinstance(p, str) else "TOKEN" for p in parts)
        if not isinstance(spec, str):
            return None
        parsed = json.loads(spec)
    except (ValueError, TypeError, AttributeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _step_buildspec(template: Template, step_name: str) -> dict:
    for res in projects(template).values():
        if str(res["Properties"].get("Description", "")).endswith(f"/{step_name}"):
            spec = _read_buildspec(res["Properties"])
            assert spec is not None, f"cannot read the buildspec of {step_name!r}"
            return spec
    raise AssertionError(f"no CodeBuild project for pipeline step {step_name!r}")


def step_commands(template: Template, step_name: str) -> list[str]:
    """The buildspec commands of the CodeBuild project behind pipeline step ``step_name``
    (for example ``"Deploy-app"`` or ``"Gate-tests"``)."""
    return _step_buildspec(template, step_name)["phases"]["build"]["commands"]


_MOUNT = re.compile(r"""ln -s -- "\$CODEBUILD_SRC_DIR_([A-Za-z0-9_]+)" '([^']+)'""")


def step_mounts(template: Template, step_name: str) -> dict[str, str]:
    """{artifact name: directory} for the extra artifacts CDK Pipelines links into a step's
    working directory (``additional_inputs``)."""
    spec = _step_buildspec(template, step_name)
    install = spec.get("phases", {}).get("install", {}).get("commands", [])
    return {m.group(1): m.group(2) for cmd in install for m in _MOUNT.finditer(cmd)}


def pr_projects(template: Template, name_prefix: str) -> dict:
    return {
        lid: res
        for lid, res in projects(template).items()
        if str(res["Properties"].get("Name", "")).startswith(f"{project_prefix(name_prefix)}-pr-")
    }


def _stage(template: Template, name: str) -> dict:
    stages = {s["Name"]: s for s in pipeline(template)["Stages"]}
    assert name in stages, f"pipeline has no stage {name!r} (stages: {list(stages)})"
    return stages[name]


# --- individual invariants ----------------------------------------------------------


def _project_step_name(props: dict) -> str:
    """A project's pipeline step name ("Gate-x", "Deploy-app") or, for a PR check, its name."""
    desc = str(props.get("Description", ""))
    if desc.startswith("Pipeline step "):
        return desc.rsplit("/", 1)[-1]
    return str(props.get("Name", ""))


def _construct_generated(props: dict, pr_prefix: str | None = None) -> bool:
    """CDK Pipelines' step projects (by description) and the PR checks (by their
    ``{repo}-pr-`` name, which a reworded description cannot hide)."""
    if str(props.get("Description", "")).startswith("Pipeline step "):
        return True
    if pr_prefix is not None:
        pr_prefix = project_prefix(pr_prefix)
        return str(props.get("Name", "")).startswith((f"{pr_prefix}-pr-", f"{pr_prefix}-drift-"))
    return str(props.get("Description", "")).startswith(("PR check ", "Terraform drift check "))


def _buildspec_commands(props: dict) -> list[str] | None:
    """The build-phase commands of a project's inline buildspec, or None."""
    spec = _read_buildspec(props)
    try:
        cmds = spec["phases"]["build"]["commands"]  # type: ignore[index]
    except (KeyError, TypeError):
        return None
    return cmds if isinstance(cmds, list) else None


def _ec2_preludes(
    runtimes: Iterable[Runtime] = tuple(Runtime),
    *,
    ec2: bool = True,
    ec2_arch: Arch = Arch.X86_64,
    go: Iterable[bool] = (False,),
) -> list[list[str]]:
    return [
        prelude(rt, v, tf, ec2=ec2, arch=arch, ec2_arch=ec2_arch, go=with_go)
        for with_go in go
        for rt in runtimes
        for v in NODE_LINUX_X64_SHA256
        for tf in TERRAFORM_LINUX_SHA256
        # An EC2 step runs on its declared CPU (x86 unless it is an ARM Docker deploy); a Lambda
        # step may run on either CPU (StandardPipeline(arch=...)).
        for arch in ((ec2_arch,) if ec2 else tuple(Arch))
    ]


#: CodeBuild's environment types for Lambda compute, x86 and ARM.
_LAMBDA_TYPES = ("LINUX_LAMBDA_CONTAINER", "ARM_LAMBDA_CONTAINER")


#: Toolchain set-up that must only appear in a prelude, never after it. (A step's own venv for
#: its tools is fine; selecting another interpreter or fetching another runtime is not.)
_TOOLCHAIN_MARKERS = ("PYENV_VERSION", "/tmp/node.tgz", "/tmp/terraform.zip", "/tmp/go.tgz")


def _assert_ec2_toolchain(
    step: str,
    cmds: list[str],
    runtime: Runtime | None,
    arch: Arch = Arch.X86_64,
    go: bool = False,
) -> None:
    """Known runtime: exactly that runtime's EC2 prelude first. Unknown: the longest matching
    prelude first, and no toolchain set-up after it (so half of a two-runtime prelude cannot
    pass as a one-runtime one with the rest done by hand)."""
    if runtime is not None:
        assert any(cmds[: len(p)] == p for p in _ec2_preludes([runtime], ec2_arch=arch, go=(go,))), (
            f"{step} on EC2 does not start with the pinned {runtime.name} toolchain set-up: {cmds[:3]}"
        )
        return
    matches = [p for p in _ec2_preludes(ec2_arch=arch, go=(False, True)) if cmds[: len(p)] == p]
    assert matches, f"{step} on EC2 does not start with the pinned toolchain set-up: {cmds[:3]}"
    rest = cmds[max(len(p) for p in matches):]
    stray = [c for c in rest if any(m in c for m in _TOOLCHAIN_MARKERS)]
    assert not stray, f"{step} on EC2 sets up a toolchain outside the pinned prelude: {stray}"


def _assert_x86_lambda(step: str, env: dict) -> None:
    """On x86 Lambda compute: a Terraform plan is made on the platform it is applied on."""
    assert env["Type"] == "LINUX_LAMBDA_CONTAINER", (
        f"{step} is declared Lambda (plan_ec2=None) but is on {env['Type']}, not x86 Lambda"
    )


def assert_lambda_compute(
    template: Template,
    ec2_steps: Iterable[str] = (),
    runtimes: Mapping[str, Runtime] | None = None,
    pr_prefix: str | None = None,
    docker_steps: Iterable[str] = (),
    arm_ec2_steps: Iterable[str] = (),
    go_steps: Iterable[str] = (),
) -> None:
    """Every CodeBuild project, including CDK Pipelines' own, runs on Lambda compute, except the
    steps named in ``ec2_steps`` (pipeline step names such as ``Gate-tf-plan`` or PR-check
    project names such as ``my-repo-pr-tf-plan``), which must run on EC2: the pinned standard
    image, never privileged, with an explicit timeout. A step on EC2 that is not declared fails,
    and so does a declared one that is missing or on Lambda.

    ``docker_steps`` (EC2 steps that must be privileged, with a Docker daemon) and
    ``arm_ec2_steps`` (EC2 steps that must be on the pinned ARM image) are the exceptions to x86 and
    unprivileged; only the construct-only deploy action of a Docker deploy is either.

    ``go_steps`` (steps with ``go=True``) must also set up the pinned Go, when their runtime is
    in ``runtimes``."""
    found = projects(template)
    assert found, "no CodeBuild projects in the template"
    docker = set(docker_steps)
    arm = set(arm_ec2_steps)
    with_go = set(go_steps)
    declared = set(ec2_steps) | docker | arm
    seen: list[str] = []
    for logical_id, res in found.items():
        props = res["Properties"]
        env = props["Environment"]
        step = _project_step_name(props)
        if step in docker:
            assert env.get("PrivilegedMode") is True, f"{step} is declared Docker but is not privileged"
        else:
            assert not env.get("PrivilegedMode"), f"{logical_id} is privileged"
        for key in ("VpcConfig", "FileSystemLocations"):
            assert key not in props, f"{logical_id} sets {key}"
        # NO_CACHE is CloudFormation's explicit default; anything else is real caching.
        assert props.get("Cache", {"Type": "NO_CACHE"}) == {"Type": "NO_CACHE"}, (
            f"{logical_id} enables caching"
        )
        if step in declared:
            seen.append(step)
            on_arm = step in arm
            want_type, want_image = (
                ("ARM_CONTAINER", EC2_ARM_IMAGE) if on_arm else ("LINUX_CONTAINER", EC2_IMAGE)
            )
            assert env["Type"] == want_type, f"{step} is declared EC2 but is not on EC2 ({want_type})"
            assert env["Image"] == want_image.image_id, (
                f"{step} runs on {env['Image']}, not the pinned EC2 image {want_image.image_id}"
            )
            assert 5 <= int(props.get("TimeoutInMinutes", 0)) <= 480, (
                f"{step} on EC2 has no explicit timeout"
            )
            assert env["ComputeType"].startswith("BUILD_GENERAL1_"), f"{step} on EC2 has a Lambda size"
            # A project the construct generated must start with one of its own EC2 toolchain
            # set-ups (pinned Node; Python 3.12 selected through pyenv): never the image's own.
            if _construct_generated(props, pr_prefix):
                cmds = _buildspec_commands(props)
                assert cmds is not None, f"{step}: cannot read its buildspec commands"
                _assert_ec2_toolchain(
                    step,
                    cmds,
                    (runtimes or {}).get(step),
                    Arch.ARM64 if on_arm else Arch.X86_64,
                    step in with_go,
                )
            continue
        assert env["Type"] in _LAMBDA_TYPES, (
            f"{logical_id} ({step}) is not on Lambda compute and is not declared in ec2_steps"
        )
        for key in ("TimeoutInMinutes", "QueuedTimeoutInMinutes"):
            assert key not in props, (
                f"{logical_id} sets {key}, which Lambda compute does not support"
            )
        # A step whose runtime is known gets exactly that runtime's pinned set-up on Lambda too
        # (the Lambda images carry no Terraform, and only Python or Node).
        runtime = (runtimes or {}).get(step)
        if runtime is not None and _construct_generated(props, pr_prefix):
            cmds = _buildspec_commands(props)
            assert cmds is not None, f"{step}: cannot read its buildspec commands"
            preludes = _ec2_preludes([runtime], ec2=False, go=(step in with_go,))
            assert any(cmds[: len(p)] == p for p in preludes), (
                f"{step} on Lambda does not start with the pinned {runtime.name} toolchain set-up: {cmds[:3]}"
            )
    missing = declared - set(seen)
    assert not missing, f"no CodeBuild project for EC2 steps {sorted(missing)}"
    twice = sorted({n for n in seen if seen.count(n) > 1})
    assert not twice, f"EC2 step names {twice} match more than one project; they are ambiguous"


def assert_ci_env_on_repo_command_projects(template: Template) -> None:
    """CI=true is set wherever repo commands run (scripts then use the ambient interpreter)."""
    for logical_id, res in projects(template).items():
        if "FileAsset" in logical_id:
            continue  # CDK-managed: asset publishing
        env = {
            v["Name"]: v["Value"]
            for v in res["Properties"]["Environment"].get("EnvironmentVariables", [])
        }
        assert env.get("CI") == "true", f"{logical_id} does not set CI=true"


def assert_stage_order(template: Template, deploy_stage: str = "Deploy") -> None:
    names = [s["Name"] for s in pipeline(template)["Stages"]]
    # CDK Pipelines adds an "Assets" stage between UpdatePipeline and the rest when a stage-deployed
    # application has file or Docker assets; it is the framework's and optional.
    if "Assets" in names:
        assert names.index("Assets") == 3, f"Assets in the wrong place: {names}"
        names.remove("Assets")
    assert names == ["Source", "Build", "UpdatePipeline", "Gates", deploy_stage], (
        f"unexpected stage order: {names}"
    )


def assert_pipeline_update_approved(template: Template, require_approval: bool = True) -> None:
    """The pipeline changes itself only after a person approves the change.

    ``Compare-pipeline`` runs after Synth and only the construct's commands; ``UpdatePipeline`` is
    skipped only when it found no change; its approval comes strictly before ``Update-pipeline``,
    which deploys only the compared files of the pipeline's own stack; and nothing that runs
    before an approval may assume the CDK deploy role."""
    assert not any("SelfMutat" in lid for lid in projects(template)), (
        "CDK Pipelines' own self-mutation is on: it updates the pipeline before any approval"
    )
    build = {a["Name"]: a for a in _stage(template, "Build")["Actions"]}
    assert COMPARE_ACTION in build, f"no {COMPARE_ACTION} action in Build"
    compare, synth = build[COMPARE_ACTION], build["Synth"]
    assert compare["RunOrder"] > synth["RunOrder"], f"{COMPARE_ACTION} does not wait for Synth"
    artifact = [{"Name": synth["OutputArtifacts"][0]["Name"]}]
    assert compare["InputArtifacts"] == artifact, f"{COMPARE_ACTION} does not read only Synth's output"
    namespace = compare.get("Namespace")
    assert namespace, f"{COMPARE_ACTION} has no variables namespace"

    stage = _stage(template, UPDATE_STAGE)
    assert stage.get("BeforeEntry") == {
        "Conditions": [
            {
                "Result": "SKIP",
                "Rules": [
                    {
                        "Name": "PipelineChanged",
                        "RuleTypeId": {
                            "Category": "Rule", "Owner": "AWS", "Provider": "VariableCheck", "Version": "1"
                        },
                        "Configuration": {
                            "Variable": f"#{{{namespace}.{CHANGED_VAR}}}", "Value": "yes", "Operator": "EQ"
                        },
                    }
                ],
            }
        ]
    }, f"{UPDATE_STAGE} is not skipped exactly when the pipeline is unchanged"
    actions = {a["Name"]: a for a in stage["Actions"]}
    expected = {UPDATE_ACTION, *([APPROVE_ACTION] if require_approval else [])}
    assert set(actions) == expected, f"{UPDATE_STAGE} actions are {sorted(actions)}, expected {sorted(expected)}"
    update = actions[UPDATE_ACTION]
    if require_approval:
        approval = actions[APPROVE_ACTION]
        assert approval["ActionTypeId"]["Category"] == "Approval", f"{APPROVE_ACTION} is not an approval"
        assert approval["RunOrder"] < update["RunOrder"], f"{UPDATE_ACTION} does not wait for its approval"
        assert f"#{{{namespace}.{PLAN_SUMMARY_VAR}}}" in str(approval["Configuration"].get("CustomData")), (
            f"{APPROVE_ACTION} does not show what would change"
        )
    assert update["InputArtifacts"] == artifact, f"{UPDATE_ACTION} does not read only the compared files"
    assert json.loads(update["Configuration"].get("EnvironmentVariables", "[]")) == [
        {"name": SHA256_VAR, "type": "PLAINTEXT", "value": f"#{{{namespace}.{SHA256_VAR}}}"}
    ], f"{UPDATE_ACTION} is not given the hash of the compared files, and only that"

    for step, action in ((COMPARE_ACTION, compare), (UPDATE_ACTION, update)):
        props = _project_of(template, step)
        assert projects(template)[action["Configuration"]["ProjectName"]["Ref"]]["Properties"] == props, (
            f"{step} runs a project that is not the construct's"
        )
        variables = props["Environment"].get("EnvironmentVariables", [])
        assert [(v["Name"], v["Value"]) for v in variables] == [("CI", "true")], (
            f"{step} has environment variables besides CI=true"
        )
        spec = _read_buildspec(props) or {}
        assert set(spec) <= {"version", "phases", "env"} and set(spec.get("phases", {})) == {"build"}, (
            f"{step}'s buildspec has more than the construct's build phase"
        )
        assert set(spec.get("env", {})) <= {"exported-variables"}, f"{step}'s buildspec sets variables"
    heads = _ec2_preludes(ec2=False)

    def body(step: str) -> list[str]:
        cmds = _buildspec_commands(_project_of(template, step)) or []
        head = max((h for h in heads if cmds[: len(h)] == h), key=len, default=[])
        return cmds[len(head):]

    cmds = body(COMPARE_ACTION)
    template_file, stack_name = shlex.split(cmds[0])[4:6] if cmds else ("", "")
    assert cmds == compare_commands(template_file, stack_name), (
        f"{COMPARE_ACTION} runs commands other than the construct's"
    )
    cmds = body(UPDATE_ACTION)
    tokens = split_deploy_command(cmds[-1]) if cmds else None
    versions = [m.group(1) for c in cmds if (m := re.search(r" aws-cdk@(\d+\.\d+\.\d+)$", c))]
    assert tokens and len(versions) == 1 and cmds == update_commands(tokens[4], versions[0]), (
        f"{UPDATE_ACTION} runs commands other than the construct's"
    )
    compared, deployed = (re.sub(r"\W", "", t) for t in (template_file.partition(".")[0], tokens[4]))
    assert compared.startswith(deployed), f"{COMPARE_ACTION} compares {template_file}, not {tokens[4]}"

    # the roles Update-pipeline may assume are the ones nothing may assume before an approval
    update_role = _role_of(template, UPDATE_ACTION)
    deploy_roles = [
        _resource_text(r).replace("*", "123456789012")
        for _, st in _role_policy_statements(template, {update_role})
        for r in _as_list(st["Resource"])
        if "-deploy-role-" in _resource_text(r)
    ]
    assert deploy_roles, f"{UPDATE_ACTION} may not assume the CDK deploy role"
    for name in ("Build", "Gates"):
        for action in _stage(template, name)["Actions"]:
            role = _role_of(template, action["Name"])
            assert not _grants(template, role, "sts:AssumeRole", deploy_roles), (
                f"{action['Name']} may assume the CDK deploy role and runs before any approval"
            )


def _assembly_actions(template: Template) -> list[dict]:
    """Actions in the Gates stage that produce an artifact: the build-once assembly step."""
    return [a for a in _stage(template, "Gates")["Actions"] if a.get("OutputArtifacts")]


def assert_gates_present(
    template: Template, gates: Sequence[Gate], plans: Iterable[str] = (),
    briefs: Iterable[str] = (), release_report: bool = False,
) -> None:
    """Exactly these gates (plus at most one assembly step, exactly the Terraform ``plans``
    named, e.g. ``Plan-main``, exactly the approval ``briefs`` named, e.g. ``Brief-main``, and
    ``Judge-release`` with ``release_report``),
    in parallel: every gate that does not read the assembly shares one RunOrder, and so does
    every gate that does. Gates of one ``group`` are one action, which runs each of them."""
    units = pipeline_gates(gates)
    actions = _stage(template, "Gates")["Actions"]
    expected_briefs = set(briefs)
    brief_steps = {a["Name"] for a in actions if a["Name"].startswith("Brief-")}
    assert brief_steps == expected_briefs, (
        f"approval brief steps differ: expected {sorted(expected_briefs)}, found {sorted(brief_steps)}"
    )
    actions = [a for a in actions if a["Name"] not in expected_briefs]
    judges = [a for a in actions if a["Name"] == JUDGE_ACTION]
    assert len(judges) == int(release_report), (
        f"{JUDGE_ACTION} {'is missing' if release_report else 'is there but not declared'}"
    )
    actions = [a for a in actions if a["Name"] != JUDGE_ACTION]
    expected_plans = set(plans)
    producers = _assembly_actions(template)
    plan_steps = {a["Name"] for a in producers if a["Name"] in expected_plans}
    assert plan_steps == expected_plans, (
        f"Terraform plan steps differ: expected {sorted(expected_plans)}, found {sorted(plan_steps)}"
    )
    producers = [a for a in producers if a["Name"] not in expected_plans]
    assert len(producers) <= 1, f"more than one step produces an artifact in Gates: {producers}"
    by_name = {
        a["Name"]: a for a in actions if a not in producers and a["Name"] not in expected_plans
    }
    expected = {f"Gate-{g.name}": g for g in units}
    assert set(by_name) == set(expected), (
        f"gates differ: missing={sorted(set(expected) - set(by_name))} "
        f"extra={sorted(set(by_name) - set(expected))}"
    )
    for reads in (False, True):
        orders = {
            by_name[n]["RunOrder"] for n, g in expected.items() if g.uses_assembly is reads
        }
        assert len(orders) <= 1, "gates should run in parallel"
    for unit in units:
        if unit not in gates:
            ran = step_commands(template, f"Gate-{unit.name}")
            assert ran[-len(unit.commands) :] == unit.commands, (
                f"Gate-{unit.name} does not run exactly the gates of its group"
            )


def assert_deploy_closed(template: Template, deploy_stage: str = "Deploy") -> None:
    """The first execution starts when the pipeline is created, so the deploy stage must be
    closed in the template itself (verified live: it never ran on the creation-time execution)."""
    closed = pipeline(template).get("DisableInboundStageTransitions", [])
    assert [c["StageName"] for c in closed] == [deploy_stage], (
        f"deploy stage {deploy_stage!r} is not closed: {closed}"
    )


def assert_deploy_open(template: Template) -> None:
    assert "DisableInboundStageTransitions" not in pipeline(template), (
        "deploy stage is closed but should be open"
    )


def assert_deploy_ordering(
    template: Template,
    deploy_stage: str = "Deploy",
    deploy_prefix: str = "Deploy-",
    post_prefix: str = "Post-",
    require_approval: bool = True,
) -> None:
    """Approval strictly precedes every other action, deploy strictly precedes post-deploy steps.

    Equal RunOrder means the actions run in parallel: in a wave with no stacks the approval
    and the deploy once shared a RunOrder, i.e. the deploy did not wait for approval. Every
    non-approval action is held to this, not only the ones recognised by name, so an extra
    action cannot slip in beside the approval."""
    actions = _stage(template, deploy_stage)["Actions"]
    approvals = [a for a in actions if a["ActionTypeId"]["Category"] == "Approval"]
    if require_approval:
        assert len(approvals) == 1, (
            f"expected exactly one approval in {deploy_stage!r}, found {len(approvals)}"
        )
        approval = approvals[0]["RunOrder"]
        for a in actions:
            if a in approvals:
                continue
            assert approval < a["RunOrder"], (
                f"{a['Name']} (RunOrder {a['RunOrder']}) does not wait for approval ({approval})"
            )
    else:
        assert not approvals, f"{deploy_stage!r} has an approval but require_approval is False"
    deploys = [
        a
        for a in actions
        if a["Name"].startswith(deploy_prefix)
        or a["ActionTypeId"]["Provider"] == "CloudFormation"
    ]
    assert deploys, f"no deploy action in {deploy_stage!r}"
    posts = [a for a in actions if a["Name"].startswith(post_prefix)]
    for a in posts:
        assert max(d["RunOrder"] for d in deploys) < a["RunOrder"], (
            f"{a['Name']} does not wait for the deploy"
        )


def _project_of(template: Template, step_name: str) -> dict:
    for res in projects(template).values():
        if str(res["Properties"].get("Description", "")).endswith(f"/{step_name}"):
            return res["Properties"]
    raise AssertionError(f"no CodeBuild project for pipeline step {step_name!r}")


def _soak_of(deploy: str) -> tuple[list[str], int, list[str]] | None:
    """A deploy command's soak: the ARNs of its alarms, its minutes, and the other tokens. None if
    it is not the construct's deploy."""
    tokens = split_deploy_command(deploy)
    if tokens is None:
        return None
    arns = [t.partition("=")[2] for t in tokens if t.startswith(f"{ALARMS_FLAG}=")]
    minutes = [int(t.partition("=")[2]) for t in tokens if t.startswith(f"{MINUTES_FLAG}=")]
    rest = [t for t in tokens if not t.startswith((f"{ALARMS_FLAG}=", f"{MINUTES_FLAG}="))]
    return arns, sum(minutes), rest


def _deploy_commands(cmds: list[str], step: str) -> tuple[list[str], str]:
    """The commands before the deploy, and the deploy. With a soak there are two deploys, of which
    one runs: they must be the same but for the soak, and the alarms are read just before."""
    either = split_either(cmds[-1])
    if either is None:
        return cmds[:-1], cmds[-1]
    without, with_soak = (_soak_of(d) for d in either)
    assert without is not None and with_soak is not None, (
        f"{step} does not deploy the assembly snapshot with the pinned CLI: {cmds[-1]!r}"
    )
    assert without[2] == with_soak[2], f"{step} deploys something else with a soak than without"
    assert without[0] == ["none"] and with_soak[0] and with_soak[1] > 0, (
        f"{step} has no soak in the deploy that should have one: {cmds[-1]!r}"
    )
    names = [arn.rsplit(":alarm:", 1)[-1] for arn in with_soak[0]]
    assert cmds[-2] == before_deploy_command(names), (
        f"{step} does not read the alarms it is about to rely on"
    )
    return cmds[:-2], either[1]


def assert_soak(template: Template, deploy_step: DeployStep, name: str) -> None:
    """The deploy waits ``deploy_step.soak.minutes`` with these alarms as CloudFormation's rollback
    triggers, may read them, and the alarm on its own checks goes off when they fail or stop."""
    soak = deploy_step.soak
    step = f"Deploy-{deploy_step.name}"
    cmds = step_commands(template, step)
    if soak is None:
        assert ALARMS_FLAG not in cmds[-1], f"{step} has a soak that is not declared"
        return
    if soak.minutes == 0:
        found = _soak_of(cmds[-1])
        assert found is not None and found[0] == ["none"], f"{step} does not turn the soak off"
        return
    _, deploy = _deploy_commands(cmds, step)
    found = _soak_of(deploy)
    names = soak.alarm_names(name)
    assert found is not None and [a.rsplit(":alarm:", 1)[-1] for a in found[0]] == names, (
        f"{step} does not watch {names}"
    )
    assert found[1] == soak.minutes, f"{step} watches for {found[1]} minutes, not {soak.minutes}"
    reads = [
        s for _, s in _role_policy_statements(template, {_role_of(template, step)})
        if "cloudwatch:DescribeAlarms" in _as_list(s["Action"])
    ]
    assert reads, f"{step} may not read its alarms"
    if soak.checks:
        alarms = [
            a["Properties"] for a in _find_resources(template, "AWS::CloudWatch::Alarm").values()
            if a["Properties"].get("AlarmName") == site_alarm_name(name)
        ]
        assert len(alarms) == 1, f"no alarm {site_alarm_name(name)!r}: every deploy would fail"
        assert alarms[0].get("TreatMissingData") == "breaching", (
            "the site check's alarm ignores a check that does not run"
        )


def assert_release_report(template: Template, deploy_step: DeployStep, name: str) -> None:
    """``Judge-release`` runs only the construct's commands, on the assembly this run built; it may
    read the stacks and alarms it judges and nothing else; and the approver sees what it says.
    That the approval is still there is ``assert_deploy_ordering``'s to check."""
    assert deploy_step.soak is not None
    action = next(a for a in _stage(template, "Gates")["Actions"] if a["Name"] == JUDGE_ACTION)
    (assembly,) = _assembly_actions(template)
    assert action["InputArtifacts"] == [{"Name": assembly["OutputArtifacts"][0]["Name"]}], (
        f"{JUDGE_ACTION} does not read only the assembly"
    )
    assert json.loads(action["Configuration"].get("EnvironmentVariables", "[]")) == [
        {"name": ASSEMBLY_SHA256_VAR, "type": "PLAINTEXT",
         "value": f"#{{{assembly.get('Namespace')}.{ASSEMBLY_SHA256_VAR}}}"}
    ], f"{JUDGE_ACTION} is not given the hash of this run's assembly, and only that"
    cmds = step_commands(template, JUDGE_ACTION)
    expected = judge_commands(deploy_step.stacks, deploy_step.soak.alarm_names(name))
    head = cmds[: len(cmds) - len(expected)]
    assert cmds[len(head):] == expected and head in _ec2_preludes(ec2=False), (
        f"{JUDGE_ACTION} runs commands other than the construct's"
    )
    spec = _step_buildspec(template, JUDGE_ACTION)
    assert set(spec["phases"]) == {"build"} and set(spec) <= {"version", "phases", "env"}, (
        f"{JUDGE_ACTION}'s buildspec has more than the construct's build phase"
    )
    assert set(spec.get("env", {}).get("exported-variables", [])) == {VERDICT_VAR, PLAN_SUMMARY_VAR}
    reads = {"cloudformation:DescribeStacks", "cloudformation:GetTemplate", "cloudwatch:DescribeAlarms"}
    for _, statement in _role_policy_statements(template, {_role_of(template, JUDGE_ACTION)}):
        actions = set(_as_list(statement["Action"]))
        if any(a.startswith(("cloudformation:", "cloudwatch:")) for a in actions):
            assert actions <= reads and "*" not in _as_list(statement["Resource"]), (
                f"{JUDGE_ACTION} may do more than read its stacks and alarms: {sorted(actions)}"
            )
        else:
            # What CDK Pipelines gives every step: its logs, reports and the run's files.
            assert all(a.startswith(("logs:", "codebuild:", "s3:")) for a in actions), (
                f"{JUDGE_ACTION} may do more than report: {sorted(actions)}"
            )
    approvals = [a for a in _stage(template, "Deploy")["Actions"] if a["ActionTypeId"]["Category"] == "Approval"]
    for approval in approvals:
        assert f"#{{{action['Namespace']}.{PLAN_SUMMARY_VAR}}}" in str(approval["Configuration"].get("CustomData")), (
            f"{approval['Name']} does not show the release report"
        )


def _assert_construct_deploy(template: Template, action: dict) -> None:
    """The deploy action runs exactly: snapshot the assembly, install the pinned CLI, deploy the
    snapshot with that CLI by absolute path from an empty directory, after checking it against the
    hash the assembly step recorded. Nothing else: no other buildspec key, phase or phase setting,
    no environment beyond CI=true and that hash, the Node Lambda image with a Lambda size or the
    pinned EC2 image with an EC2 size."""
    step = action["Name"]
    (producer,) = _assembly_actions(template)
    sha = [
        {"name": ASSEMBLY_SHA256_VAR, "type": "PLAINTEXT",
         "value": f"#{{{producer.get('Namespace')}.{ASSEMBLY_SHA256_VAR}}}"}
    ]
    assert json.loads(action.get("Configuration", {}).get("EnvironmentVariables", "[]")) == sha, (
        f"{step} does not get exactly one action-level variable, the assembly's hash"
    )
    built = _step_buildspec(template, producer["Name"])
    sealed = seal_commands(built["artifacts"]["base-directory"])
    assert built["phases"]["build"]["commands"][-len(sealed):] == sealed, (
        f"{producer['Name']} does not end by recording the hash of what it built"
    )
    props = _project_of(template, step)
    env = props["Environment"]
    on_ec2 = env["Type"] in ("LINUX_CONTAINER", "ARM_CONTAINER")
    ec2_arch = Arch.ARM64 if env["Type"] == "ARM_CONTAINER" else Arch.X86_64
    if on_ec2:
        image = EC2_ARM_IMAGE if ec2_arch is Arch.ARM64 else EC2_IMAGE
        assert env["Image"] == image.image_id and env["ComputeType"].startswith("BUILD_GENERAL1_"), (
            f"{step} is on EC2 but not on the pinned EC2 image and an EC2 size: {env}"
        )
    else:
        assert env["Type"] in _LAMBDA_TYPES and env["ComputeType"].startswith("BUILD_LAMBDA_"), (
            f"{step} is neither on Lambda nor on EC2: {env['Type']}"
        )
        assert env["Image"] in {Runtime.NODE.lambda_image(a).image_id for a in Arch}, (
            f"{step} on Lambda does not run on the Node Lambda image: {env['Image']}"
        )
    variables = {
        (v["Name"], v.get("Type", "PLAINTEXT"), v.get("Value"))
        for v in env.get("EnvironmentVariables", [])
    }
    assert variables == {("CI", "PLAINTEXT", "true")}, (
        f"{step} has environment variables besides a plaintext CI=true: {variables}"
    )
    spec = _read_buildspec(props)
    assert spec is not None, f"{step}: cannot read its buildspec"
    assert set(spec) <= {"version", "phases"}, f"{step} buildspec has extra keys: {sorted(spec)}"
    assert set(spec.get("phases", {})) == {"build"}, (
        f"{step} has phases besides build: {sorted(spec.get('phases', {}))}"
    )
    assert set(spec["phases"]["build"]) == {"commands"}, (
        f"{step} build phase has settings besides commands: {sorted(spec['phases']['build'])}"
    )
    cmds = spec["phases"]["build"]["commands"]
    before, deploy = _deploy_commands(cmds, step)
    versions = [
        m.group(1)
        for c in cmds
        if (m := re.fullmatch(r"npm install -g --prefix \S+ aws-cdk@(\d+\.\d+\.\d+)", c))
    ]
    assert len(versions) == 1, f"{step} does not install a pinned CDK CLI version exactly once"
    node: list[str] = []
    if on_ec2:  # the pinned Node tarball runs the CLI, not the image's Node
        heads = [node_tarball_prelude(v, ec2_arch) for v in NODE_LINUX_X64_SHA256]
        node = next((h for h in heads if cmds[: len(h)] == h), [])
        assert node, f"{step} on EC2 does not install the pinned, hash-checked Node first"
    expected_head = [*node, *snapshot_commands("."), check_command(SNAPSHOT_DIR),
                     *cdk_cli_install(versions[0])]
    assert before == expected_head, (
        f"{step} runs commands besides the snapshot, the CLI install and the deploy: {before}"
    )
    tokens = split_deploy_command(deploy)
    assert tokens is not None, (
        f"{step} does not deploy the assembly snapshot with the pinned CLI: {deploy!r}"
    )
    assert not any(owns_deploy_flag(t) for t in tokens[4:]), (
        f"{step} deploy overrides --app, --build or --output: {deploy!r}"
    )


def assert_builds_once(
    template: Template, gates: Sequence[Gate], deploy_stage: str = "Deploy"
) -> None:
    """The templates the gates inspect are the templates that are deployed.

    ``deploy_step`` pipelines: one assembly step in Gates; every gate with
    ``uses_assembly=True`` read its artifact and name the directory it is linked at in their
    commands; the
    deploy action reads only that artifact and runs exactly the construct's snapshot, pinned CLI
    install and deploy; any ``PreDeploy-`` action runs before it and never uses the CDK CLI.
    ``application_stage`` pipelines: those gates read the Synth output, which is what the
    stage's CloudFormation actions deploy."""
    gates = pipeline_gates(gates)
    actions = {a["Name"]: a for a in _stage(template, "Gates")["Actions"]}
    producers = _assembly_actions(template)
    deploy_actions = _stage(template, deploy_stage)["Actions"]
    cfn = [a for a in deploy_actions if a["ActionTypeId"]["Provider"] == "CloudFormation"]

    if cfn:
        assert not producers, "a stage-deployed pipeline must not build a second assembly"
        deployed = {i["Name"] for a in cfn for i in a.get("InputArtifacts", [])}
        assert len(deployed) == 1, f"stage deploys from {sorted(deployed)}, expected one assembly"
        artifact = deployed.pop()
    else:
        assert len(producers) == 1, (
            "no assembly step in Gates: the deploy would synthesize its own templates"
        )
        artifact = producers[0]["OutputArtifacts"][0]["Name"]
        (deploy,) = [a for a in deploy_actions if a["Name"].startswith("Deploy-")]
        reads = [i["Name"] for i in deploy.get("InputArtifacts", [])]
        assert artifact in reads, f"{deploy['Name']} does not read the assembly {artifact!r}"
        assert reads == [artifact], (
            f"{deploy['Name']} reads {reads}: the deploy must read the assembly and nothing else"
        )
        _assert_construct_deploy(template, deploy)
        for a in deploy_actions:
            if a["Name"].startswith("PreDeploy-"):
                assert a["RunOrder"] < deploy["RunOrder"], f"{a['Name']} does not finish before the deploy"
                for cmd in step_commands(template, a["Name"]):
                    assert not mentions_cdk_cli(cmd), f"{a['Name']} uses the CDK CLI: {cmd!r}"
        for g in gates:
            if g.uses_assembly:
                assert actions[f"Gate-{g.name}"]["RunOrder"] > producers[0]["RunOrder"], (
                    f"Gate-{g.name} does not wait for the assembly"
                )

    for g in gates:
        reads = {i["Name"] for i in actions[f"Gate-{g.name}"].get("InputArtifacts", [])}
        if g.uses_assembly:
            assert artifact in reads, f"Gate-{g.name} does not read the deployed assembly {artifact!r}"
            mount = step_mounts(template, f"Gate-{g.name}").get(artifact)
            assert mount, f"Gate-{g.name} does not link the assembly into its directory"
            assert any(names_path(cmd, mount) for cmd in g.commands), (
                f"Gate-{g.name} never refers to {mount!r}, where the assembly is linked: it may "
                "be reading some other directory"
            )


def _role_of(template: Template, step: str) -> str:
    return _project_of(template, step)["ServiceRole"]["Fn::GetAtt"][0]


_PSEUDO = ("AWS::Partition", "AWS::Region", "AWS::AccountId", "AWS::URLSuffix")


class _Ctx:
    """What the IAM matcher knows about the template: its buckets (whose Ref/GetAtt stay
    placeholders) and its parameters (replaced by their default, or ``*`` without one)."""

    def __init__(self, template: Template) -> None:
        doc = _template_json(template)
        secrets = _find_resources(template, "AWS::SecretsManager::Secret")
        self.distinct = frozenset(_find_resources(template, "AWS::S3::Bucket")) | frozenset(secrets)
        # a secret given a literal Name is known by its ARN: name plus a 6-character suffix
        self.secret_arns = {
            lid: f"arn:*:secretsmanager:*:*:secret:{name}-??????"
            for lid, r in secrets.items()
            if isinstance(name := (r.get("Properties") or {}).get("Name"), str)
        }
        # a parameter is its default; without one, or when it names an SSM path (the value is
        # read at deploy time), it is unknown
        self.params = {
            k: (v.get("Default")
                if isinstance(v, dict) and isinstance(v.get("Default"), str)
                and not str(v.get("Type", "")).startswith("AWS::SSM::")
                else None)
            for k, v in doc.get("Parameters", {}).items()
        }


#: What an unreadable value renders as when the question is "does this surely cover the
#: resource?" (a Deny, a NotResource): it matches nothing, so the unknown never excuses.
_NOTHING = "\x00"


def _sub_text(body: str, variables: dict, ctx: _Ctx, unknown: str = "*") -> str:
    def one(m: re.Match) -> str:
        name = m.group(1)
        if name.startswith("!"):
            return "${" + name[1:] + "}"
        if name in variables:
            return _resource_text(variables[name], ctx, unknown)
        lid, _, attr = name.partition(".")
        if lid in ctx.secret_arns and attr in ("", "Id"):
            return ctx.secret_arns[lid]
        if lid in ctx.distinct:
            return f"<{lid}.{attr}>" if attr else f"<{lid}>"
        if not attr and lid in ctx.params:
            # a default can be overridden at deploy time: never trust it to exclude anything
            return ctx.params[lid] if ctx.params[lid] is not None and unknown == "*" else unknown
        if lid.startswith("AWS::") and unknown == "*":
            return "*"
        return unknown

    return re.sub(r"\$\{([^}]*)\}", one, body)


def _resource_text(resource, ctx: _Ctx | None = None, unknown: str = "*") -> str:
    """An IAM resource as a pattern. A Ref/GetAtt of a known bucket and an ``Fn::ImportValue``
    (another stack's export, never this stack's state bucket) stay ``<...>`` placeholders that
    match only themselves; a template parameter becomes its default (``*`` without one);
    ``Fn::Join`` and ``Fn::Sub`` are rendered; pseudo parameters and any other intrinsic become
    ``unknown`` (``*`` by default), so an unrecognised construction fails closed: it counts as a
    match for an Allow, and with ``unknown=_NOTHING`` as no match for a Deny or NotResource."""
    ctx = ctx or _EMPTY_CTX
    if isinstance(resource, str):
        return resource
    if isinstance(resource, dict) and len(resource) == 1:
        if "Fn::Join" in resource:
            sep, parts = resource["Fn::Join"]
            if isinstance(sep, str) and isinstance(parts, list):
                return sep.join(_resource_text(p, ctx, unknown) for p in parts)
        if "Fn::Sub" in resource:
            sub = resource["Fn::Sub"]
            if isinstance(sub, str):
                return _sub_text(sub, {}, ctx, unknown)
            if isinstance(sub, list) and len(sub) == 2 and isinstance(sub[0], str) and isinstance(sub[1], dict):
                return _sub_text(sub[0], sub[1], ctx, unknown)
        if "Ref" in resource and resource["Ref"] in ctx.secret_arns:
            return ctx.secret_arns[resource["Ref"]]
        if "Fn::GetAtt" in resource and resource["Fn::GetAtt"][0] in ctx.secret_arns:
            # the secret's Id is its ARN, like its Ref
            return ctx.secret_arns[resource["Fn::GetAtt"][0]]
        if "Fn::GetAtt" in resource and resource["Fn::GetAtt"][0] in ctx.distinct:
            return "<" + ".".join(resource["Fn::GetAtt"]) + ">"
        if "Ref" in resource and resource["Ref"] in ctx.distinct:
            return "<" + resource["Ref"] + ">"
        if "Ref" in resource and resource["Ref"] in ctx.params:
            value = ctx.params[resource["Ref"]]
            return value if value is not None and unknown == "*" else unknown
        if "Ref" in resource and str(resource["Ref"]).startswith("AWS::") and unknown == "*":
            return "*"
        if "Fn::ImportValue" in resource:
            return "<import:" + json.dumps(resource["Fn::ImportValue"], sort_keys=True) + ">"
    return unknown


class _EmptyCtx(_Ctx):
    def __init__(self) -> None:
        self.distinct, self.params, self.secret_arns = frozenset(), {}, {}


_EMPTY_CTX = _EmptyCtx()


#: In a target form: any run of characters within one ARN segment (no ":" or "/"), and one
#: digit (a slot of the 12-digit account number).
_SEG = "\x01"
_DIGIT = "\x02"


def _globs_meet(a: str, b: str) -> bool:
    """Whether some string matches both patterns: ``*`` any run, ``?`` one character, and
    ``_SEG`` any run without ":" or "/" (IAM patterns use the first two; target forms all three)."""

    def can(tok: str, c: str) -> bool:  # whether a non-star token can produce character c
        return tok in ("?", c) or (tok == _DIGIT and c.isdigit())

    seen: set[tuple[int, int]] = set()
    stack = [(0, 0)]
    while stack:
        i, j = stack.pop()
        if (i, j) in seen:
            continue
        seen.add((i, j))
        if i == len(a) and j == len(b):
            return True
        sa = i < len(a) and a[i] in ("*", _SEG)
        sb = j < len(b) and b[j] in ("*", _SEG)
        if sa:
            stack.append((i + 1, j))  # a's run ends
        if sb:
            stack.append((i, j + 1))  # b's run ends
        if i == len(a) or j == len(b):
            continue
        # produce one character both sides accept
        lits = [t for t in (a[i], b[j]) if t not in ("*", _SEG, "?", _DIGIT)]
        c = lits[0] if lits else ("0" if _DIGIT in (a[i], b[j]) else "x")
        ok_a = (a[i] == "*") or (a[i] == _SEG and c not in ":/") or can(a[i], c)
        ok_b = (b[j] == "*") or (b[j] == _SEG and c not in ":/") or can(b[j], c)
        if ok_a and ok_b:
            stack.append((i if sa else i + 1, j if sb else j + 1))
    return False


def _covers(pattern: str, forms: list[str]) -> bool:
    """Whether ``pattern`` surely matches the resource (any of its forms, read literally)."""
    return any(fnmatch.fnmatchcase(f, pattern) for f in forms)


def _matches_action(action: str, values) -> bool:
    # an intrinsic in place of an action name is unknown: it may be anything
    return any(not isinstance(v, str) or fnmatch.fnmatchcase(action, v.lower()) for v in _as_list(values))


def _statement_allows(stmt, action: str, forms: list[str], ctx: _Ctx) -> bool:
    """Whether one statement allows ``action`` on the resource with these ``forms``, as IAM
    would: actions case-insensitive, wildcards, NotAction/NotResource honoured. Conditions are
    ignored (they may hold). Anything unreadable (an ``Fn::If``, a non-string effect) allows."""
    if not isinstance(stmt, dict) or any(k.startswith("Fn::") for k in stmt):
        return True
    effect = stmt.get("Effect", "Allow")
    if effect == "Deny":
        return False
    if effect != "Allow" and isinstance(effect, str):
        return False
    a = action.lower()
    if "NotAction" in stmt:
        if _matches_action(a, stmt["NotAction"]) and all(isinstance(v, str) for v in _as_list(stmt["NotAction"])):
            return False
    elif not _matches_action(a, stmt.get("Action", [])):
        return False
    if "NotResource" in stmt:
        # excluded only if an exclusion surely covers the resource
        return not any(_covers(_resource_text(r, ctx, _NOTHING), forms) for r in _as_list(stmt["NotResource"])
                       if isinstance(r, str | dict))
    return any(_globs_meet(f, _resource_text(r, ctx)) for r in _as_list(stmt.get("Resource", [])) for f in forms)


def _statement_denies(stmt, action: str, forms: list[str], ctx: _Ctx) -> bool:
    """Whether an unconditional Deny surely covers ``action`` on the resource."""
    if not isinstance(stmt, dict) or stmt.get("Effect") != "Deny" or stmt.get("Condition"):
        return False
    if "NotAction" in stmt or "NotResource" in stmt:
        return False
    actions = _as_list(stmt.get("Action", []))
    if not all(isinstance(v, str) for v in actions) or not _matches_action(action.lower(), actions):
        return False
    return any(isinstance(r, str | dict) and _covers(_resource_text(r, ctx, _NOTHING), forms)
               for r in _as_list(stmt.get("Resource", [])))


def _allows(stmts: list, action: str, resources: list[list[str]], ctx: _Ctx) -> bool:
    """Whether these statements allow ``action`` on any of ``resources`` (each a list of forms
    of one real resource) and no unconditional Deny among them takes it back."""
    return any(
        any(_statement_allows(s, action, forms, ctx) for s in stmts)
        and not any(_statement_denies(s, action, forms, ctx) for s in stmts)
        for forms in resources
    )


def _resources(targets) -> list[list[str]]:
    if isinstance(targets, str):
        return [[targets]]
    return [[t] if isinstance(t, str) else list(t) for t in targets]


def _grants(template: Template, role: str, action: str, targets) -> bool:
    """Whether a construct role (strict: no managed policies, no NotAction/NotResource) is
    allowed ``action`` on any of ``targets`` (a resource, or a list of resources each given as a
    list of its forms)."""
    stmts = [st for _, st in _role_policy_statements(template, {role})]
    return _allows(stmts, action, _resources(targets), _Ctx(template))


#: A managed policy ARN from outside the template (any partition and account, any path).
_MANAGED_ARN = re.compile(r"arn:[^:/]+:iam::[^:/]*:policy/[^*]+")

_PRINCIPALS = {"Roles": ("AWS::IAM::Role", "RoleName"), "Users": ("AWS::IAM::User", "UserName"),
               "Groups": ("AWS::IAM::Group", "GroupName")}
_SINGLE = {"AWS::IAM::RolePolicy": ("Roles", "RoleName"), "AWS::IAM::UserPolicy": ("Users", "UserName"),
           "AWS::IAM::GroupPolicy": ("Groups", "GroupName")}


def _doc_statements(doc) -> list:
    """A policy document's statements; an unreadable document is one unknown statement."""
    if not isinstance(doc, dict):
        return [None]
    stmts = doc.get("Statement")
    return [None] if stmts is None or not isinstance(stmts, dict | list) else _as_list(stmts)


def _allows_only(stmts: list) -> list:
    return [st for st in stmts if not (isinstance(st, dict) and st.get("Effect") == "Deny")]


def _policy_principals(template: Template) -> list[tuple[str, list]]:
    """(principal, statements) for every principal any policy in the template reaches. A
    principal is a role, user or group of the template, or - when a policy's attachment cannot
    be tied to one (a literal name from elsewhere, an intrinsic) - the policy itself."""
    by_name: dict[tuple[str, str], str] = {}
    found: dict[str, list] = {}
    for kind, (cfn, name_prop) in _PRINCIPALS.items():
        for pid, res in _find_resources(template, cfn).items():
            props = res.get("Properties", {}) or {}
            found[pid] = []
            if isinstance(props.get(name_prop), str):
                by_name[(kind, props[name_prop])] = pid
            for inline in _as_list(props.get("Policies", [])):
                found[pid] += _doc_statements(inline.get("PolicyDocument") if isinstance(inline, dict) else None)

    def targets(kind: str, ref) -> list[str] | None:
        """The principals an attachment names, or None if it cannot be resolved."""
        if isinstance(ref, str):
            return [by_name[(kind, ref)]] if (kind, ref) in by_name else None
        if isinstance(ref, dict) and set(ref) == {"Ref"} and ref["Ref"] in found:
            return [ref["Ref"]]
        if isinstance(ref, dict) and set(ref) == {"Fn::Sub"} and isinstance(ref["Fn::Sub"], str):
            m = re.fullmatch(r"\$\{([A-Za-z0-9]+)\}", ref["Fn::Sub"])
            if m and m.group(1) in found:
                return [m.group(1)]
        return None

    def attach(lid: str, kind: str, refs, stmts: list) -> None:
        for ref in _as_list(refs):
            hit = targets(kind, ref)
            if hit is None:
                found.setdefault(lid, []).extend(stmts)  # reaches someone we cannot name
            else:
                for pid in hit:
                    found[pid].extend(stmts)

    managed: dict[str, list] = {}
    managed_names: dict[str, str] = {}  # template managed policy -> its name, as a pattern
    for cfn in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy"):
        for lid, res in _find_resources(template, cfn).items():
            props = res.get("Properties", {}) or {}
            stmts = _doc_statements(props.get("PolicyDocument"))
            if cfn == "AWS::IAM::ManagedPolicy":
                managed[lid] = stmts
                if "ManagedPolicyName" in props:
                    managed_names[lid] = _resource_text(props["ManagedPolicyName"])
            for kind in _PRINCIPALS:
                if kind in props:
                    attach(lid, kind, props[kind], stmts)
    for cfn, (kind, name_prop) in _SINGLE.items():
        for lid, res in _find_resources(template, cfn).items():
            props = res.get("Properties", {}) or {}
            attach(lid, kind, props.get(name_prop), _doc_statements(props.get("PolicyDocument")))
    # managed policies a principal lists: Ref, GetAtt PolicyArn or Sub of a template policy;
    # any other intrinsic may be any of them; a literal ARN is from elsewhere and unreadable
    for kind, (cfn, _) in _PRINCIPALS.items():
        for pid, res in _find_resources(template, cfn).items():
            for arn in _as_list((res.get("Properties", {}) or {}).get("ManagedPolicyArns", [])):
                mid = None
                if isinstance(arn, dict) and set(arn) == {"Ref"}:
                    mid = arn["Ref"]
                elif isinstance(arn, dict) and set(arn) == {"Fn::GetAtt"}:
                    mid = arn["Fn::GetAtt"][0]
                elif isinstance(arn, dict) and set(arn) == {"Fn::Sub"} and isinstance(arn["Fn::Sub"], str):
                    m = re.fullmatch(r"\$\{([A-Za-z0-9]+)(?:\.PolicyArn)?\}", arn["Fn::Sub"])
                    mid = m.group(1) if m else None
                if mid in managed:
                    found[pid].extend(managed[mid])
                    continue
                # A policy ARN, literal or built the way CDK writes AWS-managed ones
                # (Join/Sub with the partition), is from outside the template: unreadable.
                text = _resource_text(arn)
                if _MANAGED_ARN.fullmatch(text):
                    # By ARN: AWS-managed (account "aws") or external, and unread - unless it
                    # may name one of this template's policies, whose Allows then count (never
                    # its Denies: the ARN may be another account's policy of the same name).
                    name, account = text.rsplit("/", 1)[-1], text.split(":")[4]
                    if account != "aws":
                        for mid, pattern in managed_names.items():
                            if _globs_meet(pattern, name):
                                found[pid].extend(_allows_only(managed[mid]))
                    continue
                if isinstance(arn, dict) and set(arn) == {"Fn::ImportValue"}:
                    continue  # another stack's policy: external and unread, like an ARN
                # Anything else may be any template managed policy: take their Allows (never
                # their Denies, which may not apply), or an unknown statement if there are none.
                for stmts in managed.values():
                    found[pid].extend(_allows_only(stmts))
                if not managed:
                    found[pid].append(None)
    return sorted(found.items())


def _principals_granting(template: Template, action: str, targets) -> list[str]:
    """Every principal (see ``_policy_principals``) allowed ``action`` on any of ``targets``,
    read leniently: whatever the template's IAM resources attach. Managed policies named by a
    literal ARN (AWS-managed or from another stack) cannot be read and are not counted."""
    ctx, resources = _Ctx(template), _resources(targets)
    return [pid for pid, stmts in _policy_principals(template) if _allows(stmts, action, resources, ctx)]


def _state_targets(bucket_lid: str, props: dict, key: str | None) -> list[str]:
    """The forms of the state bucket (or an object in it): its GetAtt and Ref placeholders and
    its house name with the account and region left open, so neither a GetAtt/Ref-built nor a
    hand-written ARN in any partition, account or region escapes the match."""
    prefix = props.get("BucketNamePrefix", "state")
    bases = [
        f"<{bucket_lid}.Arn>",
        f"arn:{_SEG}:s3:::<{bucket_lid}>",
        f"arn:{_SEG}:s3:::{prefix}-{_DIGIT * 12}-{_SEG}-an",
    ]
    return [b if key is None else f"{b}/{key}" for b in bases]


def _tf_bucket(template: Template, name: str | None, suffix: str, what: str) -> tuple[str, dict]:
    """The construct's ``{repo}<suffix>`` bucket (lowercase, dots as hyphens), or with no name the
    one ``*<suffix>`` bucket."""
    want = artifact_bucket_purpose(name).removesuffix("-pipeline") + suffix if name else None
    found = [
        (lid, r)
        for lid, r in _find_resources(template, "AWS::S3::Bucket").items()
        if (
            (r.get("Properties") or {}).get("BucketNamePrefix") == want
            if name
            else str((r.get("Properties") or {}).get("BucketNamePrefix", "")).endswith(suffix)
        )
    ]
    assert len(found) == 1, f"expected one {what} ({want or '*' + suffix}), found {len(found)}"
    return found[0]


def _state_bucket(template: Template, name: str | None) -> tuple[str, dict]:
    """The state bucket: the construct's ``{repo}-tfstate`` prefix."""
    return _tf_bucket(template, name, "-tfstate", "Terraform state bucket")


def _plan_bucket(template: Template, name: str | None) -> tuple[str, dict]:
    """The saved-plan bucket: the construct's ``{repo}-tfplan`` prefix."""
    return _tf_bucket(template, name, "-tfplan", "Terraform plan bucket")


def _assert_private_bucket(template: Template, lid: str, res: dict, what: str) -> None:
    """Retained, account-regional, encrypted, all public access blocked, and a bucket policy
    (or access point) that only denies, including a TLS-only deny on the bucket itself."""
    props = res.get("Properties", {})
    assert res.get("DeletionPolicy") == "Retain", f"{what} is not retained"
    assert res.get("UpdateReplacePolicy") == "Retain", f"{what} is not retained on replacement"
    assert props.get("BucketNamespace") == "account-regional", f"{what} is not account-regional"
    assert props.get("BucketEncryption"), f"{what} is not encrypted"
    block = props.get("PublicAccessBlockConfiguration", {})
    for flag in ("BlockPublicAcls", "BlockPublicPolicy", "IgnorePublicAcls", "RestrictPublicBuckets"):
        assert block.get(flag) in (True, "true"), f"{what} does not set {flag}"
    others = {k for k in _find_resources(template, "AWS::S3::Bucket") if k != lid}
    ctx = _Ctx(template)
    tls_deny = False
    for pol in _find_resources(template, "AWS::S3::BucketPolicy").values():
        pp = pol.get("Properties", {})
        bucket = pp.get("Bucket")
        if isinstance(bucket, dict) and bucket.get("Ref") in others:
            continue  # another bucket's policy
        if isinstance(bucket, str) and not bucket.startswith(str(props.get("BucketNamePrefix"))):
            continue  # an existing bucket named outright, which cannot be this bucket
        # This bucket's, or one we cannot tie to a bucket: it may only deny.
        ours = bucket == {"Ref": lid}
        for st in _as_list(pp.get("PolicyDocument", {}).get("Statement", [])):
            assert st.get("Effect") == "Deny", f"a policy that may apply to the {what} allows: {st}"
            # only an exact deny of every action without TLS, on the bucket's own policy
            covered = {_resource_text(r, ctx) for r in _as_list(st.get("Resource", []))}
            tls_deny |= ours and (
                st.get("Condition") in ({"Bool": {"aws:SecureTransport": "false"}},
                                        {"Bool": {"aws:SecureTransport": False}})
                and _as_list(st.get("Action")) in (["s3:*"], ["*"])
                and st.get("Principal") in ({"AWS": "*"}, "*")
                # the bucket and every object in it
                and ("*" in covered or {f"<{lid}.Arn>", f"<{lid}.Arn>/*"} <= covered)
            )
    assert tls_deny, f"{what} has no TLS-only deny policy"
    # An access point is a second door with its own policy: none may allow anything.
    for ap_lid, ap in _find_resources(template, "AWS::S3::AccessPoint").items():
        app = ap.get("Properties") or {}
        target = app.get("Bucket")
        if isinstance(target, dict) and target.get("Ref") in others:
            continue
        if isinstance(target, str) and not target.startswith(str(props.get("BucketNamePrefix"))):
            continue
        for st in _doc_statements(app.get("Policy", {"Statement": []})):
            assert isinstance(st, dict) and st.get("Effect") == "Deny", (
                f"access point {ap_lid} may open the {what}: {st}"
            )


def assert_state_bucket(template: Template, name: str) -> None:
    """The state bucket: house name in the account-regional namespace, versioned, encrypted,
    retained, private, state never expired, and a bucket policy that only denies."""
    lid, res = _state_bucket(template, name)
    props = res.get("Properties", {})
    _assert_private_bucket(template, lid, res, "state bucket")
    assert props.get("VersioningConfiguration", {}).get("Status") == "Enabled", "state bucket is not versioned"
    for rule in props.get("LifecycleConfiguration", {}).get("Rules", []):
        assert "ExpirationInDays" not in rule and "ExpirationDate" not in rule, (
            "a lifecycle rule expires current state"
        )
        for days in (
            rule.get("NoncurrentVersionExpiration", {}).get("NoncurrentDays"),
            rule.get("NoncurrentVersionExpirationInDays"),  # the legacy spelling
        ):
            assert days is None or int(days) >= 30, (
                f"old state versions expire after {days} days; keep at least 30 for recovery"
            )


def assert_plan_bucket(template: Template, name: str) -> None:
    """The saved-plan bucket: private like the state bucket, and saved plans expire (they hold
    sensitive values in clear text and are useless once no approval can wait for them)."""
    lid, res = _plan_bucket(template, name)
    _assert_private_bucket(template, lid, res, "plan bucket")
    rules = res.get("Properties", {}).get("LifecycleConfiguration", {}).get("Rules", [])
    expiring = [
        r for r in rules
        if r.get("Status", "Enabled") == "Enabled" and r.get("ExpirationInDays")
        and not r.get("Prefix") and not r.get("TagFilters") and not r.get("ObjectSizeGreaterThan")
    ]
    assert expiring, "saved plans never expire: add a lifecycle rule on the whole plan bucket"


def _env_of(template: Template, step: str) -> dict:
    env = _project_of(template, step)["Environment"].get("EnvironmentVariables", [])
    return {v["Name"]: (v.get("Type", "PLAINTEXT"), v.get("Value")) for v in env}


def _step_of_role(template: Template, role: str) -> str:
    for res in projects(template).values():
        if res["Properties"].get("ServiceRole", {}).get("Fn::GetAtt", [None])[0] == role:
            return _project_step_name(res["Properties"]) or role
    return role


def assert_applies_plan(
    template: Template,
    root: TerraformRoot,
    repo_name: str | None = None,
    roots: Sequence[TerraformRoot] | None = None,
    drift: bool = False,
) -> None:
    """Plan once, check that plan, apply exactly that plan.

    ``Plan-<name>`` (EC2, or Lambda with ``plan_ec2=None``) produces the plan artifact. ``Gate-tf-plan-check-<name>`` and the
    construct-only ``Deploy-<name>`` read that artifact and nothing else, after the plan. Plan,
    plan check and deploy run exactly the construct's command lists; Plan and Deploy see only the
    root's env plus the state bucket. Only the deploy role may write or delete the state; the plan
    role may read it and hold its lock; the plan-check role cannot reach the state bucket at all.

    Other principals are read leniently (see ``_policy_principals``); managed policies attached
    by a literal ARN (e.g. AWS-managed ``AdministratorAccess``) cannot be read and are not counted.

    The saved plan and its JSON carry the prior state and any sensitive values in clear text, so
    they are not in the plan artifact (the artifact bucket is readable by every step): Plan writes
    them to the plan bucket under ``<name>/<sha256>/``, and only this root's plan check and Deploy
    may read them there, by the hash Plan exported.
    """
    gates = {a["Name"]: a for a in _stage(template, "Gates")["Actions"]}
    plan_name, check_name, deploy_name = (
        f"Plan-{root.name}", f"Gate-tf-plan-check-{root.name}", f"Deploy-{root.name}"
    )
    assert plan_name in gates, f"no {plan_name} action in Gates"
    outs = gates[plan_name].get("OutputArtifacts") or []
    assert len(outs) == 1, f"{plan_name} produces no artifact"
    artifact = outs[0]["Name"]
    assert check_name in gates, f"no {check_name} action in Gates"
    check = gates[check_name]
    assert [i["Name"] for i in check.get("InputArtifacts", [])] == [artifact], (
        f"{check_name} does not read exactly the plan artifact"
    )
    assert check["RunOrder"] > gates[plan_name]["RunOrder"], f"{check_name} does not wait for the plan"

    source_artifact = _stage(template, "Source")["Actions"][0]["OutputArtifacts"][0]["Name"]
    plan_reads = [i["Name"] for i in gates[plan_name].get("InputArtifacts", [])]
    assert plan_reads == [source_artifact], f"{plan_name} reads {plan_reads}, not the source checkout"

    deploys = {a["Name"]: a for a in _stage(template, "Deploy")["Actions"]}
    assert deploy_name in deploys, f"no {deploy_name} action in Deploy"
    assert not gates[plan_name].get("Configuration", {}).get("EnvironmentVariables"), (
        f"{plan_name} sets action-level environment variables"
    )
    # Deploy's one action-level variable is the hash Plan exported in this execution: it
    # applies no file but that one. Plan's namespace is what the approval names too.
    namespace = gates[plan_name].get("Namespace")
    assert namespace, f"{plan_name} exports no variables: Deploy cannot check the approved plan"
    # The plan check's one action-level variable is that same hash: the JSON it fetches.
    check_vars = check.get("Configuration", {}).get("EnvironmentVariables")
    expected_check = [{"name": CHECK_PLAN_ENV, "type": "PLAINTEXT",
                       "value": f"#{{{namespace}.{PLAN_SHA256_VAR}}}"}]
    assert isinstance(check_vars, str) and json.loads(check_vars) == expected_check, (
        f"{check_name} must get exactly {CHECK_PLAN_ENV} from {plan_name}'s {PLAN_SHA256_VAR}: "
        f"{check_vars}"
    )
    deploy_vars = deploys[deploy_name].get("Configuration", {}).get("EnvironmentVariables")
    expected_vars = [{"name": APPROVED_PLAN_ENV, "type": "PLAINTEXT",
                      "value": f"#{{{namespace}.{PLAN_SHA256_VAR}}}"}]
    assert isinstance(deploy_vars, str) and json.loads(deploy_vars) == expected_vars, (
        f"{deploy_name} must get exactly {APPROVED_PLAN_ENV} from {plan_name}'s {PLAN_SHA256_VAR}: "
        f"{deploy_vars}"
    )
    approvals = [a for a in deploys.values() if a["ActionTypeId"]["Category"] == "Approval"]
    for approval in approvals:
        summary = f"#{{{namespace}.{PLAN_SUMMARY_VAR}}}"
        assert summary in json.dumps(approval.get("Configuration", {}).get("CustomData", "")), (
            f"{approval['Name']} does not show {plan_name}'s summary to the approver"
        )
    reads = [i["Name"] for i in deploys[deploy_name].get("InputArtifacts", [])]
    assert reads == [artifact], f"{deploy_name} reads {reads}: it must read the plan artifact only"

    for step, on_ec2 in ((plan_name, root.plan_ec2 is not None), (deploy_name, True)):
        env = _project_of(template, step)["Environment"]
        if on_ec2:
            assert env["Type"] == "LINUX_CONTAINER" and env["Image"] == EC2_IMAGE.image_id, (
                f"{step} is not on EC2: Terraform must not be killed by Lambda's 15-minute limit"
            )
        else:
            _assert_x86_lambda(step, env)

    # Exact command lists: nothing added, removed or reordered.
    def exact(step: str, bodies: list[list[str]], artifacts: dict | None = None,
              extra: dict | None = None) -> None:
        spec = _step_buildspec(template, step)
        rest = {k: v for k, v in spec.items() if k not in ("version", "phases")}
        if isinstance(rest.get("artifacts", {}).get("files"), list) and len(rest["artifacts"]["files"]) == 1:
            # CDK writes a one-file list when it merges a partial buildspec
            rest["artifacts"] = {**rest["artifacts"], "files": rest["artifacts"]["files"][0]}
        assert rest == {**({"artifacts": artifacts} if artifacts else {}), **(extra or {})}, (
            f"{step} buildspec has more than the build commands: {sorted(rest)}"
        )
        assert set(spec["phases"]) == {"build"}, f"{step} buildspec has phases besides build"
        assert set(spec["phases"]["build"]) == {"commands"}, f"{step} build phase has extra settings"
        assert spec["phases"]["build"]["commands"] in bodies, (
            f"{step} runs more or other than the construct's commands"
        )

    def tf_preludes(on_ec2: bool) -> list[list[str]]:
        return [[*python_prelude(ec2=on_ec2), *terraform_prelude(v)] for v in TERRAFORM_LINUX_SHA256]

    # The plan's output is the whole checkout (relative module paths) plus the saved plan.
    # Plan exports exactly the plan's hash, and its summary when someone approves it (CDK
    # exports only what a later action reads), besides the root's secrets.
    plan_extra = secrets_buildspec(root)
    exported = _step_buildspec(template, plan_name).get("env", {}).get("exported-variables")
    wanted = [PLAN_SHA256_VAR, *([PLAN_SUMMARY_VAR] if approvals else [])]
    assert sorted(exported or []) == sorted(wanted), (
        f"{plan_name} exports {exported}, not exactly the plan's hash and summary"
    )
    plan_env = {**plan_extra.get("env", {}), "exported-variables": exported}
    exact(plan_name, [[*p, *plan_commands(root)] for p in tf_preludes(root.plan_ec2 is not None)],
          artifacts={"base-directory": ".", "files": "**/*"}, extra={**plan_extra, "env": plan_env})
    exact(deploy_name, [[*p, *apply_commands(root)] for p in tf_preludes(True)], extra=secrets_buildspec(root))
    exact(check_name, [[*python_prelude(), *pip_install(TF_CHECKOV),
                        *plan_check_commands(root, root.path)]])

    # Environment: the root's env plus the state and plan buckets, nothing else.
    bucket_lid, _ = _state_bucket(template, repo_name)
    plan_lid, plan_bucket = _plan_bucket(template, repo_name)
    for step in (plan_name, deploy_name):
        env = _env_of(template, step)
        expected = {k: ("PLAINTEXT", v) for k, v in root.environment.items()}
        bucket = env.pop("TF_STATE_BUCKET", None)
        assert bucket is not None, f"{step} has no TF_STATE_BUCKET"
        assert bucket[1] == {"Ref": bucket_lid}, f"{step} points TF_STATE_BUCKET elsewhere"
        plans_at = env.pop(PLAN_BUCKET_ENV, None)
        assert plans_at is not None and plans_at[1] == {"Ref": plan_lid}, (
            f"{step} does not point {PLAN_BUCKET_ENV} at the plan bucket"
        )
        assert env == expected, f"{step} environment differs from the root's: {env}"
    assert _env_of(template, check_name) == {
        "CI": ("PLAINTEXT", "true"), PLAN_BUCKET_ENV: ("PLAINTEXT", {"Ref": plan_lid}),
    }, f"{check_name} has environment variables besides CI=true and {PLAN_BUCKET_ENV}"

    # IAM, as IAM evaluates it (case-insensitive actions, wildcards, literal or GetAtt ARNs).
    bucket_lid, bucket = _state_bucket(template, repo_name)
    props = bucket.get("Properties") or {}
    the_bucket = _state_targets(bucket_lid, props, None)
    state = [_state_targets(bucket_lid, props, root.state_key)]
    # The bucket, the state object and its lock: a pattern like bucket/main/* must count as
    # reaching state, so concrete objects are the targets, never a "bucket/*" pattern.
    whole = [the_bucket, *state, _state_targets(bucket_lid, props, root.state_key + ".tflock")]
    roles = {step: _role_of(template, step) for step in (plan_name, check_name, deploy_name)}
    assert _grants(template, roles[deploy_name], "s3:PutObject", state), (
        f"{deploy_name} cannot write the state"
    )
    # Only the deploy role may write state or change the bucket. Its own role is read strictly
    # above; every other principal the template's IAM reaches is read leniently.
    for action in ("s3:PutObject", "s3:DeleteObject", "s3:DeleteObjectVersion"):
        for pid in _principals_granting(template, action, state):
            assert pid == roles[deploy_name], (
                f"{_step_of_role(template, pid)} can write the Terraform state ({action})"
            )
    for action in _BUCKET_ADMIN:
        for pid in _principals_granting(template, action, [the_bucket]):
            assert pid == roles[deploy_name], (
                f"{_step_of_role(template, pid)} can change the Terraform state bucket ({action})"
            )
    for role in (roles[plan_name], roles[check_name]):
        _role_policy_statements(template, {role})  # strict: no managed policies, no Not*
    for action in ("s3:GetObject", "s3:ListBucket"):
        assert not _grants(template, roles[check_name], action, whole), (
            f"{check_name} can reach the state bucket"
        )
    # This root's state and lock: only its own Plan and Deploy may read the state or touch the
    # lock (another root's roles, a gate or an unrelated role may not).
    own = {roles[plan_name], roles[deploy_name]}

    def readers(r: TerraformRoot) -> set[str]:
        """The roles that may read a root's state and secrets: its Plan and Deploy, and its
        drift check when there is one (which never takes the lock)."""
        found = {_role_of(template, f"Plan-{r.name}"), _role_of(template, f"Deploy-{r.name}")}
        if drift:
            found.add(_drift_project(template, r, repo_name)["ServiceRole"]["Fn::GetAtt"][0])
        return found

    lock = [_state_targets(bucket_lid, props, root.state_key + ".tflock")]
    for action, targets, what, allowed_ in (
        ("s3:GetObject", state, "read", readers(root)),
        ("s3:GetObject", lock, "read the lock of", own),
        ("s3:PutObject", lock, "take the lock of", own),
        ("s3:DeleteObject", lock, "release the lock of", own),
    ):
        for pid in _principals_granting(template, action, targets):
            assert pid in allowed_, (
                f"{_step_of_role(template, pid)} can {what} {root.name}'s Terraform state"
            )

    # The saved plan: written only by this root's Plan, read only by its plan check and Deploy,
    # deleted by nobody (it expires). Concrete objects are the targets, as for the state.
    plan_props = plan_bucket.get("Properties") or {}
    some_plan = "0" * 64
    saved = [_state_targets(plan_lid, plan_props, f"{root.name}/{some_plan}/{f}")
             for f in (PLAN_FILE, PLAN_JSON)]
    assert _grants(template, roles[plan_name], "s3:PutObject", saved), f"{plan_name} cannot save its plan"
    for role in (roles[check_name], roles[deploy_name]):
        assert _grants(template, role, "s3:GetObject", saved), (
            f"{_step_of_role(template, role)} cannot read {root.name}'s saved plan"
        )
    for action, allowed_, what in (
        # Plan may read back what it wrote (a broad read-only plan role is valid).
        ("s3:GetObject", {roles[plan_name], roles[check_name], roles[deploy_name]}, "read"),
        ("s3:GetObjectVersion", {roles[plan_name], roles[check_name], roles[deploy_name]}, "read"),
        ("s3:PutObject", {roles[plan_name]}, "write"),
        ("s3:DeleteObject", set(), "delete"),
        ("s3:DeleteObjectVersion", set(), "delete"),
    ):
        for pid in _principals_granting(template, action, saved):
            assert pid in allowed_, (
                f"{_step_of_role(template, pid)} can {what} {root.name}'s saved plan ({action})"
            )
    the_plan_bucket = _state_targets(plan_lid, plan_props, None)
    for action in _BUCKET_ADMIN:
        for pid in _principals_granting(template, action, [the_plan_bucket]):
            raise AssertionError(
                f"{_step_of_role(template, pid)} can change the Terraform plan bucket ({action})"
            )

    # The root's provider secrets: readable by the Plan and Deploy of every root that declares
    # the secret (roots may share one), by no other principal. Like the state sweep: those
    # roles strictly, every other principal leniently.
    ctx = _Ctx(template)
    bases = sorted({secret_base_arn(a) for a in root.secrets.values()})
    for role in sorted(readers(root)):
        # exactly these secrets: no wider grant (such as "<arn>*") that also reaches them
        for _, st in _role_policy_statements(template, {role}):
            if not isinstance(st, dict) or st.get("Effect", "Allow") != "Allow":
                continue
            if not _matches_action("secretsmanager:getsecretvalue", st.get("Action", [])):
                continue
            for r in _as_list(st.get("Resource", [])):
                text = _resource_text(r, ctx)
                assert text in bases or not any(_globs_meet(text, b) for b in bases), (
                    f"{_step_of_role(template, role)} reads secrets more widely than "
                    f"{root.name}'s own: {text}"
                )
    for secret in bases:
        allowed = set(readers(root))
        for other in roots or [root]:
            if secret in {secret_base_arn(a) for a in other.secrets.values()}:
                allowed |= readers(other)
        for role in sorted(readers(root)):
            assert _grants(template, role, "secretsmanager:GetSecretValue", secret), (
                f"{role} cannot read the secret {secret}"
            )
        for pid in _principals_granting(template, "secretsmanager:GetSecretValue", [secret]):
            assert pid in allowed, (
                f"{_step_of_role(template, pid)} can read {root.name}'s secret {secret}"
            )


def assert_approval_brief(
    template: Template, root: TerraformRoot, model: str = DEFAULT_BRIEF_MODEL
) -> None:
    """``Brief-<name>`` advises and can do nothing else.

    It reads exactly the plan artifact (which holds the digest, never the saved plan), after the
    plan; it gets the hash Plan exported and the model's name, runs exactly the construct's
    commands on Lambda compute, and exports the brief and its one-line form, which the approval
    shows. Its role's only Bedrock right is to invoke that one model. That it cannot read the
    saved plan, the state or a secret is ``assert_applies_plan``'s sweep of every principal."""
    gates = {a["Name"]: a for a in _stage(template, "Gates")["Actions"]}
    plan_name, name = f"Plan-{root.name}", f"Brief-{root.name}"
    assert name in gates, f"no {name} action in Gates"
    brief, plan = gates[name], gates[plan_name]
    artifact = plan["OutputArtifacts"][0]["Name"]
    assert [i["Name"] for i in brief.get("InputArtifacts", [])] == [artifact], (
        f"{name} does not read exactly the plan artifact"
    )
    assert not brief.get("OutputArtifacts"), f"{name} produces an artifact"
    assert brief["RunOrder"] > plan["RunOrder"], f"{name} does not wait for the plan"
    expected_vars = [{"name": BRIEF_PLAN_ENV, "type": "PLAINTEXT",
                      "value": f"#{{{plan['Namespace']}.{PLAN_SHA256_VAR}}}"}]
    action_vars = brief.get("Configuration", {}).get("EnvironmentVariables")
    assert isinstance(action_vars, str) and json.loads(action_vars) == expected_vars, (
        f"{name} must get exactly {BRIEF_PLAN_ENV} from {plan_name}'s {PLAN_SHA256_VAR}: {action_vars}"
    )
    spec = _step_buildspec(template, name)
    assert set(spec) <= {"version", "phases", "env"} and set(spec["phases"]) == {"build"}, (
        f"{name} buildspec has more than the build commands"
    )
    assert spec["phases"]["build"] == {
        "commands": [*python_prelude(), *brief_commands(root.path, root.name)]
    }, f"{name} runs more or other than the construct's commands"
    assert spec.get("env") == {"exported-variables": spec["env"]["exported-variables"]} and sorted(
        spec["env"]["exported-variables"]
    ) == sorted([BRIEF_VAR, BRIEF_LINE_VAR]), f"{name} does not export exactly the brief and its line"
    assert _env_of(template, name) == {
        "CI": ("PLAINTEXT", "true"), BRIEF_MODEL_ENV: ("PLAINTEXT", model),
    }, f"{name} has environment variables besides CI=true and {BRIEF_MODEL_ENV}"
    env = _project_of(template, name)["Environment"]
    assert env["Type"] in _LAMBDA_TYPES, f"{name} is not on Lambda compute"

    base = model.split(".", 1)[1] if not model.startswith("anthropic.") else model
    allowed = (f":inference-profile/{model}", f"::foundation-model/{base}")
    ctx, can_invoke = _Ctx(template), False
    for _, st in _role_policy_statements(template, {_role_of(template, name)}):
        actions = [a for a in _as_list(st.get("Action", [])) if isinstance(a, str)]
        if st.get("Effect", "Allow") != "Allow" or not any(
            fnmatch.fnmatchcase("bedrock:invokemodel", a.lower()) or a.lower().startswith("bedrock:")
            for a in actions
        ):
            continue
        assert actions == ["bedrock:InvokeModel"], f"{name} holds more than bedrock:InvokeModel: {actions}"
        for r in _as_list(st.get("Resource", [])):
            text = _resource_text(r, ctx)
            assert text.endswith(allowed), f"{name} may invoke more than {model}: {text}"
        can_invoke = True
    assert can_invoke, f"{name} cannot invoke {model}"

    deploys = _stage(template, "Deploy")["Actions"]
    approvals = [a for a in deploys if a["ActionTypeId"]["Category"] == "Approval"]
    assert approvals, f"{name} briefs an approval the pipeline does not have"
    for approval in approvals:
        shown = f"#{{{brief.get('Namespace')}.{BRIEF_LINE_VAR}}}"
        assert shown in json.dumps(approval.get("Configuration", {}).get("CustomData", "")), (
            f"{approval['Name']} does not show {name}'s line to the approver"
        )


def _roots(terraform) -> list[TerraformRoot]:
    if terraform is None:
        return []
    return [terraform] if isinstance(terraform, TerraformRoot) else list(terraform)


def _drift_project(template: Template, root: TerraformRoot, repo_name: str | None = None) -> dict:
    """The root's drift project: named ``{repo}-drift-{root}`` (any repo when not given)."""
    found = [
        r["Properties"] for r in projects(template).values()
        if (
            str(r["Properties"].get("Name", "")) == f"{project_prefix(repo_name)}-drift-{root.name}"
            if repo_name
            else str(r["Properties"].get("Name", "")).endswith(f"-drift-{root.name}")
        )
    ]
    assert len(found) == 1, f"expected one drift project for {root.name}, found {len(found)}"
    return found[0]


#: The settings of a drift project, as the construct writes them (no secondary sources, no
#: batch builds, no VPC).
_DRIFT_PROJECT_KEYS = frozenset({
    "Artifacts", "Cache", "Description", "EncryptionKey", "Environment", "LogsConfig", "Name", "ServiceRole",
    "Source", "SourceVersion", "TimeoutInMinutes", "Triggers", "Tags",
})


def assert_drift_checks(
    template: Template,
    roots: Sequence[TerraformRoot],
    repo_name: str,
    repo: str | None = None,
    branch: str | None = None,
) -> None:
    """Each root has a scheduled, read-only drift check: EC2 with the pinned Terraform set-up;
    exactly the construct's buildspec (only the build commands, and the root's secrets) and
    exactly the root's variables plus the state bucket; the pipeline's repo and branch through
    its connection (when ``repo``/``branch`` are given); no webhook; started by an enabled
    schedule rule; failed or stopped builds published to an SNS topic by an enabled rule; and a
    role that can read the state but not write it or take the lock."""
    rules = {k: r["Properties"] for k, r in _find_resources(template, "AWS::Events::Rule").items()}
    enabled = {k: p for k, p in rules.items() if p.get("State", "ENABLED") == "ENABLED"}
    scheduled = {
        json.dumps(tg["Arn"])
        for p in enabled.values() if p.get("ScheduleExpression") and "EventBusName" not in p
        for tg in p.get("Targets", [])
        if tg.get("RoleArn")  # EventBridge needs a role to start a CodeBuild build
    }
    # Rules on the default bus only, so they see CodeBuild's events and fire on a schedule.
    enabled = {k: p for k, p in enabled.items() if "EventBusName" not in p}
    # A topic EventBridge may publish to: its policy lets events.amazonaws.com sns:Publish.
    topics = {
        pp.get("Topics", [{}])[0].get("Ref")
        for pol in _find_resources(template, "AWS::SNS::TopicPolicy").values()
        if (pp := pol.get("Properties") or {})
        for st in _as_list(pp.get("PolicyDocument", {}).get("Statement", []))
        if st.get("Effect") == "Allow"
        and isinstance(st.get("Principal"), dict)
        # one service, or a list of them (as CDK writes it under minimizePolicies)
        and "events.amazonaws.com" in _as_list(st["Principal"].get("Service"))
        and "sns:Publish" in _as_list(st.get("Action"))
    }
    failure_rules = [
        p for p in enabled.values()
        if set(p.get("EventPattern", {})) == {"source", "detail-type", "detail"}
        and p["EventPattern"]["source"] == ["aws.codebuild"]
        and p["EventPattern"]["detail-type"] == ["CodeBuild Build State Change"]
        and set(p["EventPattern"]["detail"]) == {"build-status", "project-name"}
        and {"FAILED", "STOPPED"} <= {
            v for v in _as_list(p["EventPattern"]["detail"]["build-status"]) if isinstance(v, str)
        }
        and any(tg.get("Arn", {}).get("Ref") in topics for tg in p.get("Targets", []))
    ]
    connection = _stage(template, "Source")["Actions"][0]["Configuration"].get("ConnectionArn")
    bucket_lid, bucket = _state_bucket(template, repo_name)
    for root in roots:
        props = _drift_project(template, root, repo_name)
        lid = next(
            k for k, r in projects(template).items()
            if r["Properties"].get("Name") == props.get("Name")
        )
        env = props["Environment"]
        if root.plan_ec2 is None:
            _assert_x86_lambda(f"drift check {root.name}", env)
        else:
            assert env["Type"] == "LINUX_CONTAINER" and env["Image"] == EC2_IMAGE.image_id, (
                f"drift check {root.name} is not on EC2"
            )
        assert props.get("Triggers", {}).get("Webhook") in (None, False) and not props.get(
            "Triggers", {}
        ).get("FilterGroups"), f"drift check {root.name} has a webhook"
        cmds = _buildspec_commands(props)
        expected = [
            [*python_prelude(ec2=root.plan_ec2 is not None), *terraform_prelude(v), *drift_commands(root)]
            for v in TERRAFORM_LINUX_SHA256
        ]
        assert cmds in expected, f"drift check {root.name} runs more or other than the drift commands"
        spec = _read_buildspec(props) or {}
        rest = {k: v for k, v in spec.items() if k not in ("version", "phases")}
        assert rest == secrets_buildspec(root), (
            f"drift check {root.name} buildspec has more than its commands and secrets: {sorted(rest)}"
        )
        assert set(spec.get("phases", {})) == {"build"}, (
            f"drift check {root.name} buildspec has phases besides build"
        )
        assert set(spec["phases"]["build"]) == {"commands"}, (
            f"drift check {root.name} build phase has extra settings"
        )
        variables = {
            v["Name"]: (v.get("Type", "PLAINTEXT"), v.get("Value"))
            for v in env.get("EnvironmentVariables", [])
        }
        want = {k: ("PLAINTEXT", v) for k, v in root.environment.items()}
        want["TF_STATE_BUCKET"] = ("PLAINTEXT", {"Ref": bucket_lid})
        assert variables == want, (
            f"drift check {root.name} environment differs from the root's: {variables}"
        )
        extra = set(props) - _DRIFT_PROJECT_KEYS
        assert not extra, f"drift check {root.name} has project settings the construct does not set: {sorted(extra)}"
        source = props.get("Source", {})
        extra = set(source) - {"Auth", "BuildSpec", "Location", "ReportBuildStatus", "Type"}
        assert not extra, f"drift check {root.name} has source settings the construct does not set: {sorted(extra)}"
        assert source.get("Type") == "GITHUB" and source.get("Auth") == {
            "Type": "CODECONNECTIONS", "Resource": connection
        }, f"drift check {root.name} does not check out through the pipeline's connection"
        if repo is not None:
            assert source.get("Location") == f"https://github.com/{repo}.git", (
                f"drift check {root.name} checks out {source.get('Location')}, not {repo}"
            )
        if branch is not None:
            assert props.get("SourceVersion") == branch, (
                f"drift check {root.name} checks out {props.get('SourceVersion')!r}, not {branch!r}"
            )
        assert not any(
            v.get("Type") == "SECRETS_MANAGER" for v in env.get("EnvironmentVariables", [])
        ), f"drift check {root.name} passes secrets as project variables (CDK grants <arn>*)"
        assert json.dumps({"Fn::GetAtt": [lid, "Arn"]}) in scheduled, (
            f"drift check {root.name} is not started by a schedule"
        )
        assert any(
            p["EventPattern"]["detail"].get("project-name") == [{"Ref": lid}] for p in failure_rules
        ), f"drift check {root.name} failures are not published"
        role = props["ServiceRole"]["Fn::GetAtt"][0]
        state = _state_targets(bucket_lid, bucket["Properties"], root.state_key)
        lock = _state_targets(bucket_lid, bucket["Properties"], root.state_key + ".tflock")
        for action in ("s3:PutObject", "s3:DeleteObject"):
            assert not _grants(template, role, action, state + lock), (
                f"drift check {root.name} can write the state or its lock"
            )


def assert_terraform_order(
    template: Template, roots: Sequence[TerraformRoot], deploy_stage: str = "Deploy"
) -> None:
    """With several roots: every Deploy-<name> strictly after the one before it, in the order
    given (one apply at a time, never in parallel). ``assert_deploy_ordering`` checks that all of
    them wait for the approval."""
    actions = {a["Name"]: a for a in _stage(template, deploy_stage)["Actions"]}
    missing = [f"Deploy-{r.name}" for r in roots if f"Deploy-{r.name}" not in actions]
    assert not missing, f"no {missing} in {deploy_stage!r}"
    orders = [actions[f"Deploy-{r.name}"]["RunOrder"] for r in roots]
    assert orders == sorted(orders) and len(set(orders)) == len(orders), (
        f"Terraform applies are not strictly in the order given: {[r.name for r in roots]} -> {orders}"
    )


#: Bucket-level actions that could weaken the state bucket (open it, stop versioning, expire
#: state, delete it); no role but the deploy role may hold them.
_BUCKET_ADMIN = (
    "s3:PutBucketPolicy", "s3:DeleteBucketPolicy", "s3:PutBucketVersioning",
    "s3:PutLifecycleConfiguration", "s3:PutBucketPublicAccessBlock", "s3:PutBucketAcl",
    "s3:PutEncryptionConfiguration", "s3:DeleteBucket",
)


def assert_no_pipeline_triggers(template: Template) -> None:
    """A pull-request trigger would run a PR branch's code in the deploying pipeline.
    CloudFormation spells the key 'PullRequest'. The only trigger allowed is the push filter
    ``ignore_paths`` adds: pushes to the pipeline's own branch, never a PR."""
    props = pipeline(template)
    for trigger in props.get("Triggers", []):
        git = trigger.get("GitConfiguration", {})
        assert "PullRequest" not in git, (
            "the pipeline has a pull-request trigger; PRs must use the separate PR-check projects"
        )
        branch = props["Stages"][0]["Actions"][0]["Configuration"]["BranchName"]
        for push in git.get("Push", []):
            assert push.get("Branches") == {"Includes": [branch]}, (
                f"a push trigger must name only the pipeline's branch {branch!r}, got {push}"
            )
            assert "Tags" not in push, "a tag trigger would deploy whatever a tag points at"


def assert_restart_on_update(template: Template) -> None:
    """Without it an update (Update-pipeline) fails the running execution."""
    assert pipeline(template).get("RestartExecutionOnUpdate") in (True, "true"), (
        "RestartExecutionOnUpdate is not true"
    )


def assert_source(
    template: Template,
    repo: str,
    branch: str = "main",
    connection_arn: str | None = None,
) -> None:
    cfg = _stage(template, "Source")["Actions"][0]["Configuration"]
    assert cfg["FullRepositoryId"] == repo, (
        f"source repo is {cfg['FullRepositoryId']!r}, expected {repo!r}"
    )
    assert cfg["BranchName"] == branch, (
        f"source branch is {cfg['BranchName']!r}, expected {branch!r}"
    )
    if connection_arn is not None:
        assert cfg["ConnectionArn"] == connection_arn, (
            "source uses a different connection"
        )


def assert_artifact_bucket(template: Template, name: str) -> None:
    """A '...-{account}-{region}-an' name needs the account-regional namespace; a literal
    BucketName fails to create (found on a real deploy attempt)."""
    prefixed = [
        r["Properties"]
        for r in _find_resources(template, "AWS::S3::Bucket").values()
        if "BucketNamePrefix" in (r.get("Properties") or {})
    ]
    # Every house-named bucket (the artifact bucket, a Terraform state bucket) must be in the
    # account-regional namespace and private.
    for b in prefixed:
        assert "BucketName" not in b, f"{b['BucketNamePrefix']} uses a literal BucketName"
        assert b.get("BucketNamespace") == "account-regional", (
            f"{b['BucketNamePrefix']} is not in the account-regional namespace"
        )
        assert b.get("PublicAccessBlockConfiguration", {}).get("BlockPublicAcls") in (True, "true"), (
            f"{b['BucketNamePrefix']} allows public access"
        )
    expected = artifact_bucket_purpose(name)
    buckets = [b for b in prefixed if b["BucketNamePrefix"] == expected]
    assert len(buckets) == 1, (
        f"expected one artifact bucket with prefix {expected!r}, found {len(buckets)}"
    )
    props = buckets[0]
    assert "BucketName" not in props, "artifact bucket uses a literal BucketName"
    assert props["BucketNamePrefix"] == expected, (
        f"unexpected bucket prefix {props['BucketNamePrefix']!r}, expected {expected!r}"
    )
    assert props["BucketNamespace"] == "account-regional", (
        "artifact bucket is not in the account-regional namespace"
    )
    assert props["VersioningConfiguration"]["Status"] == "Enabled", (
        "artifact bucket is not versioned"
    )
    assert props["PublicAccessBlockConfiguration"]["BlockPublicAcls"] in (
        True,
        "true",
    ), "artifact bucket allows public access"


#: What the backup role must never do to the backup bucket or its objects: read the code back,
#: list it, delete or overwrite history, or change the bucket's protection.
_BACKUP_FORBIDDEN = (
    "s3:GetObject",
    "s3:GetObjectVersion",
    "s3:ListBucket",
    "s3:ListBucketVersions",
    "s3:DeleteObject",
    "s3:DeleteObjectVersion",
    "s3:PutObjectAcl",
    "s3:PutObjectRetention",
    "s3:PutObjectLegalHold",
    "s3:BypassGovernanceRetention",
    "s3:PutBucketPolicy",
    "s3:PutBucketVersioning",
    "s3:PutLifecycleConfiguration",
    "s3:DeleteBucket",
)


def assert_source_backup(
    template: Template, repo: str, backup: SourceBackup | None, name: str | None = None
) -> None:
    """Without ``source_backup`` the Build stage is Synth and the pipeline's comparison. With it, a ``Backup`` action runs
    beside Synth on the source artifact with the commit from the source action's variables, its
    project runs exactly the construct's commands, and its role may only put objects under the
    repo's prefix in a bucket owned by the expected account: no read, list, delete or bucket
    changes."""
    stage = _stage(template, "Build")
    names = sorted(a["Name"] for a in stage["Actions"])
    expected = sorted(["Synth", COMPARE_ACTION, *([BACKUP_ACTION] if backup is not None else [])])
    assert names == expected, f"Build stage actions are {names}, expected {expected}"
    backup_projects = [
        lid for lid, r in projects(template).items()
        if str(r["Properties"].get("Description", "")).startswith("Pipeline step ")
        and _project_step_name(r["Properties"]) == BACKUP_ACTION
    ]
    _assert_history_backup(template, repo, backup, name)
    if backup is None:
        assert not backup_projects, "a Backup project exists but source_backup is not set"
        return
    actions = {a["Name"]: a for a in stage["Actions"]}
    synth, action = actions["Synth"], actions[BACKUP_ACTION]
    assert action["ActionTypeId"] == {
        "Category": "Build", "Owner": "AWS", "Provider": "CodeBuild", "Version": "1"
    }, f"Backup is not a CodeBuild action: {action['ActionTypeId']}"
    assert action["InputArtifacts"] == synth["InputArtifacts"], (
        "Backup does not read the source artifact Synth reads"
    )
    assert not action.get("OutputArtifacts"), "Backup produces an artifact"
    # beside Synth: a commit whose synth fails is still backed up
    assert action["RunOrder"] == synth["RunOrder"], "Backup does not run beside Synth"
    namespace = _stage(template, "Source")["Actions"][0].get("Namespace")
    action_env = json.loads(action["Configuration"].get("EnvironmentVariables", "[]"))
    assert action_env == [
        {"name": COMMIT_ENV, "type": "PLAINTEXT", "value": f"#{{{namespace}.CommitId}}"}
    ], f"Backup is not given the source action's commit: {action_env}"

    ref = action["Configuration"]["ProjectName"]
    assert ref.get("Ref") in backup_projects, "Backup runs a project that is not the backup step's"
    props = projects(template)[ref["Ref"]]["Properties"]
    assert _buildspec_commands(props) == backup_commands(), (
        f"Backup runs commands other than the construct's: {_buildspec_commands(props)}"
    )
    spec = _read_buildspec(props) or {}
    assert set(spec.get("phases", {})) == {"build"} and set(spec) == {"version", "phases"}, (
        "Backup's buildspec has more than the construct's build phase"
    )
    env = {v["Name"]: v["Value"] for v in props["Environment"].get("EnvironmentVariables", [])}
    assert set(env) == {"CI", BUCKET_ENV, PREFIX_ENV, OWNER_ENV}, (
        f"Backup's project variables are {sorted(env)}: only CI and the backup's own"
    )
    for key, value in {"CI": "true", **backup.environment(repo)}.items():
        if isinstance(value, str) and not re.search(r"\$\{Token\[", value):
            assert env[key] == value, f"Backup's {key} is {env[key]!r}, expected {value!r}"
    prefix = backup.key_prefix(repo)
    assert env[PREFIX_ENV] == prefix, f"Backup writes under {env[PREFIX_ENV]!r}, expected {prefix!r}"

    _assert_put_only(template, props, prefix, "Backup")


def _assert_put_only(template: Template, props: dict, prefix: str, what: str) -> None:
    """A backup project's role may put under ``prefix`` in its bucket, owner pinned; nothing else
    on that bucket."""
    env = {v["Name"]: v["Value"] for v in props["Environment"].get("EnvironmentVariables", [])}
    role = props["ServiceRole"]["Fn::GetAtt"][0]
    ctx = _Ctx(template)
    bucket = _resource_text(env[BUCKET_ENV], ctx)
    bucket_arn = f"arn:aws:s3:::{bucket}"
    key = f"{bucket_arn}/{prefix}{'0' * 40}.tar.gz"
    assert _grants(template, role, "s3:PutObject", key), (
        f"the {what} role cannot put under {prefix} in the backup bucket"
    )
    outside = [f"{bucket_arn}/x.tar.gz", f"{bucket_arn}/{prefix.rstrip('/')}-other/x.tar.gz"]
    assert not _grants(template, role, "s3:PutObject", outside), (
        f"the {what} role can write outside {prefix!r} in the backup bucket"
    )
    for denied in _BACKUP_FORBIDDEN:
        assert not _grants(template, role, denied, [bucket_arn, key]), (
            f"the {what} role is allowed {denied} on the backup bucket"
        )
    owner = env[OWNER_ENV]
    for _, stmt in _role_policy_statements(template, {role}):
        if any(f":s3:::{bucket}" in _resource_text(r, ctx) for r in _as_list(stmt.get("Resource", []))):
            assert stmt.get("Condition") == {"StringEquals": {"aws:ResourceAccount": owner}}, (
                f"a {what} role statement on the backup bucket does not pin the bucket owner: {stmt}"
            )


def _assert_history_backup(
    template: Template, repo: str, backup: SourceBackup | None, name: str | None = None
) -> None:
    """With ``history_schedule``: one scheduled project that clones the pipeline's repo and branch
    through the pipeline's connection, runs exactly the construct's commands, has a put-only role
    plus the connection token, and reports failures. Without it: no such project. ``name`` is the
    pipeline's ``name=`` when it set one (default: the repo's name)."""
    name = project_prefix(name or repo.partition("/")[2])
    found = {
        lid: r for lid, r in projects(template).items()
        if r["Properties"].get("Name") == f"{name}-history-backup"
        or str(r["Properties"].get("Description", "")).startswith("Git history backup ")
    }
    if backup is None or backup.history_schedule is None:
        assert not found, "a Git history backup project exists but history_schedule is not set"
        return
    assert len(found) == 1, f"expected one Git history backup project, found {len(found)}"
    (lid, res), = found.items()
    props = res["Properties"]
    assert props.get("Name") == f"{name}-history-backup", f"history backup is named {props.get('Name')!r}"
    assert _buildspec_commands(props) == history_commands(), (
        f"the history backup runs commands other than the construct's: {_buildspec_commands(props)}"
    )
    spec = _read_buildspec(props) or {}
    assert set(spec) == {"version", "phases"} and set(spec.get("phases", {})) == {"build"}, (
        "the history backup's buildspec has more than the construct's build phase"
    )
    source = props["Source"]
    assert source.get("Type") == "GITHUB" and source.get("Location") == f"https://github.com/{repo}.git", (
        f"the history backup clones {source.get('Location')}, not {repo}"
    )
    assert source.get("Auth", {}).get("Type") == "CODECONNECTIONS", (
        "the history backup does not clone through the shared connection"
    )
    connection = _stage(template, "Source")["Actions"][0]["Configuration"]["ConnectionArn"]
    assert source["Auth"].get("Resource") == connection, "the history backup uses another connection"
    branch = _stage(template, "Source")["Actions"][0]["Configuration"]["BranchName"]
    assert props.get("SourceVersion") == branch, (
        f"the history backup checks out {props.get('SourceVersion')!r}, not {branch!r}"
    )
    assert "GitCloneDepth" not in source or source["GitCloneDepth"] == 0, (
        "the history backup clones shallow: the bundle would miss history"
    )
    assert not props.get("Triggers", {}).get("Webhook"), "the history backup runs on pushes"
    env = {v["Name"]: v["Value"] for v in props["Environment"].get("EnvironmentVariables", [])}
    assert set(env) == {"CI", BUCKET_ENV, PREFIX_ENV, OWNER_ENV}, (
        f"the history backup's variables are {sorted(env)}: only CI and the backup's own"
    )
    prefix = backup.history_key_prefix(repo)
    assert env[PREFIX_ENV] == prefix, f"history goes under {env[PREFIX_ENV]!r}, expected {prefix!r}"
    _assert_put_only(template, props, prefix, "history backup")
    role = props["ServiceRole"]["Fn::GetAtt"][0]
    for _, stmt in _role_policy_statements(template, {role}):
        actions = [a for a in _as_list(stmt.get("Action", [])) if str(a).startswith("codeconnections:")]
        assert set(actions) <= {"codeconnections:GetConnectionToken", "codeconnections:GetConnection"}, (
            f"the history backup role holds more of the connection than its checkout needs: {actions}"
        )
    rules = _find_resources(template, "AWS::Events::Rule").values()
    targeted = [
        r["Properties"] for r in rules
        if any(t.get("Arn") == {"Fn::GetAtt": [lid, "Arn"]} for t in r["Properties"].get("Targets", []))
    ]
    assert [r.get("ScheduleExpression") for r in targeted] == [backup.history_schedule], (
        f"the history backup is not scheduled {backup.history_schedule!r}: {targeted}"
    )
    watched = [
        r["Properties"] for r in rules
        if r["Properties"].get("EventPattern", {}).get("detail", {}).get("project-name") == [{"Ref": lid}]
    ]
    assert watched and set(watched[0]["EventPattern"]["detail"]["build-status"]) >= {"FAILED", "TIMED_OUT"}, (
        "a failed history backup is not reported"
    )


def assert_pr_checks(
    template: Template,
    gates: Sequence[Gate],
    name_prefix: str,
    base_branch: str = "main",
    connection_arn: str | None = None,
) -> None:
    """One webhook project per gate, matching PRs into ``base_branch`` only."""
    found = pr_projects(template, name_prefix)
    reported = _reported_by_commit_status_function(template)
    assert {r["Properties"]["Name"] for r in found.values()} == {
        f"{project_prefix(name_prefix)}-pr-{g.name}" for g in gates if g.runs_on_pull_requests
    }, "PR check projects differ from the gates"
    for res in found.values():
        props = res["Properties"]
        assert props["Source"]["Type"] == "GITHUB"
        native = props["Source"].get("ReportBuildStatus") in (True, "true")
        by_reporter = props["Name"] in reported
        assert native or by_reporter, f"PR check {props['Name']} reports no commit status"
        assert not (native and by_reporter), (
            f"PR check {props['Name']} reports twice: CodeBuild's own status and specter/<gate>"
        )
        auth = props["Source"]["Auth"]
        assert auth["Type"] == "CODECONNECTIONS", (
            "PR checks must authenticate through the shared connection"
        )
        if connection_arn is not None:
            assert auth["Resource"] == connection_arn
        (group,) = props["Triggers"]["FilterGroups"]
        by_type = {f["Type"]: f["Pattern"] for f in group}
        # CDK's and_base_branch_is() prepends refs/heads/ itself; the old filter could never match.
        pattern = by_type["BASE_REF"]
        assert re.search(pattern, f"refs/heads/{base_branch}"), (
            f"PR filter {pattern!r} cannot match {base_branch!r}"
        )
        assert not re.search(pattern, f"refs/heads/{base_branch}-other"), (
            f"PR filter {pattern!r} is not anchored"
        )
        assert "PUSH" not in by_type["EVENT"], "PR checks must not fire on push"
        assert "ConcurrentBuildLimit" not in props, (
            "a PR check has a concurrency limit: CodeBuild drops builds over it, leaving a PR "
            "without its status"
        )
        policy = props["Triggers"]["PullRequestBuildPolicy"]
        assert policy["RequiresCommentApproval"] == "FORK_PULL_REQUESTS", (
            "fork PRs must need an approval comment"
        )


def assert_pr_roles_least_privilege(
    template: Template, name_prefix: str, gates: Sequence[Gate] = ()
) -> None:
    """PR-check projects run PR-head code: logs, the connection token and report permissions only.

    With ``gates``, the check of a gate that takes its own permissions to pull requests may also
    hold exactly the actions in ``PR_SAFE_ACTIONS`` that the gate declares; no other check may.

    Exact actions, no wildcard resources, no managed or inline policies on the role, and at least
    one PR-check role must exist (a wrong prefix would otherwise pass vacuously)."""
    found = pr_projects(template, name_prefix)
    assert found, f"no PR-check projects with prefix {name_prefix!r}"
    roles = {res["Properties"]["ServiceRole"]["Fn::GetAtt"][0] for res in found.values()}
    declared = {
        f"{project_prefix(name_prefix)}-pr-{g.name}": {
            a for s in g.policy_statements for a in s.actions
        }
        & PR_SAFE_ACTIONS
        for g in gates
        if g.runs_on_pull_requests
    }
    safe: dict[str, set[str]] = {}
    for res in found.values():
        role = res["Properties"]["ServiceRole"]["Fn::GetAtt"][0]
        actions = declared.get(res["Properties"]["Name"], set())
        # a role two checks share holds only what both declare
        safe[role] = safe.get(role, actions) & actions
    for rid, stmt in _role_policy_statements(template, roles):
        assert stmt.get("Effect", "Allow") == "Allow", f"{rid}: unexpected effect {stmt}"
        if set(_as_list(stmt["Action"])) <= safe.get(rid, set()):
            continue  # these take no resource, so "*" is the only one they accept
        for action in _as_list(stmt["Action"]):
            assert action in _PR_ROLE_ALLOWED_ACTIONS, f"PR-check role has {action}"
        for resource in _as_list(stmt["Resource"]):
            assert not _is_wildcard_resource(resource), (
                f"PR-check role has a wildcard resource: {resource}"
            )


def assert_gates_have_node(gates: Sequence[Gate], names: Iterable[str]) -> None:
    """On Lambda compute the Python image has no Node, and aws_cdk / the CDK CLI need it.
    (All backend shards failed with "PermissionError: 'node'" before this was enforced.)"""
    by_name = {g.name: g for g in gates}
    for name in names:
        assert name in by_name, f"no gate named {name!r}"
        assert by_name[name].runtime in (Runtime.PYTHON_NODE, Runtime.NODE), (
            f"gate {name!r} needs Node but runs on {by_name[name].runtime}"
        )


#: Wildcard grants CDK Pipelines' own self-mutation needed. The construct no longer uses it, so a
#: pipeline has none of them; the name stays for repos that pass it as ``allowed_actions``.
CDK_INTERNAL_WILDCARDS = frozenset({"cloudformation:DescribeStacks", "s3:ListBucket"})


def assert_no_wildcard_resources(
    template: Template, allowed_actions: Iterable[str] = ()
) -> None:
    """No IAM statement grants on a wildcard resource except for actions that only support it.

    A wildcard is '*' anywhere in the Resource list (not only as the sole value) or an ARN whose
    resource part is '*', and role-inline policies are scanned as well as AWS::IAM::Policy."""
    allow = set(allowed_actions)
    roles = _find_resources(template, "AWS::IAM::Role")
    statements: list[tuple[str, dict]] = []
    for lid, role in roles.items():
        for inline in role["Properties"].get("Policies", []):
            statements += [(lid, st) for st in _as_list(inline["PolicyDocument"]["Statement"])]
    for lid, pol in _find_resources(template, "AWS::IAM::Policy").items():
        attached = [r["Ref"] for r in pol["Properties"].get("Roles", []) if "Ref" in r]
        owner = attached[0] if attached else lid
        statements += [(owner, st) for st in _as_list(pol["Properties"]["PolicyDocument"]["Statement"])]
    for owner, stmt in statements:
        assert "NotAction" not in stmt and "NotResource" not in stmt, (
            f"{owner}: NotAction/NotResource is not allowed: {stmt}"
        )
        if not any(_is_wildcard_resource(r) for r in _as_list(stmt["Resource"])):
            continue
        for action in _as_list(stmt["Action"]):
            assert action in allow, f"{owner}: wildcard resource for {action}"


def _commit_status_functions(template: Template) -> dict:
    return {
        k: r["Properties"]
        for k, r in _find_resources(template, "AWS::Lambda::Function").items()
        if r["Properties"].get("Handler") == "handler.handler"
        and {"REPO", "APP_KEY", "PR_CHECKS"}
        <= set(r["Properties"].get("Environment", {}).get("Variables", {}))
    }


def _commit_status_rules(template: Template, lid: str) -> list[dict]:
    return [
        r["Properties"]
        for r in _find_resources(template, "AWS::Events::Rule").values()
        if r["Properties"].get("State", "ENABLED") == "ENABLED"
        and any(
            t.get("Arn") == {"Fn::GetAtt": [lid, "Arn"]}  # an imported target is a plain string
            for t in r["Properties"].get("Targets", [])
        )
    ]


def _reported_by_commit_status_function(template: Template) -> set[str]:
    """Names of the CodeBuild projects whose results the commit-status function posts."""
    return {
        n
        for lid in _commit_status_functions(template)
        for p in _commit_status_rules(template, lid)
        if p["EventPattern"].get("source") == ["aws.codebuild"]
        for n in p["EventPattern"].get("detail", {}).get("project-name", [])
    }


def assert_commit_statuses(
    template: Template, name: str, pull_request_checks: bool = True
) -> None:
    """Results reach GitHub: an enabled rule sends the pipeline's execution and stage changes
    (and, with PR checks, their CodeBuild results) to the commit-status function, which knows the
    repo and its GitHub App key."""
    functions = _commit_status_functions(template)
    assert len(functions) == 1, "no commit-status function: deploy results would not reach GitHub"
    (lid,) = functions
    rules = _commit_status_rules(template, lid)
    pipeline_events = {
        t
        for p in rules
        if p["EventPattern"].get("detail", {}).get("pipeline") == [f"{name}-pipeline"]
        for t in p["EventPattern"].get("detail-type", [])
    }
    assert {
        "CodePipeline Pipeline Execution State Change",
        "CodePipeline Stage Execution State Change",
    } <= pipeline_events, "the pipeline's execution and stage results are not reported"
    if pull_request_checks:
        reported = {
            n
            for p in rules
            if p["EventPattern"].get("source") == ["aws.codebuild"]
            for n in p["EventPattern"].get("detail", {}).get("project-name", [])
        }
        expected = {
            r["Properties"]["Name"] for r in pr_projects(template, name).values()
        }
        assert expected <= reported, f"PR checks not reported: {sorted(expected - reported)}"


# --- the whole contract -------------------------------------------------------------


def assert_standard_contract(
    template: Template,
    *,
    repo: str,
    gates: Sequence[Gate],
    deploy_stage: str = "Deploy",
    deploy_enabled: bool = False,
    pull_request_checks: bool = True,
    base_branch: str = "main",
    node_gates: Iterable[str] = (),
    require_approval: bool = True,
    builds_once: bool | None = None,
    ec2_steps: Iterable[str] = (),
    assembly: Assembly | None = None,
    deploy_step: DeployStep | None = None,
    post_deploy: Sequence[PostDeployStep] = (),
    terraform: TerraformRoot | Sequence[TerraformRoot] | None = None,
    drift: bool = False,
    commit_statuses: bool = True,
    approval_brief: bool = False,
    brief_model: str = DEFAULT_BRIEF_MODEL,
    source_backup: SourceBackup | None = None,
    name: str | None = None,
    max_billed_actions: int | None = None,
) -> None:
    """Every invariant a StandardPipeline must satisfy. Repo-specific checks go alongside.

    ``max_billed_actions``: when given, an ordinary run may pay for at most that many actions
    (``assert_billed_actions``).

    ``source_backup`` as given to the pipeline: with it the Build stage must back up the source
    (``assert_source_backup``), and without it the Build stage must not.

    ``approval_brief`` (and ``brief_model``, when it is not the default) as given to the
    pipeline: each Terraform root then has a ``Brief-<name>`` step, and otherwise none.

    ``name`` as given to the pipeline, when it set one: resource names start with it instead of
    the repo's name.

    ``repo`` is ``owner/name``; ``node_gates`` names the gates that run the CDK CLI or import
    aws_cdk and therefore need Node. ``builds_once`` (default: on when the pipeline has an
    assembly step or any gate reads the assembly) adds ``assert_builds_once``.

    EC2 compute is inferred from the steps: gates with ``ec2=`` (and their PR checks), and, when
    passed, an ``assembly`` with ``ec2=`` (``Assemble`` and the PR checks of ``uses_assembly``
    gates, which synthesize first) and a ``deploy_step`` with ``ec2=`` (``Deploy-<name>`` and
    ``PreDeploy-<name>``). ``ec2_steps`` names any other EC2 project."""
    assert repo.partition("/")[2], f"repo must be 'owner/name', got {repo!r}"
    name = name or repo.partition("/")[2]
    projects_named = project_prefix(name)  # CodeBuild project names hold no dots
    expected_ec2 = set(ec2_steps)
    runtimes: dict[str, Runtime] = {}
    assembly_on_ec2 = assembly is not None and assembly.ec2 is not None
    if assembly is not None:
        runtimes[assembly.name] = Runtime.PYTHON_NODE
    if assembly_on_ec2:
        expected_ec2.add(assembly.name)
    assembly_go = assembly is not None and assembly.go
    go_steps = {assembly.name} if assembly_go else set()
    for g in pipeline_gates(gates):
        runtimes[f"Gate-{g.name}"] = g.runtime
        if g.go:
            go_steps.add(f"Gate-{g.name}")
    for g in gates:
        if g.go or (g.uses_assembly and assembly_go):
            go_steps.add(f"{projects_named}-pr-{g.name}")
        # a uses_assembly gate's PR check synthesizes first, on Python+Node
        runtimes[f"{projects_named}-pr-{g.name}"] = Runtime.PYTHON_NODE if g.uses_assembly else g.runtime
        if g.ec2 is not None:
            expected_ec2.add(f"Gate-{g.name}")
        pr_on_ec2 = g.ec2 is not None or (g.uses_assembly and assembly_on_ec2)
        if pr_on_ec2 and pull_request_checks and g.runs_on_pull_requests:
            expected_ec2.add(f"{projects_named}-pr-{g.name}")
    declared = {f"Post-{step.name}" for step in post_deploy}
    # Pipeline steps only (a PR check of a repo named "Post-..." is not one), found both by the
    # project's description and by the pipeline's own action names, which a description edit
    # cannot hide.
    present = {
        n
        for r in projects(template).values()
        if str(r["Properties"].get("Description", "")).startswith("Pipeline step ")
        and (n := _project_step_name(r["Properties"])).startswith("Post-")
    } | {
        a["Name"]
        for st in pipeline(template).get("Stages", [])
        for a in st.get("Actions", [])
        if a["Name"].startswith("Post-")
    }
    # an undeclared post-deploy step would skip its runtime and compute checks
    assert present <= declared, (
        f"post-deploy steps {sorted(present - declared)} are in the pipeline but not passed as "
        "post_deploy=; pass them so their runtime and compute are checked"
    )
    for step in post_deploy:
        runtimes[f"Post-{step.name}"] = step.runtime
        if step.go:
            go_steps.add(f"Post-{step.name}")
        if step.ec2 is not None:
            expected_ec2.add(f"Post-{step.name}")
    if deploy_step is not None:
        builds_from_assembly = assembly is not None or bool(_assembly_actions(template))
        # the construct-only deploy runs only the pinned Node; a legacy deploy its own runtime
        runtimes[f"Deploy-{deploy_step.name}"] = (
            Runtime.NODE if builds_from_assembly else deploy_step.runtime
        )
        runtimes[f"PreDeploy-{deploy_step.name}"] = deploy_step.runtime
        if deploy_step.go:
            go_steps.add(f"PreDeploy-{deploy_step.name}")
            if not builds_from_assembly:
                go_steps.add(f"Deploy-{deploy_step.name}")
    for root in _roots(terraform):
        if drift:
            if root.plan_ec2 is not None:
                expected_ec2.add(f"{projects_named}-drift-{root.name}")
            runtimes[f"{projects_named}-drift-{root.name}"] = Runtime.TERRAFORM
        expected_ec2.add(f"Deploy-{root.name}")
        if root.plan_ec2 is not None:
            expected_ec2.add(f"Plan-{root.name}")
        runtimes[f"Plan-{root.name}"] = Runtime.TERRAFORM
        runtimes[f"Deploy-{root.name}"] = Runtime.TERRAFORM
        if approval_brief:
            runtimes[f"Brief-{root.name}"] = Runtime.PYTHON
    docker_steps: set[str] = set()
    arm_ec2_steps: set[str] = set()
    if deploy_step is not None and deploy_step.ec2 is not None:
        expected_ec2.add(f"Deploy-{deploy_step.name}")
        # Docker and ARM apply to the deploy action only; its PreDeploy stays x86, unprivileged.
        if deploy_step.ec2.docker:
            docker_steps.add(f"Deploy-{deploy_step.name}")
        if deploy_step.ec2.arch is Arch.ARM64:
            arm_ec2_steps.add(f"Deploy-{deploy_step.name}")
        pre = f"PreDeploy-{deploy_step.name}"
        if any(_project_step_name(r["Properties"]) == pre for r in projects(template).values()):
            expected_ec2.add(pre)
    assert_lambda_compute(
        template,
        expected_ec2,
        runtimes,
        pr_prefix=name,
        docker_steps=docker_steps,
        arm_ec2_steps=arm_ec2_steps,
        go_steps=go_steps,
    )
    assert_ci_env_on_repo_command_projects(template)
    assert_stage_order(template, deploy_stage)
    assert_pipeline_update_approved(template, require_approval)
    roots = _roots(terraform)
    checked_gates = list(gates)
    for root in roots:
        # The construct's plan check reads the plan artifact, like an assembly gate.
        checked_gates.append(Gate(f"tf-plan-check-{root.name}", ["true"], uses_assembly=True))
    assert_gates_present(
        template, checked_gates, plans=[f"Plan-{r.name}" for r in roots],
        briefs=[f"Brief-{r.name}" for r in roots] if approval_brief else [],
        release_report=deploy_step is not None and deploy_step.release_report,
    )
    assert_deploy_ordering(template, deploy_stage, require_approval=require_approval)
    if deploy_enabled:
        assert_deploy_open(template)
    else:
        assert_deploy_closed(template, deploy_stage)
    assert_no_pipeline_triggers(template)
    assert_restart_on_update(template)
    assert_artifact_bucket(template, name)
    assert_source(template, repo, base_branch)
    assert_source_backup(template, repo, source_backup, name)
    if max_billed_actions is not None:
        assert_billed_actions(template, max_billed_actions)
    if pull_request_checks:
        assert_pr_checks(template, gates, name, base_branch)
        assert_pr_roles_least_privilege(template, name, gates)
    else:
        assert not pr_projects(template, name), (
            "PR-check projects exist but pull_request_checks is off"
        )
    assert_gates_have_node(gates, node_gates)
    for root in roots:
        assert_applies_plan(template, root, name, roots, drift=drift)
        if approval_brief:
            assert_approval_brief(template, root, brief_model)
    if drift:
        assert_drift_checks(template, roots, name, repo, base_branch)
    # Secrets reach only the Plan, Deploy and drift check of a root that declares them.
    holders = {f"{kind}-{r.name}" for r in roots if r.secrets for kind in ("Plan", "Deploy")}
    holders |= {f"{projects_named}-drift-{r.name}" for r in roots if r.secrets}
    for res in projects(template).values():
        spec = _read_buildspec(res["Properties"]) or {}
        if spec.get("env", {}).get("secrets-manager"):
            step = _project_step_name(res["Properties"])
            assert step in holders, f"{step} reads Secrets Manager secrets in its buildspec"
    if roots:
        assert_state_bucket(template, name)
        assert_plan_bucket(template, name)
        assert_terraform_order(template, roots, deploy_stage)
        builds_once = False if builds_once is None else builds_once
    if builds_once is None:
        builds_once = bool(_assembly_actions(template)) or any(g.uses_assembly for g in gates)
    if builds_once:
        assert_builds_once(template, gates, deploy_stage)
    if deploy_step is not None:
        assert_soak(template, deploy_step, name)
        if deploy_step.release_report:
            assert_release_report(template, deploy_step, name)
    if commit_statuses:
        assert_commit_statuses(template, name, pull_request_checks)


__all__ = [
    "CDK_INTERNAL_WILDCARDS",
    "assert_applies_plan",
    "assert_approval_brief",
    "assert_artifact_bucket",
    "assert_billed_actions",
    "assert_builds_once",
    "assert_ci_env_on_repo_command_projects",
    "assert_commit_statuses",
    "assert_deploy_closed",
    "assert_deploy_open",
    "assert_deploy_ordering",
    "assert_drift_checks",
    "assert_gates_have_node",
    "assert_gates_present",
    "assert_lambda_compute",
    "assert_no_pipeline_triggers",
    "assert_no_wildcard_resources",
    "assert_pipeline_update_approved",
    "assert_plan_bucket",
    "assert_pr_checks",
    "assert_pr_roles_least_privilege",
    "assert_release_report",
    "assert_restart_on_update",
    "assert_soak",
    "assert_source",
    "assert_source_backup",
    "assert_stage_order",
    "assert_standard_contract",
    "assert_state_bucket",
    "assert_terraform_order",
    "billed_actions",
    "pipeline",
    "pr_projects",
    "projects",
    "step_commands",
    "step_mounts",
]
