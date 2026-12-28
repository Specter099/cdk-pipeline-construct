"""The pipeline changes itself only after a person approves, and only as compared."""

import copy
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from aws_cdk.assertions import Template
from test_assembly import ASM_GATES, asm_build
from test_pipeline import GATES, POST, build

from specter_pipeline import testing as c
from specter_pipeline.integrity import (
    check_command,
    digest_commands,
    seal_commands,
    verify_command,
)
from specter_pipeline.pipeline_change import compare
from specter_pipeline.self_update import (
    APPROVE_ACTION,
    COMPARE_ACTION,
    UPDATE_ACTION,
    compare_commands,
)

REPO = "Specter099/demo"


@pytest.fixture(scope="module")
def doc() -> dict:
    return asm_build().to_json()


def mutated(doc, change) -> Template:
    doc = copy.deepcopy(doc)
    change(doc["Resources"])
    return Template.from_json(doc)


def _stage(res, name):
    (pipe,) = [r for r in res.values() if r["Type"] == "AWS::CodePipeline::Pipeline"]
    return next(s for s in pipe["Properties"]["Stages"] if s["Name"] == name)


def _action(res, name):
    (pipe,) = [r for r in res.values() if r["Type"] == "AWS::CodePipeline::Pipeline"]
    return next(a for s in pipe["Properties"]["Stages"] for a in s["Actions"] if a["Name"] == name)


def _project(res, step):
    return next(
        r["Properties"] for r in res.values()
        if r["Type"] == "AWS::CodeBuild::Project" and r["Properties"].get("Description", "").endswith(f"/{step}")
    )


def _statements(res, step):
    role = _project(res, step)["ServiceRole"]["Fn::GetAtt"][0]
    return [
        st for r in res.values() if r["Type"] == "AWS::IAM::Policy" and {"Ref": role} in r["Properties"]["Roles"]
        for st in r["Properties"]["PolicyDocument"]["Statement"]
    ]


# --- what is built --------------------------------------------------------------------------


def test_the_whole_contract_holds_with_and_without_an_assembly_or_an_approval(doc):
    node = ["synth-check", "lint"]
    c.assert_standard_contract(Template.from_json(doc), repo=REPO, gates=ASM_GATES, post_deploy=[POST], node_gates=node)
    t = build(require_approval=False)
    c.assert_pipeline_update_approved(t, require_approval=False)
    assert [a["Name"] for a in c._stage(t, "UpdatePipeline")["Actions"]] == [UPDATE_ACTION]
    with pytest.raises(AssertionError, match="UpdatePipeline actions"):
        c.assert_pipeline_update_approved(t)


def test_the_comparison_can_only_read_the_pipelines_own_stack(doc):
    grants = [st for st in _statements(doc["Resources"], COMPARE_ACTION) if "cloudformation" in json.dumps(st)]
    assert len(grants) == 1
    assert sorted(grants[0]["Action"]) == ["cloudformation:DescribeStacks", "cloudformation:GetTemplate"]
    assert ":stack/PipelineStack/*" in json.dumps(grants[0]["Resource"])
    assert "sts:AssumeRole" not in json.dumps(_statements(doc["Resources"], COMPARE_ACTION))


def test_the_approval_text_fits_codepipelines_limit(doc):
    text = _action(doc["Resources"], APPROVE_ACTION)["Configuration"]["CustomData"]
    assert len(text) - len("#{ComparePipeline.TF_PLAN_SUMMARY}") + compare.LIMIT + 100 < 1000


def _allow_deploy_role(step):
    def change(res):
        (grant,) = [st for st in _statements(res, UPDATE_ACTION) if st["Action"] == "sts:AssumeRole"]
        _statements(res, step)  # exists
        role = _project(res, step)["ServiceRole"]["Fn::GetAtt"][0]
        res["Extra"] = {
            "Type": "AWS::IAM::Policy",
            "Properties": {"PolicyName": "x", "Roles": [{"Ref": role}], "PolicyDocument": {"Statement": [grant]}},
        }
    return change


