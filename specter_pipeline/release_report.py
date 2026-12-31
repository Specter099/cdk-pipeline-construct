"""The release gate, report only: could this deploy have gone out without asking a person?

``DeployStep(..., release_report=True)`` adds ``Judge-release`` to the Gates stage. It compares what
this run would deploy with what is live (``pipeline_change/release.py``) and says so in two places:

* one line in the approval message and the console;
* the commit status ``specter/release-gate`` on the deployed commit, which adds the other half of
  the rule: a person merged everything in this deploy (``commit_status/handler.py``).

**Nothing acts on either.** Every deploy waits for its approval as before. The step cannot fail the
pipeline, cannot approve, and may only read the stacks and alarms it judges.
"""

from __future__ import annotations

import shlex
from collections.abc import Sequence
from pathlib import Path

import aws_cdk as cdk
from aws_cdk import aws_iam as iam

from .gate import SNAPSHOT_DIR, snapshot_commands
from .integrity import check_command
from .terraform import PLAN_SUMMARY_VAR

JUDGE_ACTION = "Judge-release"
#: ``clear: ...`` or ``hold: ...``. The commit status reads it from the action's variables.
VERDICT_VAR = "RELEASE_VERDICT"
REPORT_PREFIX = "Release gate (report only), changes in AWS: "

_HERE = Path(__file__).resolve().parent / "pipeline_change"
_OUT = "/tmp/release-verdict"  # nosec B108 (one build's own container)
_UNKNOWN = "hold: could not judge it"


def _script() -> str:
    """``release.py`` with ``compare.py`` as the module it imports; the checkout is on no path."""
    return "\n".join(
        [
            "import sys, types",
            "compare = sys.modules['compare'] = types.ModuleType('compare')",
            f"exec({(_HERE / 'compare.py').read_text()!r}, compare.__dict__)",
            f"exec({(_HERE / 'release.py').read_text()!r})",
        ]
    )


def judge_commands(stacks: Sequence[str], alarms: Sequence[str]) -> list[str]:
    """What ``Judge-release`` runs after the prelude. No command can fail the build."""
    judge = shlex.join(["python3", "-I", "-c", _script(), SNAPSHOT_DIR, _OUT, ",".join(stacks), ",".join(alarms)])
    return [
        f"rm -f {_OUT}",
        # In a subshell: what these refuse with is `exit`.
        "\n".join(["(", *(f"{c} || exit 1" for c in [*snapshot_commands("."), check_command(SNAPSHOT_DIR), judge]),
                   ") || echo 'could not judge this deploy'"]),
        f"{VERDICT_VAR}=$(cat {_OUT} 2>/dev/null) || true",
        f'[ -n "${VERDICT_VAR}" ] || {VERDICT_VAR}={shlex.quote(_UNKNOWN)}',
        f"export {VERDICT_VAR}",
        f'{PLAN_SUMMARY_VAR}={shlex.quote(REPORT_PREFIX)}"${VERDICT_VAR}"',
        f"export {PLAN_SUMMARY_VAR}",
        f'echo "${PLAN_SUMMARY_VAR}"',
    ]


def read_stacks_statement(stack: cdk.Stack, names: Sequence[str]) -> iam.PolicyStatement:
    return iam.PolicyStatement(
        actions=["cloudformation:DescribeStacks", "cloudformation:GetTemplate"],
        resources=[stack.format_arn(service="cloudformation", resource="stack", resource_name=f"{n}/*") for n in names],
    )
