"""scripts/from-cloudshell.sh, run for real against stand-ins for aws, git, npm, python and cdk."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from pipeline_summary import show, unapproved

ACCOUNT = "111122223333"
ARN = f"arn:aws:codeconnections:us-east-1:{ACCOUNT}:connection/0a1b2c3d-0000"

AWS = f"""#!/bin/bash
echo "aws $*" >> "$CALLS"
case "$*" in
  *get-caller-identity*) echo {ACCOUNT} ;;
  *list-connections*) echo "${{FAKE_ARN-{ARN}}}" ;;
  *describe-stacks*) case "$FAKE_STACK" in
      new) echo "Stack with id X does not exist" >&2; exit 254 ;;
      refused) echo "AccessDenied" >&2; exit 254 ;;
      *) echo UPDATE_COMPLETE ;; esac ;;
  *) exit 9 ;;
esac
"""
GIT = """#!/bin/bash
echo "git $*" >> "$CALLS"
for last in "$@"; do :; done
case "$*" in
  *" clone "*) mkdir -p "$last" && touch "$last/pipeline_app.py" "$last/requirements-pipeline.txt" ;;
  *"log -1"*) printf 'abc1234 a com\\033mit\\r\\n' ;;
  *status*) printf "$FAKE_DIRTY" ;;