def _swap_order(res):
    _action(res, APPROVE_ACTION)["RunOrder"] = 2


def _add_command(step):
    def change(res):
        source = _project(res, step)["Source"]
        spec = json.loads(source["BuildSpec"])
        spec["phases"]["build"]["commands"].insert(-1, "./scripts/x.sh")
        source["BuildSpec"] = json.dumps(spec)
    return change


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda r: _stage(r, "UpdatePipeline").pop("BeforeEntry"), "not skipped exactly when"),
        (lambda r: _stage(r, "UpdatePipeline")["BeforeEntry"]["Conditions"][0].update(Result="FAIL"), "not skipped exactly when"),
        (lambda r: _stage(r, "UpdatePipeline")["Actions"].pop(0), "UpdatePipeline actions"),
        (_swap_order, "does not wait for its approval"),
        (lambda r: _action(r, APPROVE_ACTION)["Configuration"].update(CustomData="ok?"), "does not show what would change"),
        (lambda r: _action(r, UPDATE_ACTION).update(InputArtifacts=[{"Name": "Specter099_demo_Source"}]), "only the compared files"),
        (lambda r: _action(r, UPDATE_ACTION)["Configuration"].pop("EnvironmentVariables"), "the hash of the compared files"),
        (lambda r: _action(r, COMPARE_ACTION).update(RunOrder=1), "does not wait for Synth"),
        (_add_command(COMPARE_ACTION), f"{COMPARE_ACTION} runs commands other than"),
        (_add_command(UPDATE_ACTION), f"{UPDATE_ACTION} runs commands other than"),
        (_allow_deploy_role("Synth"), "Synth may assume the CDK deploy role"),
        (_allow_deploy_role("Gate-unit"), "Gate-unit may assume the CDK deploy role"),
    ],
)
def test_the_contract_catches(doc, change, message):
    with pytest.raises(AssertionError, match=message):
        c.assert_pipeline_update_approved(mutated(doc, change))


def test_the_deploy_must_check_the_hash_the_assembly_step_recorded(doc):
    def forged(res):
        _action(res, "Deploy-app")["Configuration"]["EnvironmentVariables"] = json.dumps(
            [{"name": "ASSEMBLY_SHA256", "type": "PLAINTEXT", "value": "0" * 64}]
        )

    with pytest.raises(AssertionError, match="action-level"):
        c.assert_builds_once(mutated(doc, forged), ASM_GATES)

    def unsealed(res):
        source = _project(res, "Assemble")["Source"]
        spec = json.loads(source["BuildSpec"])
        spec["phases"]["build"]["commands"].append("./scripts/change-it.sh")
        source["BuildSpec"] = json.dumps(spec)

    with pytest.raises(AssertionError, match="recording the hash"):
        c.assert_builds_once(mutated(doc, unsealed), ASM_GATES)


# --- the summary ----------------------------------------------------------------------------


def test_the_same_template_is_no_change_even_after_cloudformation_mangled_it(doc):
    assert compare.summary(doc, copy.deepcopy(doc)) is None
    new = {"Description": "naïve → pipeline", "Resources": {}}
    assert compare.summary({"Description": "na?ve ??? pipeline", "Resources": {}}, new) is None


def _summary(doc, change):
    return compare.summary(doc, mutated(doc, change).to_json())


def test_the_summary_names_the_worst_first(doc):
    text = _summary(doc, lambda r: _stage(r, "Deploy")["Actions"].remove(_action(r, "Approve-Deploy")))
    assert text.startswith("Pipeline: REMOVES APPROVAL Approve-Deploy")
    text = _summary(doc, lambda r: _action(r, "Deploy-app").update(RunOrder=1))
    assert text.startswith("Pipeline: RUNS BEFORE APPROVAL: Deploy-app")
    text = _summary(doc, lambda r: _stage(r, "UpdatePipeline").pop("BeforeEntry"))
    assert "changes when stages run or are skipped" in text
    text = _summary(doc, _allow_deploy_role("Gate-unit"))
    assert "new permissions: sts:AssumeRole" in text and "1 added" in text
    text = _summary(doc, _add_command("Gate-unit"))
    assert "changes the commands of Gate-unit" in text


