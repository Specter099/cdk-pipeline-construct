"""Terraform in a StandardPipeline: plan once, check the plan, apply exactly that plan.

The pipeline itself is still CDK (it updates itself from the repo's ``pipeline_app.py``); the
infrastructure it deploys is a Terraform root module::

    StandardPipeline(..., gates=terraform_gates(roots=["infra"]),
                     terraform=TerraformRoot("infra", plan_policy_statements=[...],
                                             apply_policy_statements=[...]))

Shape, mirroring the CDK build-once design:

* ``Plan-<name>`` (Gates stage, EC2): ``init`` against the construct's state bucket, then
  ``plan -out=tfplan``, ``show -json``. The saved plan and its JSON hold the prior state and every
  sensitive value in clear text, so they go to the construct's plan bucket under
  ``<name>/<sha256>/``, not into the pipeline's artifact bucket that every step can read. Its
  output is the checkout plus the redacted text rendering and a digest with no values at all
  (``tfplan.digest.json``, see ``brief``), without ``.terraform``. Plan can read
  state and hold the lock; it cannot write state.
* ``Gate-tf-plan-check-<name>`` (Gates stage, no other AWS access): fetches the plan JSON by the
  hash Plan exported. Fails on any delete or replace that ``allow_destroy`` does not permit (an
  address it lists, or everything with ``True``); runs Checkov's plan checks.
* ``Deploy-<name>`` (Deploy stage, after approval, EC2): construct-only. Its only input is the
  plan artifact. It fetches the saved plan by the approved hash, re-initialises against the
  committed lock file and runs exactly ``terraform apply tfplan``; Terraform refuses a saved plan
  whose state has moved on.

What the construct cannot promise: Terraform itself runs the configuration's code during plan and
apply (provider plugins, ``external`` data sources, ``local-exec`` provisioners). That code comes
from the reviewed main branch, as the CDK app's does.
"""

from __future__ import annotations

import dataclasses
import json
import posixpath
import re
import shlex
from collections.abc import Mapping, Sequence

from aws_cdk import aws_iam as iam

from .brief import digest_command
from .compute import Ec2
from .gate import BASE_ENV, validate_name
from .presets import (
    checkov_commands,  # the same hardened Checkov run as the static gate
)

#: The saved plan and its renderings, written next to the root's configuration.
PLAN_FILE = "tfplan"
PLAN_JSON = "tfplan.json"
PLAN_TEXT = "tfplan.txt"

#: Exported by ``Plan-<name>``: the saved plan's SHA-256, and a one-line summary for the approver.
PLAN_SHA256_VAR = "TF_PLAN_SHA256"
PLAN_SUMMARY_VAR = "TF_PLAN_SUMMARY"
#: ``Deploy-<name>`` gets Plan's hash under this name and applies no other file.
APPROVED_PLAN_ENV = "TF_APPROVED_PLAN_SHA256"
#: The plan bucket, in Plan, the plan check and Deploy. The saved plan and its JSON live there
#: under ``<root name>/<sha256>/``, never in the artifact bucket.
PLAN_BUCKET_ENV = "TF_PLAN_BUCKET"
#: The plan check gets Plan's hash under this name, to fetch the plan JSON it checks.
CHECK_PLAN_ENV = "TF_CHECK_PLAN_SHA256"

#: Checkov for the plan checks; the same pin as the static gate.
CHECKOV = "checkov==3.4.4"

#: A complete secret ARN (name plus Secrets Manager's 6-character suffix), optionally followed by
#: CodeBuild's :json-key:version-stage:version-id selectors.
_SECRET_ARN = re.compile(
    r"(arn:aws[a-z-]*:secretsmanager:[a-z0-9-]+:\d{12}:secret:[A-Za-z0-9/_+=.@-]+-[A-Za-z0-9]{6})"
    r"(:[A-Za-z0-9/_+=.@-]*){0,3}"
)


def secret_base_arn(arn: str) -> str:
    """The secret's own ARN, without CodeBuild's json-key/version selectors."""
    m = _SECRET_ARN.fullmatch(arn)
    assert m, arn
    return m.group(1)


