"""An approval brief for a Terraform plan, written by Claude on Amazon Bedrock.

``StandardPipeline(..., approval_brief=True)`` adds two things to a Terraform pipeline:

* ``Plan-<name>`` also writes ``tfplan.digest.json`` into its artifact: resource addresses,
  types, actions and the names of changed attributes, with a risk floor set by fixed rules. No
  attribute values and no state, so unlike the plan JSON it may sit in the artifact bucket.
* ``Brief-<name>`` (Gates stage, Lambda compute) reads that digest and nothing else, asks Claude
  for a short brief and exports it: ``TF_PLAN_BRIEF`` (one line of JSON, which the approval
  console renders) and ``TF_PLAN_BRIEF_LINE`` (one line in the approval message and email).

What it is not: a gate. The step never fails the pipeline; without model access the brief says
``unavailable`` and carries the digest's facts. Its role can call one Bedrock model and nothing
else. It cannot read the saved plan, the state, or approve anything. The brief names the plan's
hash, and ``Deploy-<name>`` applies only the plan with that hash, so what was briefed is what is
applied.
"""

from __future__ import annotations

import pathlib
import re
import shlex

import aws_cdk as cdk
from aws_cdk import aws_iam as iam

#: Written by ``Plan-<name>`` next to the root's configuration, inside the plan artifact.
DIGEST_FILE = "tfplan.digest.json"

#: Exported by ``Brief-<name>``: the brief as JSON, and its one-line form.
BRIEF_VAR = "TF_PLAN_BRIEF"
BRIEF_LINE_VAR = "TF_PLAN_BRIEF_LINE"
#: ``Brief-<name>`` gets Plan's hash under this name: a digest of any other plan is refused.
BRIEF_PLAN_ENV = "TF_BRIEF_PLAN_SHA256"
BRIEF_MODEL_ENV = "TF_BRIEF_MODEL"

#: Claude Opus 5.5 through the US cross-region inference profile.
DEFAULT_BRIEF_MODEL = "us.anthropic.claude-opus-5-5"
#: The Anthropic SDK with its Bedrock client, pinned like every other tool the pipeline installs.
ANTHROPIC_SDK = "anthropic[bedrock]==2.17.0"

_HERE = pathlib.Path(__file__).parent / "plan_brief"
_MODEL = re.compile(r"(?:(?P<geo>[a-z]{2,6})\.)?(?P<base>anthropic\.[a-z0-9][a-z0-9.:-]*)")
_OUT_JSON, _OUT_LINE = "/tmp/brief.json", "/tmp/brief.txt"


def _inline(script: str) -> str:
    """``python3 -I -c`` running a script of this package: the checkout is never on its path."""
    source = (_HERE / script).read_text()
    return f"python3 -I -c {shlex.quote('exec(' + repr(source) + ')')}"


def validate_model(model: str) -> str:
    if not isinstance(model, str) or not _MODEL.fullmatch(model):
        raise ValueError(
            "brief_model must be an Anthropic model on Amazon Bedrock: an inference profile such "
            f"as {DEFAULT_BRIEF_MODEL!r} or a model ID such as 'anthropic.claude-opus-5-5', got {model!r}"
        )
    return model


def digest_command(plan_json: str, root_name: str, sha_var: str) -> str:
    """For Plan: write the digest beside the plan. A digest that cannot be made is left empty
    (the brief then says so); it is never the reason a plan fails."""
    return (
        f'{_inline("digest.py")} {plan_json} {shlex.quote(root_name)} "${sha_var}" > {DIGEST_FILE} '
        f"|| {{ echo 'could not digest the plan; the approval brief will be unavailable'; : > {DIGEST_FILE}; }}"
    )


def brief_commands(root_path: str, root_name: str) -> list[str]:
    """Exactly what ``Brief-<name>`` runs after the Python prelude. No command can fail the build."""
    digest = shlex.quote(f"{root_path}/{DIGEST_FILE}")
    failed = json_failed(root_name)
    return [
        (
            f"pip install -q {shlex.quote(ANTHROPIC_SDK)} "
            "|| echo 'could not install the Anthropic SDK; the brief will be unavailable'"
        ),
        f"rm -f {_OUT_JSON} {_OUT_LINE}",
        f"{_inline('write.py')} {digest} {_OUT_JSON} {_OUT_LINE} || true",
        f"{BRIEF_VAR}=$(cat {_OUT_JSON} 2>/dev/null) || true",
        f'[ -n "${BRIEF_VAR}" ] || {BRIEF_VAR}={shlex.quote(failed)}',
        f"export {BRIEF_VAR}",
        f"{BRIEF_LINE_VAR}=$(cat {_OUT_LINE} 2>/dev/null) || true",
        f'[ -n "${BRIEF_LINE_VAR}" ] || {BRIEF_LINE_VAR}={shlex.quote(f"{root_name} brief: unavailable")}',
        f"export {BRIEF_LINE_VAR}",
    ]


def json_failed(root_name: str) -> str:
    return (
        '{"reason":"the brief step did not finish","root":"' + root_name + '","status":"unavailable","v":1}'
    )


def bedrock_policy(model: str) -> list[iam.PolicyStatement]:
    """Invoke exactly this model: its inference profile here, and the model behind it wherever
    the profile routes (only when called through that profile)."""
    m = _MODEL.fullmatch(validate_model(model))
    assert m
    base = m.group("base")
    aws = cdk.Aws
    if not m.group("geo"):
        return [
            iam.PolicyStatement(
                actions=["bedrock:InvokeModel"],
                resources=[f"arn:{aws.PARTITION}:bedrock:{aws.REGION}::foundation-model/{base}"],
            )
        ]
    profile = f"arn:{aws.PARTITION}:bedrock:{aws.REGION}:{aws.ACCOUNT_ID}:inference-profile/{model}"
    return [
        iam.PolicyStatement(actions=["bedrock:InvokeModel"], resources=[profile]),
        iam.PolicyStatement(
            actions=["bedrock:InvokeModel"],
            resources=[f"arn:{aws.PARTITION}:bedrock:*::foundation-model/{base}"],
            conditions={"StringEquals": {"bedrock:InferenceProfileArn": profile}},
        ),
    ]