def test_a_trust_change_a_managed_policy_and_a_wider_resource_are_named(doc):
    def change(res):
        role = next(r for r in res.values() if r["Type"] == "AWS::IAM::Role")
        role["Properties"]["AssumeRolePolicyDocument"]["Statement"][0]["Principal"] = {"AWS": "*"}
        role["Properties"]["ManagedPolicyArns"] = ["arn:aws:iam::aws:policy/AdministratorAccess"]
        next(st for st in _statements(res, COMPARE_ACTION) if "cloudformation" in json.dumps(st))["Resource"] = "*"

    text = _summary(doc, change)
    assert "a managed policy" in text and "cloudformation:GetTemplate" in text
    assert "1 new or changed role trust" in text


def test_text_from_the_repo_cannot_write_the_approval(doc):
    def change(res):
        action = copy.deepcopy(_action(res, "Deploy-app"))
        action.update(Name="x\n'; $(id) #{Source.CommitId} all fine", RunOrder=1)
        _stage(res, "Deploy")["Actions"].append(action)

    text = _summary(doc, change)
    assert "\n" not in text and not set("#{}$'`") & set(text) and len(text) <= compare.LIMIT


# --- the comparison, end to end -------------------------------------------------------------


def _aws(template, statuses=("UPDATE_COMPLETE",)):
    left = list(statuses)

    def call(command, *_):
        if command == "describe-stacks":
            return left.pop(0) if len(left) > 1 else left[0]
        return template

    return call


def _compare(tmp_path, call, new):
    (tmp_path / "t.json").write_text(json.dumps(new))
    compare.main(str(tmp_path / "t.json"), "S", str(tmp_path / "changed"), str(tmp_path / "summary"), call)
    return (tmp_path / "changed").read_text(), (tmp_path / "summary").read_text()


def test_unchanged_changed_and_unreadable(tmp_path, doc):
    assert _compare(tmp_path, _aws(doc), doc) == ("no", "")
    assert _compare(tmp_path, _aws(json.dumps(doc)), doc) == ("no", "")  # a template returned as text
    assert _compare(tmp_path, _aws({"Resources": {}}), doc)[0] == "yes"
    assert _compare(tmp_path, _aws("Resources: {}"), doc) == ("yes", compare.UNREADABLE)

    def denied(*_):
        raise RuntimeError("AccessDenied")

    assert _compare(tmp_path, denied, doc) == ("yes", compare.UNREADABLE)


def test_it_waits_for_a_running_update_but_not_forever():
    slept = []
    call = _aws({}, ["UPDATE_IN_PROGRESS", "UPDATE_IN_PROGRESS", "UPDATE_COMPLETE_CLEANUP_IN_PROGRESS"])
    assert compare.live_template("S", call, slept.append) == {}
    assert slept == [10, 10]
    now = iter(range(0, 10_000, 100))
    assert compare.live_template("S", _aws({}, ["UPDATE_IN_PROGRESS"]), slept.append, lambda: next(now)) == {}


needs_node = pytest.mark.skipif(not shutil.which("node"), reason="needs Node")


def _bash(commands, cwd, **env):
    return subprocess.run(
        ["bash", "-ec", "\n".join(commands)], cwd=cwd, env={**os.environ, **env}, capture_output=True, text=True, check=False
    )