#: Environment variables a root may not set: each redirects init, plan, apply or the state.
_RESERVED_ENV = frozenset(
    {"TF_WORKSPACE", "TF_DATA_DIR", "TF_STATE_BUCKET", "TF_CLI_CONFIG_FILE", "TF_PLUGIN_CACHE_DIR",
     "TF_IN_AUTOMATION", "TF_INPUT", "TF_LOG_PATH", "TF_REGISTRY_DISCOVERY_RETRY",
     # debug logs can print credentials and secret values into the build log
     "TF_LOG", "TF_LOG_CORE", "TF_LOG_PROVIDER",
     # these redirect the shell, the AWS SDK (the backend and the AWS provider) or CodeBuild
     "PATH", "HOME", "CI"}
)
#: Prefixes a root may not set: AWS SDK settings and credentials, and CodeBuild's own variables
#: (which CodeBuild refuses at deploy time anyway).
_RESERVED_PREFIXES = ("TF_CLI_ARGS", "AWS_", "CODEBUILD_")
#: AWS SDK settings that only tune it (region and retries), not credentials or endpoints.
#: Not the region: init gives the backend "region=$AWS_REGION", the stack's region, which CodeBuild
#: sets; a root that needs another provider region sets it in the provider block.
_ALLOWED_AWS = frozenset({"AWS_MAX_ATTEMPTS", "AWS_RETRY_MODE"})


def _root_path(path: str) -> str:
    norm = posixpath.normpath(path)
    if (
        not re.fullmatch(r"[A-Za-z0-9_.][A-Za-z0-9_./-]*", path or "")
        or path.startswith("/")
        or ".." in path.split("/")
        or norm.startswith("-")
    ):
        raise ValueError(f"terraform root must be a relative path below the source, got {path!r}")
    return norm


@dataclasses.dataclass(frozen=True)
class TerraformRoot:
    """One Terraform root module deployed by the pipeline.

    The root must declare a partial S3 backend::

        terraform {
          backend "s3" {}
        }

    The construct supplies bucket, key, region, ``use_lockfile`` and ``encrypt`` at ``init``, and
    both Plan and Deploy stop if ``init`` did not end up on that backend (a root without the
    block would otherwise use local state and re-create everything on every run). It must commit
    ``.terraform.lock.hcl`` (an empty file if it has no providers). ``plan_policy_statements`` are
    what refresh and plan need (read access); ``apply_policy_statements`` what apply needs. State
    access is added by the construct.

    The state key is ``<name>/terraform.tfstate``: renaming a root starts it on empty state, so
    the next plan would create everything again.
    """

    path: str = "."
    name: str = "main"
    plan_policy_statements: Sequence[iam.PolicyStatement] = ()
    apply_policy_statements: Sequence[iam.PolicyStatement] = ()
    var_files: Sequence[str] = ()
    #: Which deletes and replaces the plan check lets through to the approval. ``False``: none.
    #: A list of resource addresses, exactly as the plan check prints them: those and no others.
    #: ``True``: any, in every later run too, so prefer the list.
    allow_destroy: bool | Sequence[str] = False
    env: Mapping[str, str] = dataclasses.field(default_factory=dict)
    #: Credentials for non-AWS providers (GitHub, Equinix, ...): environment variable name ->
    #: Secrets Manager secret ARN (complete, with its random suffix; CodeBuild's
    #: ``:json-key:version-stage:version-id`` suffixes are allowed). Exposed to this root's Plan
    #: and Deploy only; nothing else in the pipeline can read them.
    secrets: Mapping[str, str] = dataclasses.field(default_factory=dict)
    #: EC2 for this root's Plan and drift check. ``None``: Lambda compute, billed by the second. Only
    #: for a root whose plan always ends well inside 15 minutes: Lambda kills it there, and a killed
    #: plan leaves its state lock behind. Always x86, like Deploy: the saved plan and the committed
    #: provider hashes are for one platform. The apply cannot leave EC2.
    plan_ec2: Ec2 | None = dataclasses.field(default_factory=lambda: Ec2("small", 60))
    apply_ec2: Ec2 = dataclasses.field(default_factory=lambda: Ec2("small", 120))

    def __post_init__(self) -> None:
        validate_name("terraform root", self.name)
        object.__setattr__(self, "path", _root_path(self.path))
        for field in ("var_files", "plan_policy_statements", "apply_policy_statements"):
            value = getattr(self, field)
            if isinstance(value, str):
                raise TypeError(f"terraform root {self.name!r}: {field} is a list")
            object.__setattr__(self, field, tuple(value))
        object.__setattr__(self, "var_files", tuple(_root_path(v) for v in self.var_files))
        object.__setattr__(self, "env", dict(self.env))
        object.__setattr__(self, "secrets", dict(self.secrets))
        for key, arn in self.secrets.items():
            # upper-case, or Terraform's TF_TOKEN_<host> credential (host in lower case)
            named = re.fullmatch(r"[A-Z_][A-Z0-9_]*|TF_TOKEN_[A-Za-z0-9_]+", key)
            if not named or key == "TF_TOKEN_" or key in self.env or key in BASE_ENV:
                raise ValueError(
                    f"terraform root {self.name!r}: secret name {key!r} must be an upper-case "
                    "variable name (or TF_TOKEN_<host>) not also in env"
                )
            if key.startswith("TF_VAR_"):
                raise ValueError(
                    f"terraform root {self.name!r}: secret {key!r} would be a Terraform input "
                    "variable, and Terraform writes input variable values into the saved plan, "
                    "which every pipeline step can read. Pass provider credentials through the "
                    "provider's own environment variable instead"
                )
            if not _SECRET_ARN.fullmatch(arn):
                raise ValueError(
                    f"terraform root {self.name!r}: secret {key!r} must be a complete Secrets "
                    f"Manager secret ARN, got {arn!r}"
                )
        for field, keys in (("env", self.env), ("secrets", self.secrets)):
            steering = sorted(
                k for k in keys
                if (k.startswith(_RESERVED_PREFIXES) and k not in _ALLOWED_AWS) or k in _RESERVED_ENV
            )
            if steering:
                raise ValueError(
                    f"terraform root {self.name!r}: {field} may not set {steering}: they change "
                    "what init, plan or apply do, where state goes, or what the build log shows"
                )
        for field in ("plan_ec2", "apply_ec2"):
            if field == "plan_ec2" and self.plan_ec2 is None:
                continue
            if not isinstance(getattr(self, field), Ec2):
                raise TypeError(f"terraform root {self.name!r}: {field} must be an Ec2(...)")
        if not isinstance(self.allow_destroy, bool):
            if isinstance(self.allow_destroy, str) or not isinstance(self.allow_destroy, Sequence):
                raise TypeError(
                    f"terraform root {self.name!r}: allow_destroy must be True, False or a list of "
                    "resource addresses"
                )
            object.__setattr__(self, "allow_destroy", tuple(self.allow_destroy))
            for address in self.allow_destroy:
                if not isinstance(address, str):
                    raise TypeError(f"terraform root {self.name!r}: allow_destroy lists addresses, got {address!r}")
                # Matched exactly, so a pattern would only look as if it permitted something.
                if not address or address != address.strip() or "*" in address or not address.isprintable():
                    raise ValueError(
                        f"terraform root {self.name!r}: allow_destroy takes exact resource addresses, "
                        f"not {address!r}"
                    )

    @property
    def state_key(self) -> str:
        return f"{self.name}/terraform.tfstate"

    @property
    def environment(self) -> dict[str, str]:
        return {**BASE_ENV, **self.env}


