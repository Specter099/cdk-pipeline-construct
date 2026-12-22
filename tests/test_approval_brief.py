"""The approval brief: Plan's digest, the Brief step, and what its scripts do with a plan."""

import copy
import json
import pathlib
import subprocess
import sys

import pytest
from test_pipeline import POST, build

from specter_pipeline import TerraformRoot, brief
from specter_pipeline import testing as c
from specter_pipeline.plan_brief import digest as d
from specter_pipeline.plan_brief import write as w
from specter_pipeline.presets import terraform_gates
from specter_pipeline.terraform import plan_commands

FIXTURES = pathlib.Path(__file__).parent / "fixtures" / "tfplan"
REPO = "Specter099/demo"
ROOT = TerraformRoot("infra")
GATES = terraform_gates(roots=["infra"])
SHA = "ab" * 32
ANSWER = {
    "headline": "Replaces the site bucket", "summary": "One bucket is replaced.", "risk": "low",
    "blast_radius": "The site.", "irreversible": ["Objects in the old bucket"],
    "rollback": "Revert and re-upload.", "watch": ["The site loads"],
}


def tf_build(**kw):
    return build(application_stage=None, terraform=ROOT, gates=GATES, **kw)


@pytest.fixture(scope="module")
def tpl():
    return tf_build(approval_brief=True)


def actions(t, stage):
    return {a["Name"]: a for a in c._stage(t, stage)["Actions"]}


def plan(name):
    return json.loads((FIXTURES / f"{name}.json").read_text())


# --- the pipeline ------------------------------------------------------------------------------


def test_off_by_default():
    assert not [a for a in actions(tf_build(), "Gates") if a.startswith("Brief-")]


def test_the_contract_holds_with_a_brief(tpl):
    c.assert_standard_contract(tpl, repo=REPO, gates=GATES, terraform=ROOT, post_deploy=[POST],
                               approval_brief=True)
    with pytest.raises(AssertionError, match="approval brief steps differ"):
        c.assert_standard_contract(tpl, repo=REPO, gates=GATES, terraform=ROOT, post_deploy=[POST])


def test_the_contract_refuses_an_undeclared_brief(tpl):
    with pytest.raises(AssertionError, match="approval brief steps differ"):
        c.assert_gates_present(tpl, [], plans=["Plan-main"])


def test_the_approval_shows_the_brief_after_the_plan(tpl):
    data = actions(tpl, "Deploy")["Approve-Deploy"]["Configuration"]["CustomData"]
    assert data.split("\n")[:2] == [
        "#{Gates@Plan-main.TF_PLAN_SUMMARY}", "#{Gates@Brief-main.TF_PLAN_BRIEF_LINE}",
    ]


def test_the_brief_role_can_only_invoke_the_model(tpl):
    role = c._role_of(tpl, "Brief-main")
    bedrock = [
        st for _, st in c._role_policy_statements(tpl, {role})
        if any(str(a).startswith("bedrock:") for a in c._as_list(st["Action"]))
    ]
    assert [st["Action"] for st in bedrock] == ["bedrock:InvokeModel", "bedrock:InvokeModel"]
    assert "bedrock:InferenceProfileArn" in json.dumps(bedrock[1]["Condition"])
    text = json.dumps([st for _, st in c._role_policy_statements(tpl, {role})])
    assert "secretsmanager" not in text and "TerraformPlans" not in text and "TerraformState" not in text


@pytest.mark.parametrize(
    "change,message",
    [
        (lambda a, r: a["Brief-main"].update(InputArtifacts=[]), "plan artifact"),
        (lambda a, r: a["Brief-main"]["Configuration"].pop("EnvironmentVariables"), "must get exactly"),
        (lambda a, r: r["Deploy"]["Approve-Deploy"]["Configuration"].update(CustomData="x"), "does not show"),
    ],
    ids=["no-digest", "no-hash", "approval-without-brief"],
)
def test_the_contract_notices_a_changed_brief_step(tpl, change, message):
    class T:
        def __init__(self, doc):
            self.doc = doc

        def find_resources(self, kind):
            return {k: v for k, v in self.doc["Resources"].items() if v["Type"] == kind}

        def to_json(self):
            return self.doc

    t = T(copy.deepcopy(tpl.to_json()))
    change(actions(t, "Gates"), {"Deploy": actions(t, "Deploy")})
    with pytest.raises(AssertionError, match=message):
        c.assert_approval_brief(t, ROOT)


