"""This repo's own CI stack: PR checks and a history backup, least privilege, the EC2 smoke check on EC2."""

import json

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Annotations, Match, Template

from ci.ci_stack import CI_GATES, HISTORY_BACKUP, NAME_PREFIX, REPO, LibraryCiStack
from specter_pipeline import testing as c
from specter_pipeline.compute import EC2_IMAGE

CONN = "arn:aws:codeconnections:us-east-1:000000000000:connection/abc"


TOPIC = f"arn:aws:sns:us-east-1:{'0' * 12}:alerts"


def _stack(**kwargs):
    return LibraryCiStack(cdk.App(), "Ci", connection_arn=CONN,
                          env=cdk.Environment(account="0" * 12, region="us-east-1"), **kwargs)


@pytest.fixture(scope="module")
def tpl():
    return Template.from_stack(_stack(alarm_topic_arn=TOPIC))


def test_one_pr_check_per_gate_and_the_history_backup_and_nothing_else(tpl):
    names = {r["Properties"]["Name"] for r in c.projects(tpl).values()}
    assert names == {f"{NAME_PREFIX}-pr-{g.name}" for g in CI_GATES} | {f"{NAME_PREFIX}-history-backup"}
    assert not tpl.find_resources("AWS::CodePipeline::Pipeline")


def test_pr_checks_are_least_privilege(tpl):
    c.assert_pr_checks(tpl, CI_GATES, NAME_PREFIX, connection_arn=CONN)
    c.assert_pr_roles_least_privilege(tpl, NAME_PREFIX)
    c.assert_no_wildcard_resources(tpl)


def test_only_the_smoke_check_is_on_ec2(tpl):
    c.assert_lambda_compute(tpl, [f"{NAME_PREFIX}-pr-ec2-smoke"])
    (smoke,) = [r["Properties"] for r in c.projects(tpl).values()
                if r["Properties"]["Name"].endswith("-pr-ec2-smoke")]
    assert smoke["Environment"]["Image"] == EC2_IMAGE.image_id
    cmds = json.loads(smoke["Source"]["BuildSpec"])["phases"]["build"]["commands"]
    assert any("Python 3" in x and "3\\.12" in x for x in cmds)
    assert any("^v22" in x for x in cmds)


def test_the_smoke_check_rejects_the_wrong_interpreters(tmp_path):
    """The smoke assertions, run for real against stand-in python and node."""
    import shutil
    import subprocess

    if shutil.which("bash") is None:
        pytest.skip("needs bash")
    (smoke,) = [g for g in CI_GATES if g.name == "ec2-smoke"]
    checks = smoke.commands[:2]
    bin_ = tmp_path / "bin"
    bin_.mkdir()

    def run(py, node):
        (bin_ / "python").write_text(f"#!/bin/sh\necho 'Python {py}'\n")
        (bin_ / "node").write_text(f"#!/bin/sh\necho 'v{node}'\n")
        for f in bin_.iterdir():
            f.chmod(0o755)
        return subprocess.run(["bash", "-ec", "\n".join(checks)], check=False, capture_output=True,
                              text=True, env={"PATH": f"{bin_}:/usr/bin:/bin"}).returncode

    assert run("3.12.15", "22.22.0") == 0
    assert run("3.14.9", "22.22.0") != 0
    assert run("3.12.15", "24.1.0") != 0


def _install(gate_name):
    (gate,) = [g for g in CI_GATES if g.name == gate_name]
    return gate.install


def test_the_audit_upgrades_the_venvs_own_pip_first():
    install = _install("dependency-audit")
    assert install[0] == "python -m pip install --upgrade pip"


def test_the_audit_skips_only_the_two_docutils_advisories():
    (audit,) = [g for g in CI_GATES if g.name == "dependency-audit"]
    assert audit.commands == [
        "pip-audit --skip-editable --ignore-vuln CVE-2026-144963 --ignore-vuln CVE-2026-144966"
    ]