def plan_prefix(root: TerraformRoot) -> str:
    """The root's objects in the plan bucket: ``<name>/<sha256>/tfplan`` and ``tfplan.json``."""
    return f"{root.name}/"


def _plan_object(root: TerraformRoot, sha_var: str, filename: str) -> str:
    return f'"s3://${PLAN_BUCKET_ENV}/{root.name}/${{{sha_var}}}/{filename}"'


def _require_hash(sha_var: str, what: str) -> str:
    """Fail unless the variable is exactly a SHA-256: it becomes part of an S3 key. A glob, not
    ``grep -x``, which matches line by line and so passes a hash followed by a newline and more."""
    msg = shlex.quote(f"{sha_var} is not the SHA-256 of {what}; refusing")
    return (
        f'case "${sha_var}" in *[!0123456789abcdef]*) false ;; *) [ "${{#{sha_var}}}" -eq 64 ] ;; esac '
        f"|| {{ echo {msg}; exit 1; }}"
    )


def init_command(root: TerraformRoot) -> str:
    """``init`` against the construct's state bucket and the committed provider lock file."""
    return " ".join(
        [
            "terraform init -input=false -no-color -lockfile=readonly",
            '-backend-config="bucket=$TF_STATE_BUCKET"',
            f"-backend-config={shlex.quote('key=' + root.state_key)}",
            '-backend-config="region=$AWS_REGION"',
            "-backend-config=use_lockfile=true",
            "-backend-config=encrypt=true",
        ]
    )