def test_a_brief_needs_terraform_and_an_approval():
    with pytest.raises(ValueError, match="Terraform plan"):
        build(approval_brief=True)
    with pytest.raises(ValueError, match="no approval"):
        tf_build(approval_brief=True, require_approval=False)
    with pytest.raises(ValueError, match="brief_model"):
        tf_build(approval_brief=True, brief_model="gpt-4; rm -rf /")


def test_a_model_without_a_profile_is_invoked_in_region():
    t = tf_build(approval_brief=True, brief_model="anthropic.claude-opus-5-5")
    c.assert_approval_brief(t, ROOT, "anthropic.claude-opus-5-5")


def test_no_brief_command_can_fail_the_build():
    for command in brief.brief_commands("infra", "main"):
        assert "||" in command or command.startswith(("rm -f", "export ")), command


def test_plan_writes_the_digest_without_failing_on_it():
    line = next(cmd for cmd in plan_commands(ROOT) if brief.DIGEST_FILE in cmd)
    assert "|| {" in line and f": > {brief.DIGEST_FILE}" in line


# --- the digest: facts, never values -----------------------------------------------------------


def test_the_digest_holds_no_attribute_values():
    p = plan("replace")
    out = json.dumps(d.digest(p, "main", SHA))
    for rc in p["resource_changes"]:
        for side in ("before", "after"):
            for value in ((rc["change"].get(side) or {}).values()):
                if isinstance(value, str) and len(value) > 3 and value not in (rc["type"], rc["address"]):
                    assert value not in out, value


def test_a_delete_or_replace_sets_the_floor_high():
    for name in ("delete", "replace", "create_before_destroy", "forget"):
        assert d.digest(plan(name), "main", SHA)["floor"] == "high", name
    assert d.digest(plan("create"), "main", SHA)["floor"] in ("low", "medium")


def test_a_move_is_a_change_the_brief_covers():
    out = d.digest(plan("move"), "main", SHA)
    assert out["counts"]["move"] == 1 and out["total"] == 1 and out["floor"] == "low"
    (entry,) = out["resources"]
    assert entry["address"] == "terraform_data.new" and entry["moved_from"] == "terraform_data.old"


def test_access_resources_set_the_floor_medium():
    p = {"resource_changes": [{"address": "aws_iam_role.x", "type": "aws_iam_role",
                               "change": {"actions": ["update"], "before": {"name": "a", "p": "secret-1"},
                                          "after": {"name": "a", "p": "secret-2"},
                                          "after_sensitive": {"p": True}}}]}
    out = d.digest(p, "main", SHA)
    assert out["floor"] == "medium" and out["counts"]["change"] == 1
    assert out["resources"][0]["changed"] == ["p"] and out["resources"][0]["sensitive"] == ["p"]
    assert "secret-" not in json.dumps(out)


def test_a_long_plan_says_what_it_left_out():
    p = {"resource_changes": [{"address": f"null_resource.r[{i}]", "type": "null_resource",
                               "change": {"actions": ["create"]}} for i in range(d.MAX_RESOURCES + 7)]}
    out = d.digest(p, "main", SHA)
    assert out["omitted"] == 7 and out["total"] == d.MAX_RESOURCES + 7 and len(out["resources"]) == d.MAX_RESOURCES


def test_the_digest_script_runs_as_plan_runs_it(tmp_path):
    line = brief.digest_command(str(FIXTURES / "delete.json"), "main", "SHA")
    out = subprocess.run(["bash", "-c", f"cd {tmp_path} && SHA={SHA} && {line} && cat {brief.DIGEST_FILE}"],
                         capture_output=True, text=True, check=True)
    assert json.loads(out.stdout)["plan"] == SHA
    bad = brief.digest_command("/nonexistent.json", "main", "SHA")
    out = subprocess.run(["bash", "-c", f"cd {tmp_path} && SHA={SHA} && {bad}; echo rc=$?; wc -c < {brief.DIGEST_FILE}"],
                         capture_output=True, text=True, check=False)
    assert "rc=0" in out.stdout and out.stdout.strip().endswith("0")


# --- the brief ---------------------------------------------------------------------------------


