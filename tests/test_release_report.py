"""The release gate, report only: what it would say, and that nothing acts on it."""

import copy
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from test_assembly import asm_build
from test_commit_status import RUN, SHA, _until_approval, action, approval_event, gh, h  # noqa: F401
from test_soak import EC2, HEALTH, contract

from specter_pipeline import DeployStep, Soak, pipeline_change
from specter_pipeline import testing as c
from specter_pipeline.integrity import seal_commands
from specter_pipeline.release_report import JUDGE_ACTION, judge_commands

sys.path.insert(0, str(Path(pipeline_change.__file__).parent))
import release

REPORTED = DeployStep("app", stacks=["AppStack"], ec2=EC2, soak=Soak([HEALTH]), release_report=True)

LIVE = {
    "Resources": {
        "Site": {"Type": "Custom::CDKBucketDeployment",
                 "Properties": {"SourceObjectKeys": ["a.zip"], "DestinationBucketName": {"Ref": "Files"}}},
        "Files": {"Type": "AWS::S3::Bucket", "Properties": {}, "DeletionPolicy": "Retain"},
        "Api": {"Type": "AWS::Lambda::Function", "Metadata": {"aws:asset:path": "asset.1"},
                "Properties": {"Code": {"S3Bucket": "assets", "S3Key": "1.zip"}, "Handler": "a.b",
                               "Environment": {"Variables": {"A": "1"}}}},
        "SignIn": {"Type": "AWS::Lambda::Function",
                   "Properties": {"Code": {"S3Bucket": "assets", "S3Key": "1.zip"}}},
        "Role": {"Type": "AWS::IAM::Role", "Properties": {"Path": "/"}},
        "CDKMetadata": {"Type": "AWS::CDK::Metadata", "Properties": {"Analytics": "x"}},
    },
    "Outputs": {"Url": {"Value": "https://demo.example.com"}},
}


def changed(edit):
    new = copy.deepcopy(LIVE)
    edit(new["Resources"], new)
    problems, fine = release.judge(LIVE, new)
    return "; ".join(problems) or sorted(fine)


@pytest.fixture(scope="module")
def tpl():
    return asm_build(deploy_step=REPORTED)


# --- the rules ---------------------------------------------------------------------------------


def test_site_files_and_function_code_are_clear():
    def edit(r, _):
        r["Site"]["Properties"]["SourceObjectKeys"] = ["b.zip"]
        r["Api"]["Properties"]["Code"]["S3Key"] = "2.zip"
        r["Api"]["Metadata"]["aws:asset:path"] = "asset.2"
        r["CDKMetadata"]["Properties"]["Analytics"] = "y"

    assert changed(edit) == ["function code", "site files"]
    assert changed(lambda r, t: None) == []


@pytest.mark.parametrize("edit,why", [
    (lambda r, t: r.pop("Files"), "removes S3::Bucket"),
    (lambda r, t: r["Files"].pop("DeletionPolicy"), "changes S3::Bucket settings"),
    (lambda r, t: r["Files"].update(Type="AWS::S3Express::DirectoryBucket"), "removes S3::Bucket"),
    (lambda r, t: r.update(New={"Type": "AWS::SQS::Queue"}), "changes new SQS::Queue"),
    (lambda r, t: r.update(P={"Type": "AWS::Lambda::Permission"}), "changes access: new Lambda::Permission"),
    (lambda r, t: r["Role"]["Properties"].update(Path="/x/"), "changes access: IAM::Role.Path"),
    (lambda r, t: r["SignIn"]["Properties"]["Code"].update(S3Key="2.zip"), "changes access: code of SignIn"),
    (lambda r, t: r["Api"]["Properties"]["Environment"]["Variables"].update(A="2"),
     "changes Lambda::Function.Environment"),
    (lambda r, t: r["Api"]["Properties"]["Code"].update(S3Bucket="other"), "changes Lambda::Function.Code moved"),
    (lambda r, t: r["Api"]["Properties"].update(Code={"ZipFile": "x"}), "changes Lambda::Function.Code moved"),
    (lambda r, t: r["Site"]["Properties"].update(DestinationBucketName="other"),
     "changes Custom::CDKBucketDeployment.DestinationBucketName"),
    (lambda r, t: t["Outputs"].clear(), "changes the template's Outputs"),
])
def test_everything_else_holds(edit, why):
    assert changed(edit) == why