def backend_check(root: TerraformRoot) -> str:
    """Fail unless init configured the S3 backend on the pipeline's bucket and this root's key."""
    script = (
        "import json, os, sys\n"
        "hint = 'declare an empty S3 backend in the root: terraform {\\n  backend \"s3\" {}\\n}'\n"
        "try:\n"
        "    b = json.load(open('.terraform/terraform.tfstate')).get('backend') or {}\n"
        "except FileNotFoundError:\n"
        "    print('init configured no backend, so state would stay on this machine. ' + hint); sys.exit(1)\n"
        "c = b.get('config') or {}\n"
        "ok = (b.get('type') == 's3' and c.get('bucket') == os.environ['TF_STATE_BUCKET']\n"
        f"      and c.get('key') == {root.state_key!r} and not c.get('workspace_key_prefix'))\n"
        "if not ok:\n"
        "    print('init did not configure the S3 backend on the pipeline state bucket. ' + hint); sys.exit(1)\n"
    )
    return f"python3 -I -c {shlex.quote('exec(' + repr(script) + ')')}"


#: One line for the approver, counted as Terraform's own "Plan:" line counts (a replace is one add
#: and one destroy): ``infra: 3 to add, 1 to change, 0 to destroy (plan 1a2b3c4d5e6f)``.
_SUMMARY = r"""
import json, sys
plan = json.load(open(sys.argv[1]))
n = {"add": 0, "change": 0, "destroy": 0, "import": 0, "forget": 0, "move": 0}
for rc in plan.get("resource_changes", []):
    change = rc.get("change", {})
    actions = change.get("actions", [])
    n["add"] += "create" in actions
    n["change"] += "update" in actions
    n["destroy"] += "delete" in actions
    n["forget"] += "forget" in actions
    n["import"] += bool(change.get("importing"))
    n["move"] += bool(rc.get("previous_address"))
parts = [f"{n[k]} to {k}" for k in ("add", "change", "destroy")]
parts += [f"{n[k]} to {k}" for k in ("import", "forget", "move") if n[k]]
what = ", ".join(parts) if any(n.values()) else "no changes"
print(f"{sys.argv[2]}: {what} (plan {sys.argv[3][:12]})")
""".strip()


def plan_commands(root: TerraformRoot) -> list[str]:
    var_files = " ".join(f"-var-file={shlex.quote(v)}" for v in root.var_files)
    lock = shlex.quote(
        f"{root.path}: commit .terraform.lock.hcl (an empty file if the root has no providers)"
    )
    return [
        f"cd {shlex.quote(root.path)}",
        f"test -f .terraform.lock.hcl || {{ echo {lock}; exit 1; }}",
        # A committed errored.tfstate would be pushed to the backend by Deploy's failure handling.
        "test ! -e errored.tfstate || { echo 'errored.tfstate is committed; remove it'; exit 1; }",
        init_command(root),
        backend_check(root),
        f"terraform plan -input=false -no-color -lock-timeout=5m {var_files} -out={PLAN_FILE}".replace("  ", " "),
        f"terraform show -json {PLAN_FILE} > {PLAN_JSON}",
        # Not `| tee`: a pipe would hide a failing show.
        f"terraform show -no-color {PLAN_FILE} > {PLAN_TEXT}",
        f"cat {PLAN_TEXT}",
        # For the approval and Deploy: the plan's hash and what it does. An assignment fails
        # with its command substitution; `export VAR=$(...)` would not.
        f"{PLAN_SHA256_VAR}=$(sha256sum {PLAN_FILE})",
        f'{PLAN_SHA256_VAR}="${{{PLAN_SHA256_VAR}%% *}}"; export {PLAN_SHA256_VAR}',
        f'test "${{#{PLAN_SHA256_VAR}}}" -eq 64',
        (
            f"{PLAN_SUMMARY_VAR}=$(python3 -I -c {shlex.quote('exec(' + repr(_SUMMARY) + ')')} "
            f'{PLAN_JSON} {shlex.quote(root.name)} "${PLAN_SHA256_VAR}")'
        ),
        f"export {PLAN_SUMMARY_VAR}",
        f'echo "${PLAN_SUMMARY_VAR}"',
        # For an approval brief: what the plan does without any of its values, so it may go
        # into the artifact. Written whether or not the pipeline asks for a brief.
        digest_command(PLAN_JSON, root.name, PLAN_SHA256_VAR),
        # The saved plan and its JSON carry the prior state and sensitive values in clear text:
        # they go to the plan bucket, which only this root's Plan, plan check and Deploy reach,
        # and never into the artifact. Deploy and the plan check fetch them by this hash.
        _require_hash(PLAN_SHA256_VAR, "the saved plan"),
        f"aws s3 cp --only-show-errors {PLAN_FILE} {_plan_object(root, PLAN_SHA256_VAR, PLAN_FILE)}",
        f"aws s3 cp --only-show-errors {PLAN_JSON} {_plan_object(root, PLAN_SHA256_VAR, PLAN_JSON)}",
        f"rm -f {PLAN_FILE} {PLAN_JSON}",
        # Providers are re-fetched at apply against the lock file; keep the artifact small.
        "rm -rf .terraform",
    ]