@needs_node
def test_the_compare_commands_run_as_written(tmp_path, doc):
    """With a stand-in for the AWS CLI, in a shell, up to the exported variables."""
    out, tools = tmp_path / "out", tmp_path / "bin"
    out.mkdir()
    tools.mkdir()
    (out / "S.template.json").write_text(json.dumps(doc))
    (tools / "live.json").write_text(json.dumps({"Resources": {}}))
    aws = tools / "aws"
    aws.write_text(f'#!/bin/bash\n[ "$2" = describe-stacks ] && echo \'"UPDATE_COMPLETE"\' || cat {tools}/live.json\n')
    aws.chmod(0o755)
    show = 'echo "[$PIPELINE_CHANGED|$PIPELINE_SHA256|${TF_PLAN_SUMMARY-unset}]"'
    run = _bash([*compare_commands("S.template.json", "S"), show], out, PATH=f"{tools}:{os.environ['PATH']}")
    changed, digest, text = run.stdout.strip().splitlines()[-1].strip("[]").split("|")
    assert (changed, len(digest)) == ("yes", 64) and text.startswith("Pipeline: "), run.stderr
    shutil.copy(out / "S.template.json", tools / "live.json")
    run = _bash([*compare_commands("S.template.json", "S"), show], out, PATH=f"{tools}:{os.environ['PATH']}")
    assert run.stdout.strip().splitlines()[-1] == f"[no|{digest}|unset]"


# --- the files that were checked are the files that are deployed ------------------------------


@pytest.fixture
def assembly(tmp_path) -> Path:
    root = tmp_path / "src/cdk.out"
    (root / "asset.1/.hidden").mkdir(parents=True)
    (root / "manifest.json").write_text("{}")
    (root / "asset.1/index.py").write_text("print('é')")
    (root / "asset.1/.hidden/x").write_text("x")
    (root / "asset.1/link.py").symlink_to("index.py")
    return root


def _seal(assembly):
    run = _bash([*seal_commands("cdk.out"), 'echo "$ASSEMBLY_SHA256"'], "/", CODEBUILD_SRC_DIR=str(assembly.parent))
    assert run.returncode == 0, run.stderr
    return run.stdout.strip()


def _check(directory, sha):
    return _bash([check_command(str(directory))], "/", ASSEMBLY_SHA256=sha)


@needs_node
def test_an_untouched_assembly_passes_also_as_an_artifact_holds_it(assembly, tmp_path):
    sha = _seal(assembly)
    assert _check(assembly, sha).returncode == 0
    copied = tmp_path / "copied"
    shutil.copytree(assembly, copied)  # links become files
    shutil.rmtree(copied / "asset.1/.hidden")  # and dot-names may be left out
    assert _check(copied, sha).returncode == 0


@needs_node
@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda a: (a / "asset.1/index.py").write_text("evil"), "not the file this run built"),
        (lambda a: (a / "asset.1/new.py").write_text("evil"), "not the file this run built"),
        (lambda a: (a / "asset.1/index.py").unlink(), "is missing"),
        (lambda a: (a / "assembly.sha256.json").write_text("[]"), "not the one this run recorded"),
    ],
)
def test_a_changed_assembly_is_refused(assembly, change, message):
    sha = _seal(assembly)
    (assembly / "asset.1/link.py").unlink()
    (assembly / "asset.1/link.py").write_text("print('é')")
    change(assembly)
    run = _check(assembly, sha)
    assert run.returncode == 1 and message in run.stderr


@needs_node
def test_without_a_recorded_hash_nothing_deploys(assembly):
    _seal(assembly)
    assert _check(assembly, "").returncode == 1
    assert _check(assembly, "#{Assemble.ASSEMBLY_SHA256}").returncode == 1


@needs_node
def test_the_update_deploys_only_the_files_that_were_compared(assembly):
    sha = _bash([*digest_commands(".", "S"), 'echo "$S"'], assembly).stdout.strip()
    assert _bash([verify_command(".", "S")], assembly, S=sha).returncode == 0
    (assembly / "manifest.json").write_text('{"a": 1}')
    run = _bash([verify_command(".", "S")], assembly, S=sha)
    assert run.returncode == 1 and "not the ones that were approved" in run.stderr
    assert _bash([verify_command(".", "S")], assembly, S="").returncode == 1


def test_gates_are_unchanged_by_it():
    c.assert_gates_present(build(), GATES)
