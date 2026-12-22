"""The GitHub Actions workflow runs the same commands as the CodeBuild checks in ci/ci_stack.py."""

import re
from pathlib import Path

import pytest

from ci.ci_stack import CI_GATES

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/ci.yml"
VENV = 'python -m venv .venv && echo "$PWD/.venv/bin" >> "$GITHUB_PATH"'
#: ec2-smoke tests CodeBuild's own image, so it can only run there.
ON_ACTIONS = [g for g in CI_GATES if g.name != "ec2-smoke"]


def jobs() -> dict[str, str]:
    """Each job's text by name, without a YAML parser (none is a declared test dependency)."""
    body = WORKFLOW.read_text().split("\njobs:\n", 1)[1]
    parts = re.split(r"^  ([a-z-]+):\n", body, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def test_one_job_per_check():
    assert set(jobs()) == {g.name for g in ON_ACTIONS}


@pytest.mark.parametrize("gate", ON_ACTIONS, ids=lambda g: g.name)
def test_each_job_runs_its_checks_commands(gate):
    runs = re.findall(r"^      - run: (.+)$", jobs()[gate.name], re.MULTILINE)
    assert runs == [VENV, *gate.install, *gate.commands]


def test_the_token_is_read_only_and_actions_are_pinned_by_commit():
    text = WORKFLOW.read_text()
    assert re.findall(r"^ *permissions:\n((?: +.+\n)+)", text, re.MULTILINE) == ["  contents: read\n"]
    assert "pull_request_target" not in text and "secrets." not in text
    uses = re.findall(r"uses: (\S+)", text)
    assert uses and all(re.fullmatch(r"actions/[a-z-]+@[0-9a-f]{40}", u) for u in uses)