#: Exit 0 only when the saved plan (JSON on stdin) changes nothing: every resource and output
#: change is a no-op (or a data source read), and nothing is imported or moved. A move (a ``moved``
#: block) is a no-op with a ``previous_address``: only an apply records the new address in the state.
#: Anything else, including JSON that does not parse, exits 1, so Deploy applies as before.
_NOTHING_TO_APPLY = r"""
import json, sys
try:
    plan = json.load(sys.stdin)
except ValueError:
    sys.exit(1)
if "format_version" not in plan:
    sys.exit(1)
resources = [set(rc.get("change", {}).get("actions", [])) for rc in plan.get("resource_changes", [])]
outputs = [set(oc.get("actions", [])) for oc in (plan.get("output_changes") or {}).values()]
quiet = all(a <= {"no-op", "read"} for a in resources) and all(a <= {"no-op"} for a in outputs)
imports = any(rc.get("change", {}).get("importing") for rc in plan.get("resource_changes", []))
moves = any(rc.get("previous_address") for rc in plan.get("resource_changes", []))
sys.exit(0 if quiet and not imports and not moves else 1)
""".strip()


def apply_commands(root: TerraformRoot) -> list[str]:
    """Exactly: into the root, re-initialise, apply the saved plan.

    A plan that changes nothing is not applied. Applying it would only write state again (with
    whatever refresh found), which makes every other run's saved plan stale: two runs queued
    behind one approval would then always fail the second one's Deploy.
    """
    mismatch = shlex.quote(
        f"{PLAN_FILE} is not the plan this execution made and the approver saw; refusing to apply"
    )
    stale = shlex.quote(
        "apply failed. 'Saved plan is stale' means another run changed the state since this plan: "
        "release again to plan afresh"
    )
    nothing = shlex.quote(
        f"{root.name}: the approved plan changes nothing, so it is not applied (state left as it is)"
    )
    return [
        f"cd {shlex.quote(root.path)}",
        # Exactly the plan this execution made and the approver saw: its hash came from Plan
        # through CodePipeline, and the file from the plan bucket, not the artifact bucket.
        _require_hash(APPROVED_PLAN_ENV, "the approved plan"),
        f"rm -f {PLAN_FILE}",
        f"aws s3 cp --only-show-errors {_plan_object(root, APPROVED_PLAN_ENV, PLAN_FILE)} {PLAN_FILE}",
        (
            f'test -n "${APPROVED_PLAN_ENV}" && test "$(sha256sum {PLAN_FILE} | cut -d " " -f 1)" = '
            f'"${APPROVED_PLAN_ENV}" || {{ echo {mismatch}; exit 1; }}'
        ),
        init_command(root),
        backend_check(root),
        # Only an errored.tfstate written by this apply may be pushed.
        "rm -f errored.tfstate",
        (
            "rc=0; "
            f"if terraform show -json {PLAN_FILE} | python3 -I -c {shlex.quote('exec(' + repr(_NOTHING_TO_APPLY) + ')')}; "
            f"then echo {nothing}; else "
            f"terraform apply -input=false -no-color -lock-timeout=5m {PLAN_FILE} || rc=$?; "
            # A failed state write leaves the real state in errored.tfstate, on this machine only.
            'if [ "$rc" -ne 0 ] && [ -f errored.tfstate ]; then '
            "terraform state push errored.tfstate && echo 'pushed errored.tfstate to the backend'; fi; "
            f'if [ "$rc" -ne 0 ]; then echo {stale}; fi; '
            "fi; "
            '[ "$rc" -eq 0 ]'
        ),
    ]