def test_the_worst_comes_first():
    def edit(r, _):
        r.pop("Files")
        r["Role"]["Properties"]["Path"] = "/x/"
        r["Api"]["Properties"]["Handler"] = "c.d"

    assert changed(edit) == (
        "removes S3::Bucket; changes access: IAM::Role.Path; changes Lambda::Function.Handler")


def test_the_stacks_a_deploy_pulls_along_are_judged_too():
    def stack(name, *needs):
        return {"type": "aws:cloudformation:stack", "dependencies": list(needs),
                "properties": {"templateFile": f"{name}.json", "stackName": f"live-{name}"}}

    manifest = {"artifacts": {"A": stack("A", "B", "A.assets"), "B": stack("B"), "C": stack("C"),
                              "A.assets": {"type": "cdk:asset-manifest"}}}
    assert release.selected(manifest, ["A"]) == {"live-A": "A.json", "live-B": "B.json"}
    with pytest.raises(KeyError):
        release.selected(manifest, ["Gone"])


# --- the step, run for real with a stand-in for the AWS CLI --------------------------------------

AWS = """#!{python}
import json, sys
args = sys.argv[1:]
if "describe-stacks" in args: print(json.dumps("UPDATE_COMPLETE"))
elif "get-template" in args: print(open("{live}").read())
else: print(json.dumps([["demo-site-check", "{state}"]]))
"""