def test_claude_can_raise_the_risk_but_not_lower_it():
    dg = d.digest(plan("delete"), "main", SHA)
    low = w.build(dg, SHA, "m", ask=lambda *_: dict(ANSWER, risk="low"))
    assert low["status"] == "ok" and low["risk"] == "high" and low["floor"] == "high"
    dg = d.digest(plan("create"), "main", SHA)
    high = w.build(dg, SHA, "m", ask=lambda *_: dict(ANSWER, risk="high"))
    assert high["risk"] == "high" and high["floor"] != "high"


def test_a_failed_call_still_gives_the_facts():
    def boom(*_):
        raise RuntimeError("Bedrock denied the call: check model access for m")

    out = w.build(d.digest(plan("delete"), "main", SHA), SHA, "m", ask=boom)
    assert out["status"] == "unavailable" and "model access" in out["reason"]
    assert out["risk"] == "high" and out["counts"]["destroy"] == 1
    assert w.line(out).startswith("main brief: HIGH risk by the pipeline's rules; no reading from Claude (Bedrock")


def test_a_digest_of_another_plan_is_refused():
    out = w.build(d.digest(plan("delete"), "main", "cd" * 32), SHA, "m", ask=lambda *_: ANSWER)
    assert out["status"] == "unavailable" and "not of the plan" in out["reason"]
    assert w.build(None, SHA, "m")["status"] == "unavailable"


def test_no_changes_needs_no_model():
    def never(*_):
        raise AssertionError("called")

    out = w.build(d.digest({"resource_changes": []}, "main", SHA), SHA, "m", ask=never)
    assert out["status"] == "ok" and out["headline"] == "No changes" and out["risk"] == "low"


def test_the_line_is_one_printable_line_that_cannot_name_a_variable():
    out = w.build(d.digest(plan("create"), "main", SHA), SHA, "m",
                  ask=lambda *_: dict(ANSWER, headline="Adds #{Gates.X}\nand ☃ " + "x" * 300))
    line = w.line(out)
    assert "\n" not in line and "#{" not in line and len(line) <= 200 and line.isascii()
    assert line.startswith("main brief: ")


def test_the_brief_is_one_line_of_ascii_under_the_cap():
    big = dict(ANSWER, summary="é" * 5000, watch=["w" * 5000] * 9)
    text = w.encode(w.build(d.digest(plan("create"), "main", SHA), SHA, "m", ask=lambda *_: big))
    assert text.isascii() and "\n" not in text and len(text) <= w.MAX_BRIEF_BYTES
    assert json.loads(text)["plan"] == SHA[:12]


def test_the_brief_step_runs_end_to_end_without_the_sdk(tmp_path):
    """As CodeBuild runs it, with no SDK and no credentials: unavailable, exit 0, facts kept."""
    root = tmp_path / "infra"
    root.mkdir()
    (root / brief.DIGEST_FILE).write_text(json.dumps(d.digest(plan("delete"), "main", SHA)))
    script = "\n".join(brief.brief_commands("infra", "main")[1:])  # not the pip install
    script = script.replace("/tmp/brief.", f"{tmp_path}/brief.").replace("python3", sys.executable, 1)
    out = subprocess.run(
        ["bash", "-ec", f"cd {tmp_path}\n{script}\necho \"$TF_PLAN_BRIEF\"\necho \"$TF_PLAN_BRIEF_LINE\""],
        capture_output=True, text=True, check=True,
        env={"PATH": "/usr/bin:/bin", "TF_BRIEF_PLAN_SHA256": SHA, "TF_BRIEF_MODEL": "m", "HOME": str(tmp_path)},
    )
    lines = out.stdout.strip().splitlines()
    got = json.loads(lines[-2])
    assert got["status"] == "unavailable" and got["risk"] == "high" and got["plan"] == SHA[:12]
    assert lines[-1].startswith("main brief: HIGH risk by the pipeline's rules; no reading")


def test_a_missing_digest_still_exports_something(tmp_path):
    script = "\n".join(brief.brief_commands("infra", "main")[1:]).replace("/tmp/brief.", f"{tmp_path}/brief.")
    out = subprocess.run(["bash", "-ec", f"cd {tmp_path}\n{script}\necho \"$TF_PLAN_BRIEF\""],
                         capture_output=True, text=True, check=True,
                         env={"PATH": "/usr/bin:/bin", "TF_BRIEF_PLAN_SHA256": SHA})
    assert json.loads(out.stdout.strip().splitlines()[-1])["status"] == "unavailable"