#: Reads the plan JSON; prints a summary; fails on deletes/replaces unless allowed: argv[2] is
#: JSON, true (any), false (none) or the list of addresses that may go.
_DESTROY_CHECK = r"""
import json, sys
plan = json.load(open(sys.argv[1]))
allow = json.loads(sys.argv[2])
if "format_version" not in plan or not isinstance(plan.get("resource_changes", []), list):
    print("not a Terraform plan JSON")
    sys.exit(1)
counts, destroys, refused, forgets = {}, [], [], []
for rc in plan.get("resource_changes", []):
    actions = rc.get("change", {}).get("actions", [])
    key = "replace" if set(actions) >= {"delete", "create"} else "+".join(actions)
    counts[key] = counts.get(key, 0) + 1
    if "delete" in actions:
        ok = allow is True or (isinstance(allow, list) and rc.get("address") in allow)
        destroys.append(f"{key}: {rc.get('address')}" + (" (allowed)" if ok else ""))
        if not ok:
            refused.append(rc.get("address"))
    if "forget" in actions:
        forgets.append(f"FORGET (removed from state, left running): {rc.get('address')}")
print("plan summary:", ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "no changes")
for d in destroys + forgets:
    print("  " + d)
if refused:
    print(f"{len(refused)} resource(s) would be deleted or replaced without permission; if that is "
          "intended, list exactly these addresses in allow_destroy")
    sys.exit(1)
""".strip()


def plan_check_commands(root: TerraformRoot, plan_dir: str) -> list[str]:
    plan_json = shlex.quote(posixpath.join(plan_dir, PLAN_JSON))
    allowed = root.allow_destroy if isinstance(root.allow_destroy, bool) else list(root.allow_destroy)
    allow = shlex.quote(json.dumps(allowed))
    return [
        # The plan JSON this execution's Plan made, fetched by the hash Plan exported.
        _require_hash(CHECK_PLAN_ENV, "this execution's plan"),
        f"rm -f {plan_json}",
        f"aws s3 cp --only-show-errors {_plan_object(root, CHECK_PLAN_ENV, PLAN_JSON)} {plan_json}",
        # First: Checkov exits 0 on a missing or unreadable file.
        f"python3 -I -c {shlex.quote('exec(' + repr(_DESTROY_CHECK) + ')')} {plan_json} {allow}",
        # --repo-root-for-plan-enrichment: the checkout is in the plan artifact, so reviewed
        # inline `#checkov:skip=` comments apply to the plan as they do to the static gate.
        *checkov_commands(
            plan_dir,
            shlex.quote(plan_dir),
            f"-f {plan_json} --framework terraform_plan "
            f"--repo-root-for-plan-enrichment {shlex.quote(plan_dir)}",
        ),
    ]


def secrets_buildspec(root: TerraformRoot) -> dict:
    """The buildspec ``env`` block that hands the root's secrets to the build. Given here, not as
    CodeBuild project variables: for those, CDK adds its own grant on ``<arn>*`` (and KMS
    decrypt on every key of another account), wider than ``secrets_policy``."""
    return {"env": {"secrets-manager": dict(sorted(root.secrets.items()))}} if root.secrets else {}


def secrets_policy(root: TerraformRoot) -> list[iam.PolicyStatement]:
    """Read access to exactly this root's provider secrets."""
    if not root.secrets:
        return []
    return [
        iam.PolicyStatement(
            actions=["secretsmanager:GetSecretValue"],
            resources=sorted({secret_base_arn(a) for a in root.secrets.values()}),
        )
    ]


def plan_bucket_policy(bucket_arn: str, root: TerraformRoot, *, write: bool) -> list[iam.PolicyStatement]:
    """Plan writes this root's saved plans; the plan check and Deploy read them. Nothing else."""
    return [
        iam.PolicyStatement(
            actions=["s3:PutObject"] if write else ["s3:GetObject"],
            resources=[f"{bucket_arn}/{plan_prefix(root)}*"],
        )
    ]


def state_policy(bucket_arn: str, root: TerraformRoot, *, write_state: bool) -> list[iam.PolicyStatement]:
    """Plan: read state, hold the lock. Apply: also write state. Nothing else in the bucket."""
    key = f"{bucket_arn}/{root.state_key}"
    statements = [
        # No prefix condition: Terraform lists with prefix=env:/, and a HeadObject on a missing
        # state key needs ListBucket to get 404 (first run) instead of 403. The bucket holds only
        # this pipeline's state.
        iam.PolicyStatement(actions=["s3:ListBucket"], resources=[bucket_arn]),
        iam.PolicyStatement(actions=["s3:GetObject"], resources=[key]),
        iam.PolicyStatement(
            actions=["s3:GetObject", "s3:PutObject", "s3:DeleteObject"], resources=[f"{key}.tflock"]
        ),
    ]
    if write_state:
        statements.append(iam.PolicyStatement(actions=["s3:PutObject"], resources=[key]))
    return statements