def run_step(tmp_path, new, state="OK", tamper=False, broken=False):
    work, tools = tmp_path / "src", tmp_path / "bin"
    work.mkdir()
    tools.mkdir()
    (work / "AppStack.json").write_text(json.dumps(new))
    (work / "manifest.json").write_text(json.dumps({"artifacts": {"AppStack": {
        "type": "aws:cloudformation:stack", "properties": {"templateFile": "AppStack.json"}}}}))
    (tmp_path / "live.json").write_text(json.dumps(LIVE))
    fake = tools / "aws"
    fake.write_text("#!/bin/sh\nexit 1\n" if broken else
                    AWS.format(python=sys.executable, live=tmp_path / "live.json", state=state))
    fake.chmod(0o755)
    edit = [f"echo '{{}}' > {work}/AppStack.json"] if tamper else []
    # The snapshot and the answer get their own place, so tests can run side by side.
    script = "\n".join([*seal_commands("."), *edit, *judge_commands(["AppStack"], ["demo-site-check"])])
    script = script.replace("/tmp/assembly", f"{tmp_path}/assembly").replace("/tmp/release-verdict", f"{tmp_path}/out")
    env = {"PATH": f"{tools}:{os.environ['PATH']}", "CODEBUILD_SRC_DIR": str(work)}
    done = subprocess.run(["sh", "-c", script], cwd=work, env=env, capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr
    return done.stdout.splitlines()[-1].removeprefix("Release gate (report only), changes in AWS: ")


def test_the_step_judges_what_would_be_deployed(tmp_path):
    new = copy.deepcopy(LIVE)
    new["Resources"]["Site"]["Properties"]["SourceObjectKeys"] = ["b.zip"]
    assert run_step(tmp_path, new) == "clear: only site files change"


def test_nothing_to_deploy_is_clear(tmp_path):
    assert run_step(tmp_path, LIVE) == "clear: nothing changes in AWS"


@pytest.mark.parametrize("trouble,why", [
    ({"state": "ALARM"}, "hold: would run without rollback: its alarm is on or missing"),
    ({"broken": True}, "hold: could not compare it with what is live"),
    ({"tamper": True}, "hold: could not judge it"),
])
def test_what_it_cannot_be_sure_of_holds_and_never_fails_the_run(tmp_path, trouble, why):
    assert run_step(tmp_path, LIVE, **trouble) == why


# --- the pipeline --------------------------------------------------------------------------------


def test_it_is_a_report_and_the_approval_stays(tpl):
    contract(tpl, REPORTED)
    deploy = {a["Name"]: a for a in c._stage(tpl, "Deploy")["Actions"]}
    approval = deploy["Approve-Deploy"]
    assert approval["RunOrder"] < deploy["Deploy-app"]["RunOrder"]
    assert approval["Configuration"]["CustomData"].startswith("#{Gates@Judge-release.TF_PLAN_SUMMARY}\n")
    # Its verdict is used by nothing: no condition, no action.
    assert "RELEASE_VERDICT}" not in json.dumps(c.pipeline(tpl))


def test_it_is_off_by_default():
    off = DeployStep("app", stacks=["AppStack"], ec2=EC2, soak=Soak([HEALTH]))
    template = asm_build(deploy_step=off)
    contract(template, off)
    assert JUDGE_ACTION not in json.dumps(template.to_json())


def test_the_contract_notices_a_report_that_is_missing_or_not_declared(tpl):
    off = DeployStep("app", stacks=["AppStack"], ec2=EC2, soak=Soak([HEALTH]))
    with pytest.raises(AssertionError, match="not declared"):
        contract(tpl, off)
    with pytest.raises(AssertionError, match="is missing"):
        contract(asm_build(deploy_step=off), REPORTED)


@pytest.mark.parametrize("bad,why", [
    ({"soak": None}, "needs a soak"),
    ({"soak": Soak(minutes=0)}, "needs a soak"),
    ({"soak": Soak([HEALTH]), "stacks": ["App*"]}, "plain stack names"),
])
def test_it_needs_a_rollback_and_plain_stack_names(bad, why):
    with pytest.raises(ValueError, match=why):
        DeployStep("app", **{"stacks": ["AppStack"], "ec2": EC2, "release_report": True, **bad})


# --- the commit status ---------------------------------------------------------------------------


def pull(number, sha, day, base="main"):
    return {"number": number, "merged_at": f"2026-12-{day}T00:00:00Z", "merge_commit_sha": sha,
            "head": {"sha": "c" * 40}, "base": {"ref": base}}


OLD, OLDER = "d" * 40, "e" * 40


@pytest.fixture
def merges(gh, monkeypatch):  # noqa: F811
    """This commit is #3; #2 went in since the last deploy, which was #1. A person merged each."""
    pulls = [pull(1, OLDER, 28), pull(3, SHA, 30), pull(9, "f" * 40, 29, base="other"), pull(2, OLD, 29)]
    by = {1: "User", 2: "User", 3: "User", 9: "Bot"}
    gh.statuses[OLDER] = [{"context": "specter/pipeline/Deploy", "state": "success", "description": ""}]
    gh.pipeline.actions[RUN] = [judged("clear: only site files change")]

    def github(method, path, body=None):
        if "/pulls?" in path:
            return pulls
        if "/pulls/" in path:
            return {"merged_by": {"type": by[int(path.rsplit("/", 1)[1])]}}
        return gh(method, path, body)

    monkeypatch.setattr(h, "github", github)
    gh.by, gh.list = by, pulls
    return gh


def judged(verdict):
    found = action("Gates", JUDGE_ACTION, "Succeeded")
    found["output"]["outputVariables"] = {"RELEASE_VERDICT": verdict}
    return found


def said(gh):  # noqa: F811
    _until_approval(gh, RUN)
    return gh.description("specter/release-gate").partition(" [run")[0]


def test_what_a_person_merged_and_is_clear_would_go_out(merges):
    assert said(merges) == "Would release: only site files change"
    assert merges.state()["specter/release-gate"] == "success"
    # The deploy itself still waits.
    assert merges.state()["specter/pipeline/Deploy"] == "pending"


def test_changes_that_hold_say_why(merges):
    merges.pipeline.actions[RUN] = [judged("hold: removes S3::Bucket")]
    assert said(merges) == "Would ask: removes S3::Bucket"


@pytest.mark.parametrize("number", [2, 3])
def test_a_merge_by_a_bot_since_the_last_deploy_asks(merges, number):
    merges.by[number] = "Bot"
    assert said(merges) == f"Would ask: no person merged #{number}"


def test_who_merged_what_is_already_live_does_not_matter(merges):
    merges.by[1] = "Bot"
    assert said(merges).startswith("Would release")


def test_a_commit_without_a_pull_request_asks(merges):
    merges.list[:] = [pull(1, OLDER, 28)]
    assert said(merges) == "Would ask: no pull request made this commit"


def test_without_a_known_last_deploy_it_asks(merges):
    merges.statuses[OLDER] = []
    assert said(merges) == "Would ask: cannot tell what was deployed last"


def test_a_pipeline_without_the_report_gets_no_status(gh):  # noqa: F811
    _until_approval(gh, RUN)
    assert "specter/release-gate" not in gh.state()


def test_a_pipeline_update_is_not_judged(merges):
    event = approval_event("STARTED")
    event["detail"]["stage"] = "UpdatePipeline"
    h.handler(event)
    assert "specter/release-gate" not in merges.state()
