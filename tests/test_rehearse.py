"""Rehearsal: a repo's PR checks on the machine at hand, with the commands the PR projects run."""

import json
import os
import subprocess
from pathlib import Path

import pytest
from aws_cdk import aws_iam as iam
from test_assembly import ASM_GATES, asm_build
from test_ci_stack import _stack
from test_pipeline import GATES, build

from ci.ci_stack import CI_GATES, NAME_PREFIX
from specter_pipeline import Arch, Assembly, Ec2, Gate, Runtime
from specter_pipeline import rehearse as r
from specter_pipeline import testing as c
from specter_pipeline.usage import USAGE_MARK

ASSEMBLY = Assembly(install=["pip install -r requirements.txt"])
isolated = pytest.mark.skipif(not r.can_isolate(), reason="needs Linux user namespaces")


def project_commands(template, prefix: str) -> dict[str, list[str]]:
    return {
        res["Properties"]["Name"].split("-pr-", 1)[1]: c._buildspec_commands(res["Properties"])
        for res in c.pr_projects(template, prefix).values()
    }


def planned(gates, **kw) -> dict[str, list[str]]:
    kw = {"arch": Arch.ARM64, "ec2_as_lambda": False, **kw}
    return {p.name: list(p.commands) for p in r.plan(gates, **kw) if not p.skipped}


# --- the rehearsal runs what the PR check runs ---------------------------------------------------


def test_this_repos_rehearsal_is_its_pr_checks_command_for_command():
    from aws_cdk.assertions import Template

    assert planned(CI_GATES) == project_commands(Template.from_stack(_stack()), NAME_PREFIX)


def test_a_pipelines_rehearsal_is_its_pr_checks_command_for_command():
    assert planned(GATES) == project_commands(build(), "demo")


def test_an_assembly_gate_builds_the_assembly_first_like_its_pr_check():
    assert planned(ASM_GATES, assembly=ASSEMBLY) == project_commands(asm_build(), "demo")


def test_with_the_usage_report_too():
    assert planned(ASM_GATES, assembly=ASSEMBLY, usage_report=True) == project_commands(
        asm_build(usage_report=True), "demo"
    )


def test_the_tools_are_downloaded_for_this_machine_and_an_ec2_gate_needs_no_pyenv():
    gate = Gate("t", ["true"], Runtime.PYTHON_NODE, ec2=Ec2("small", 15))
    (x86,) = r.plan([gate], arch=Arch.X86_64)
    (arm,) = r.plan([gate], arch=Arch.ARM64)
    assert any("linux-x64.tar.gz" in cmd for cmd in x86.commands)
    assert any("linux-arm64.tar.gz" in cmd for cmd in arm.commands)
    assert not any("pyenv" in cmd.lower() for cmd in x86.commands)
    assert x86.memory_gb is None, "an EC2 gate has no Lambda size to fit"


def test_gates_that_cannot_be_rehearsed_say_why():
    allowed = iam.PolicyStatement(actions=["access-analyzer:CheckNoPublicAccess"], resources=["*"])
    gates = [
        Gate("deploy-only", ["true"], policy_statements=[iam.PolicyStatement(actions=["s3:Get*"], resources=["*"])]),
        Gate("analyzer", ["true"], policy_statements=[allowed], pull_request=True),
        Gate("scan", ["ls cdk.out"], uses_assembly=True),
    ]
    why = {p.name: p.skipped for p in r.plan(gates)}
    assert "pull requests" in why["deploy-only"]
    assert "AWS" in why["analyzer"]
    assert "--assembly" in why["scan"]


# --- the script ----------------------------------------------------------------------------------


def _sh(commands, cwd) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", "-c", r.script(commands, str(cwd))], capture_output=True, text=True, check=False)


def test_the_script_stops_at_the_first_failing_command_and_names_it(tmp_path):
    done = _sh(["echo one", "false", "echo three"], tmp_path)
    assert done.returncode == 1
    assert "one" in done.stdout and "three" not in done.stdout.replace("echo three", "")
    assert done.stdout.strip().endswith("[rehearse] failed command 2")


def test_a_command_that_ends_the_shell_itself_is_named_too(tmp_path):
    done = _sh(["true", 'true || { echo no; exit 1; }', "false || { echo gone; exit 7; }"], tmp_path)
    assert done.returncode == 7
    assert done.stdout.strip().endswith("[rehearse] failed command 3")


def test_commands_share_one_shell_as_in_codebuild(tmp_path):
    done = _sh(["export A=1", "B=2", 'test "$A$B" = 12', "cd /", "pwd"], tmp_path)
    assert done.returncode == 0 and done.stdout.strip().endswith("/")


def test_a_passing_script_says_nothing_about_failure(tmp_path):
    assert "failed command" not in _sh(["true"], tmp_path).stdout


# --- the environment -----------------------------------------------------------------------------