def test_every_gate_installs_with_the_exact_versions():
    for gate in CI_GATES:
        for cmd in gate.install:
            if "requirements-dev.txt" in cmd:
                assert "-c constraints-dev.txt" in cmd, gate.name


def test_lint_covers_the_whole_repo():
    (lint,) = [g for g in CI_GATES if g.name == "lint"]
    assert lint.commands == ["ruff check ."]


def test_lint_installs_only_the_pinned_ruff():
    import re
    from pathlib import Path

    assert _install("lint") == ["pip install ruff -c constraints-dev.txt"]
    pins = Path(__file__).parent.parent.joinpath("constraints-dev.txt").read_text()
    assert re.search(r"^ruff==\d", pins, re.MULTILINE), "constraints-dev.txt must pin ruff"


def test_the_suite_runs_in_parallel():
    (tests,) = [g for g in CI_GATES if g.name == "tests"]
    assert tests.commands == ["pytest -q -n auto"]
    # on Lambda's largest size, where -n auto finds the most vCPUs; EC2 bills whole minutes
    assert tests.ec2 is None and tests.memory_gb == 10


def test_the_checks_carry_the_cost_tag(tpl):
    tagged = [r for r in c.projects(tpl).values()
              if {"Key": "specter:pipeline", "Value": NAME_PREFIX} in r["Properties"].get("Tags", [])]
    assert len(tagged) == len(CI_GATES) + 1


# --- the history backup (this repo has no pipeline to carry it) ----------------------------------


def test_the_history_backup_runs_daily_and_can_only_put_under_this_repos_prefix(tpl):
    ((project_id, project),) = [(k, r["Properties"]) for k, r in c.projects(tpl).items()
                                if r["Properties"]["Name"].endswith("-history-backup")]
    env = {v["Name"]: v["Value"] for v in project["Environment"]["EnvironmentVariables"]}
    assert env["SOURCE_BACKUP_BUCKET"] == HISTORY_BACKUP.bucket
    assert env["SOURCE_BACKUP_PREFIX"] == f"pipeline-history/{REPO}/"
    assert project["Triggers"] == {"Webhook": False}  # the schedule only, never a push or a pull request
    (rule,) = [r["Properties"] for r in tpl.find_resources("AWS::Events::Rule").values()
               if "ScheduleExpression" in r["Properties"]]
    assert rule["ScheduleExpression"] == HISTORY_BACKUP.history_schedule
    assert rule["Targets"][0]["Arn"] == {"Fn::GetAtt": [project_id, "Arn"]}
    s3 = [s for p in tpl.find_resources("AWS::IAM::Policy").values()
          for s in p["Properties"]["PolicyDocument"]["Statement"] if "s3:" in json.dumps(s["Action"])]
    (put,) = s3
    assert put["Action"] == "s3:PutObject"
    assert f"{HISTORY_BACKUP.bucket}/pipeline-history/{REPO}/*" in json.dumps(put["Resource"])


def test_a_failed_history_backup_is_sent_to_the_alarm_topic(tpl):
    (rule,) = [r["Properties"] for r in tpl.find_resources("AWS::Events::Rule").values()
               if "history" in json.dumps(r["Properties"].get("Description", "")) and "EventPattern" in r["Properties"]]
    assert [t["Arn"] for t in rule["Targets"]] == [TOPIC]
    assert not tpl.find_resources("AWS::SNS::Topic")


def test_without_an_alarm_topic_synth_says_that_nobody_hears_a_failure():
    stack = _stack()
    found = Annotations.from_stack(stack).find_warning("*", Match.string_like_regexp("alarm_topic_arn"))
    assert len(found) == 1


def test_no_github_actions_workflow_backs_up_the_repo():
    from pathlib import Path

    workflows = Path(__file__).parent.parent / ".github" / "workflows"
    assert not [p.name for p in workflows.glob("*.y*ml") if "backup" in p.read_text().lower()]