esac
"""
PYTHON = """#!/bin/bash
# "python -m venv DIR": pip and python in it only write down what they were asked, and with what sign-in.
mkdir -p "$3/bin"
printf '#!/bin/bash\\necho "pip sign-in=[$AWS_SECRET_ACCESS_KEY$AWS_CONTAINER_AUTHORIZATION_TOKEN] $*" >> "$CALLS"\\n' > "$3/bin/pip"
printf '#!/bin/bash\\necho 2.1149.0\\n' > "$3/bin/python"
chmod +x "$3/bin/pip" "$3/bin/python"
"""
CDK = """#!/bin/bash
echo "cdk sign-in=[$AWS_SECRET_ACCESS_KEY$AWS_CONTAINER_AUTHORIZATION_TOKEN] $*" >> "$CALLS"
if [[ "$*" = *" synth "* ]]; then echo "WARNING nobody is told"; for last in "$@"; do :; done; cp -r "$FAKE_OUT" "$last"; fi
"""
NPM = """#!/bin/bash
echo "npm sign-in=[$AWS_SECRET_ACCESS_KEY$AWS_CONTAINER_AUTHORIZATION_TOKEN] $*" >> "$CALLS"
while [ "$1" != --prefix ]; do shift; done
mkdir -p "$2/node_modules/.bin" && cp "$FAKE_CDK" "$2/node_modules/.bin/cdk"
"""


def action(name, category="Build", order=1):
    return {"Name": name, "ActionTypeId": {"Category": category}, "RunOrder": order}


def template(*deploy):
    stages = [{"Name": "Source", "Actions": [action("Code", "Source")]}, {"Name": "Deploy", "Actions": list(deploy)}]
    return {"Resources": {"P": {"Type": "AWS::CodePipeline::Pipeline", "Properties": {"Name": "demo", "Stages": stages}}}}


APPROVED = template(action("Approve", "Approval", 1), action("Deploy-app", order=2))


@pytest.fixture
def run(tmp_path):
    tools, out = tmp_path / "bin", tmp_path / "out"
    tools.mkdir()
    out.mkdir()
    for name, text in {"aws": AWS, "git": GIT, "python3.13": PYTHON, "npm": NPM, "cdk-copy": CDK}.items():
        (tools / name).write_text(text)
        (tools / name).chmod(0o755)

    def run(*args, answer="", place=f"aws://{ACCOUNT}/us-east-1", body=APPROVED, stacks=("Demo",), **env):
        (out / "manifest.json").write_text(json.dumps({"artifacts": {
            s: {"type": "aws:cloudformation:stack", "environment": place,
                "properties": {"templateFile": f"{s}.template.json"}} for s in stacks}}))
        for s in stacks:
            (out / f"{s}.template.json").write_text(json.dumps(body))
        calls = tmp_path / "calls"
        calls.write_text("")
        full = os.environ | {
            "PATH": f"{tools}:{os.environ['PATH']}", "CALLS": str(calls), "FAKE_OUT": str(out),
            "FAKE_CDK": str(tools / "cdk-copy"), "FAKE_STACK": "new", "FAKE_DIRTY": "",
            "AWS_SECRET_ACCESS_KEY": "SECRET", "AWS_CONTAINER_AUTHORIZATION_TOKEN": "TOKEN"} | env
        # A pasted answer arrives at once and must not count, so the real one comes later.
        shell = f"(printf 'yes\\n'; sleep {3 if answer else 0}; printf '{answer}\\n') | \"$0\" \"$@\""
        done = subprocess.run(["bash", "-c", shell, str(ROOT / "scripts/from-cloudshell.sh"), *args],
                              env=full, capture_output=True, text=True, timeout=60, check=False)
        return done, calls.read_text()

    return run


def deployed(calls):
    return [c for c in calls.splitlines() if c.startswith("cdk") and " deploy " in c]


def test_a_new_pipeline_is_deployed_after_a_typed_yes(run):
    done, calls = run("Specter099/demo", answer="yes")
    assert done.returncode == 0, done.stderr
    assert "Demo is new." in done.stdout and "abc1234 a commit" in done.stdout
    assert "WARNING nobody is told" in done.stdout
    assert "Every deploy and pipeline update waits for your approval." in done.stdout
    assert f"/git-http/{ACCOUNT}/us-east-1/0a1b2c3d-0000/Specter099/demo.git" in calls
    assert len(deployed(calls)) == 1 and " deploy Demo --require-approval never" in deployed(calls)[0]


@pytest.mark.parametrize("answer", ["", "no", "y"])
def test_without_a_typed_yes_nothing_is_deployed(run, answer):
    """A "yes" is always in the input when the script starts, as if it was pasted along."""
    done, calls = run("Specter099/demo", answer=answer)
    assert done.returncode == 1 and "Nothing was changed." in done.stdout
    assert not deployed(calls)


def test_check_never_deploys(run):
    done, calls = run("--check", "Specter099/demo", answer="yes")
    assert done.returncode == 0 and "Only checked. Nothing was changed." in done.stdout
    assert not deployed(calls)


def test_the_repository_and_the_packages_run_without_the_sign_in(run):
    _, calls = run("--check", "Specter099/demo")
    ran = [c for c in calls.splitlines() if c.startswith(("pip", "npm")) or " synth " in c]
    assert len(ran) == 3 and all("sign-in=[]" in c for c in ran), ran


def test_an_existing_stack_shows_its_changes(run):
    done, calls = run("--check", "Specter099/demo", FAKE_STACK="live")
    assert "Demo exists (UPDATE_COMPLETE). What would change:" in done.stdout
    assert any(" diff Demo --method template" in c and "SECRET" in c for c in calls.splitlines())


@pytest.mark.parametrize("args, more, message", [
    (["Other/demo"], {}, "the repository must be"),
    (["Specter099/../demo"], {}, "the repository must be"),
    (["self", "../evil.py"], {}, "is not an app of this repository"),
    (["Specter099/demo"], {"FAKE_ARN": ""}, "no single available connection"),
    (["Specter099/demo"], {"FAKE_ARN": f"{ARN}\t{ARN}"}, "no single available connection"),
    (["Specter099/demo"], {"FAKE_STACK": "refused"}, "cannot tell if Demo exists"),
    (["Specter099/demo"], {"place": "aws://999999999999/us-east-1"}, "for another account or region"),
    (["Specter099/demo"], {"place": f"aws://{ACCOUNT}/eu-west-1"}, "for another account or region"),
    (["Specter099/demo"], {"stacks": ("One", "Two")}, "expected one stack, found 2"),
    (["self", "updater/app.py"], {"FAKE_DIRTY": " M x"}, "not committed"),
])
def test_it_stops_before_a_deploy(run, args, more, message):
    done, calls = run(*args, answer="yes", **more)
    assert done.returncode != 0 and message in done.stderr
    assert not deployed(calls)


def test_an_app_of_this_repository_gets_its_context(run):
    done, calls = run("--check", "self", "updater/app.py", "-c", "a=b c")
    assert done.returncode == 0, done.stderr
    assert "-a python3 updater/app.py -c a=b c synth" in calls and " clone " not in calls


def test_a_deploy_without_an_approval_is_named():
    late = [action("Deploy-app", order=1), action("Approve", "Approval", 2)]
    assert unapproved([{"Name": "Deploy", "Actions": late}]) == ["Deploy-app"]
    assert unapproved([{"Name": "Deploy", "Actions": [action("Deploy-app")]}]) == ["Deploy-app"]
    alone = {"Name": "Approve", "Actions": [action("Approve", "Approval")]}
    assert unapproved([alone, {"Name": "Deploy", "Actions": [action("Deploy-app")]}]) == []
    assert "WARNING: runs without your approval: Deploy-app" in show(template(action("Deploy-app")))


def test_a_deploy_stage_with_any_name_is_checked():
    stage = {"Name": "Prod", "Actions": [action("AppStack.Deploy")]}
    assert unapproved([stage]) == ["AppStack.Deploy"]


def test_the_summary_does_not_promise_what_it_did_not_see():
    checks = {"Resources": {"P": {"Type": "AWS::CodePipeline::Pipeline", "Properties": {
        "Stages": [{"Name": "Source", "Actions": [action("Code", "Source")]}]}}}}
    assert "It only checks: no stage deploys or updates anything." in show(checks)
    nested = {"Resources": APPROVED["Resources"] | {"N": {"Type": "AWS::CloudFormation::Stack"}}}
    assert "nested stacks" in show(nested)[-1]