def test_a_rehearsed_gate_has_no_aws_credentials_and_no_outer_venv():
    base = {"AWS_ACCESS_KEY_ID": "x", "AWS_PROFILE": "p", "VIRTUAL_ENV": "/v", "PYTHONPATH": "/p",
            "PATH": "/bin", "HTTPS_PROXY": "http://proxy", "HOME": "/root"}
    env = r.environment({"CI": "true"}, base)
    assert env == {"PATH": "/bin", "HTTPS_PROXY": "http://proxy", "HOME": "/tmp", "CI": "true"}


# --- the source ----------------------------------------------------------------------------------


@pytest.fixture
def repo(tmp_path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()

    def git(*args):
        subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com",
                        "-c", "commit.gpgsign=false", *args], check=True, capture_output=True)

    git("init", "-q")
    (root / "kept.txt").write_text("committed\n")
    (root / "gone.txt").write_text("committed\n")
    (root / ".gitignore").write_text("ignored.txt\n")
    git("add", ".")
    git("commit", "-q", "-m", "first")
    (root / "kept.txt").write_text("edited\n")
    (root / "new.txt").write_text("untracked\n")
    (root / "ignored.txt").write_text("secret\n")
    (root / "gone.txt").unlink()
    return root


def test_the_source_is_head_what_a_push_would_send(repo, tmp_path):
    clone = r.clone_source(repo, tmp_path / "a")
    assert (clone / "kept.txt").read_text() == "committed\n"
    assert (clone / "gone.txt").exists()
    assert not (clone / "new.txt").exists() and not (clone / "ignored.txt").exists()


def test_the_working_tree_adds_uncommitted_changes_but_never_ignored_files(repo, tmp_path):
    clone = r.clone_source(repo, tmp_path / "b", working_tree=True)
    assert (clone / "kept.txt").read_text() == "edited\n"
    assert (clone / "new.txt").read_text() == "untracked\n"
    assert not (clone / "gone.txt").exists()
    assert not (clone / "ignored.txt").exists()


# --- a real run ----------------------------------------------------------------------------------


@isolated
def test_a_run_is_measured_and_sees_a_private_tmp_and_the_source(repo, tmp_path):
    clone = r.clone_source(repo, tmp_path / "c")
    marker = Path("/tmp") / f"rehearse-leak-{os.getpid()}"
    burn = "python3 -c \"x = bytearray(200 * 1024 * 1024); import time; t = time.time()\nwhile time.time() - t < 2: pass\""
    passed = r.run(
        r.Rehearsal("ok", ("test \"$HOME\" = /tmp", "test -f kept.txt", f"touch {marker}", "test \"$WHO\" = me", burn),
                    {"WHO": "me"}, 4),
        clone, tmp_path,
    )
    assert passed.passed, Path(passed.log).read_text()
    assert not marker.exists(), "the gate wrote to the real /tmp"
    assert 150 <= passed.peak_mb <= 1500
    assert passed.seconds >= 2 and passed.cpu_seconds >= 1
    assert "try 2 GB" in passed.hint


@isolated
def test_a_failed_run_names_its_command_and_keeps_its_log(repo, tmp_path):
    clone = r.clone_source(repo, tmp_path / "d")
    failed = r.run(r.Rehearsal("bad", ("echo before", "ls /nowhere", "echo after"), {}, 2), clone, tmp_path)
    assert failed.passed is False and failed.failed_command == "ls /nowhere"
    assert "before" in Path(failed.log).read_text() and failed.hint == ""


def test_a_skipped_gate_is_not_run(tmp_path):
    result = r.run(r.Rehearsal("x", skipped="why"), tmp_path, tmp_path)
    assert result.passed is None and result.skipped == "why"


# --- the command ---------------------------------------------------------------------------------


@isolated
def test_the_command_fails_when_a_check_fails_and_writes_json(repo, tmp_path, monkeypatch, capsys):
    (repo / "gates.py").write_text(
        "from specter_pipeline import Gate, Runtime\n"
        "GATES = [Gate('good', ['test -f kept.txt'], Runtime.NODE), Gate('bad', ['false'], Runtime.NODE)]\n"
    )
    monkeypatch.chdir(repo)
    monkeypatch.syspath_prepend(str(repo))
    out = tmp_path / "out.json"
    assert r.main(["gates:GATES", "--working-tree", "--json", str(out), "--logs", str(tmp_path / "logs")]) == 1
    rows = {row["name"]: row for row in json.loads(out.read_text())}
    assert rows["good"]["passed"] is True and rows["bad"]["passed"] is False
    assert rows["bad"]["failed_command"] == "false"
    assert "1 of 2 checks passed" in capsys.readouterr().out
    assert r.main(["gates:GATES", "--working-tree", "--only", "good", "--logs", str(tmp_path / "logs")]) == 0
    assert r.main(["gates:GATES", "--working-tree", "--skip", "bad", "--logs", str(tmp_path / "logs")]) == 0
    with pytest.raises(SystemExit, match="no such check"):
        r.main(["gates:GATES", "--only", "nope"])


def test_the_table_lines_up_and_shows_hints():
    rows = [r.Result("tests", True, 60, 55, 700, 4), r.Result("e2e", None, skipped="calls AWS")]
    text = r.table(rows)
    assert "try 2 GB" in text and "skipped" in text and "calls AWS" in text
    assert USAGE_MARK not in text
