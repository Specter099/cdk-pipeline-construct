"""source_backup: each run's code goes to S3 beside Synth, written by the construct alone."""

import copy
import json
import os
import re
import shutil
import subprocess
import tarfile

import aws_cdk as cdk
import pytest
from aws_cdk import aws_s3 as s3
from aws_cdk.assertions import Template
from test_pipeline import ENV, GATES, POST, AppStage, build

from specter_pipeline import Arch, SourceBackup, StandardPipeline
from specter_pipeline import testing as c
from specter_pipeline.backup import (
    ARCHIVE,
    BUCKET_ENV,
    BUNDLE,
    COMMIT_ENV,
    OWNER_ENV,
    PREFIX_ENV,
    backup_commands,
    history_commands,
)

REPO = "Specter099/demo"
BACKUP = SourceBackup(bucket="my-backups")
SHA = "0123456789abcdef0123456789abcdef01234567"


@pytest.fixture(scope="module")
def tpl() -> Template:
    return build(source_backup=BACKUP)


def stages(t: Template) -> dict:
    (pipe,) = t.find_resources("AWS::CodePipeline::Pipeline").values()
    return {s["Name"]: s for s in pipe["Properties"]["Stages"]}


def backup_action(t: Template) -> dict:
    return next(a for a in stages(t)["Build"]["Actions"] if a["Name"] == "Backup")


def backup_project(t: Template) -> dict:
    ref = backup_action(t)["Configuration"]["ProjectName"]["Ref"]
    return t.to_json()["Resources"][ref]["Properties"]


def project_env(t: Template) -> dict:
    return {v["Name"]: v["Value"] for v in backup_project(t)["Environment"]["EnvironmentVariables"]}


def contract(t: Template, backup: SourceBackup | None = BACKUP, **kwargs) -> None:
    c.assert_standard_contract(
        t, repo=REPO, gates=GATES, deploy_stage="Prod", post_deploy=[POST],
        source_backup=backup, **kwargs,
    )


# --- off by default ---------------------------------------------------------------------------


def test_no_backup_unless_asked():
    t = build()
    assert [a["Name"] for a in stages(t)["Build"]["Actions"]] == ["Synth", "Compare-pipeline"]
    assert not [
        r for r in t.find_resources("AWS::CodeBuild::Project").values()
        if str(r["Properties"].get("Description", "")).endswith("/Build/Backup")
    ]
    c.assert_source_backup(t, REPO, None)


# --- the action -------------------------------------------------------------------------------


def test_backup_runs_beside_synth_on_the_source_artifact(tpl):
    build_stage = {a["Name"]: a for a in stages(tpl)["Build"]["Actions"]}
    assert set(build_stage) == {"Synth", "Backup", "Compare-pipeline"}
    backup, synth = build_stage["Backup"], build_stage["Synth"]
    assert backup["RunOrder"] == synth["RunOrder"] == 1
    assert backup["InputArtifacts"] == synth["InputArtifacts"] == [{"Name": "Specter099_demo_Source"}]
    assert "OutputArtifacts" not in backup
    # no new stage: the stage order (and every per-stage commit status) is unchanged
    assert list(stages(tpl)) == ["Source", "Build", "UpdatePipeline", "Gates", "Prod"]


def test_backup_is_given_the_commit_from_the_source_action(tpl):
    namespace = stages(tpl)["Source"]["Actions"][0]["Namespace"]
    env = json.loads(backup_action(tpl)["Configuration"]["EnvironmentVariables"])
    assert env == [{"name": COMMIT_ENV, "type": "PLAINTEXT", "value": f"#{{{namespace}.CommitId}}"}]
    assert namespace == "Source@Specter099_demo"


def test_backup_project_runs_only_the_construct_commands_on_small_lambda(tpl):
    props = backup_project(tpl)
    spec = json.loads(props["Source"]["BuildSpec"])
    assert spec == {"version": "0.2", "phases": {"build": {"commands": backup_commands()}}}
    assert props["Environment"]["Type"] == "LINUX_LAMBDA_CONTAINER"
    assert props["Environment"]["ComputeType"] == "BUILD_LAMBDA_1GB"
    assert props["Environment"]["Image"].endswith("lambda-standard:python3.12")
    assert props["Description"] == "Pipeline step demo-pipeline/Build/Backup"
    assert {"Key": "specter:pipeline", "Value": "demo"} in props["Tags"]


def test_default_prefix_and_owner(tpl):
    assert project_env(tpl) == {
        "CI": "true",
        BUCKET_ENV: "my-backups",
        PREFIX_ENV: "pipeline-source/Specter099/demo/",
        OWNER_ENV: {"Ref": "AWS::AccountId"},
    }


def test_custom_prefix_and_owner():
    backup = SourceBackup(bucket="org-backups", prefix="repos/demo/", bucket_owner="111122223333")
    t = build(source_backup=backup)
    assert project_env(t) == {
        "CI": "true", BUCKET_ENV: "org-backups", PREFIX_ENV: "repos/demo/", OWNER_ENV: "111122223333",
    }
    contract(t, backup)


def test_arm_pipelines_back_up_on_arm():
    t = build(source_backup=BACKUP, arch=Arch.ARM64)
    assert backup_project(t)["Environment"]["Type"] == "ARM_LAMBDA_CONTAINER"


def test_a_bucket_made_in_the_same_app_is_accepted():
    app = cdk.App()
    stack = cdk.Stack(app, "PipelineStack", env=ENV)
    bucket = s3.Bucket(stack, "Backups", versioned=True)
    backup = SourceBackup(bucket=bucket.bucket_name)
    StandardPipeline(
        stack, "P", repo=REPO, connection_arn="arn:aws:codeconnections:us-east-1:000000000000:connection/abc",
        application_stage=AppStage(app, "Prod", env=ENV), gates=GATES,
        synth_commands=["cdk synth"], post_deploy=[POST], source_backup=backup,
    )
    t = Template.from_stack(stack)
    assert set(project_env(t)[BUCKET_ENV]) == {"Ref"}
    c.assert_source_backup(t, REPO, backup)


# --- the role ---------------------------------------------------------------------------------


def _role_statements(t: Template) -> list[dict]:
    role = backup_project(t)["ServiceRole"]["Fn::GetAtt"][0]
    return [
        st
        for r in t.find_resources("AWS::IAM::Policy").values()
        if {x.get("Ref") for x in r["Properties"]["Roles"]} == {role}
        for st in r["Properties"]["PolicyDocument"]["Statement"]
    ]


def test_role_puts_under_the_repo_prefix_only_in_the_expected_account(tpl):
    on_backup = [st for st in _role_statements(tpl) if "my-backups" in json.dumps(st["Resource"])]
    assert on_backup == [
        {
            "Action": "s3:PutObject",
            "Condition": {"StringEquals": {"aws:ResourceAccount": {"Ref": "AWS::AccountId"}}},
            "Effect": "Allow",
            "Resource": {
                "Fn::Join": ["", ["arn:", {"Ref": "AWS::Partition"}, ":s3:::my-backups/pipeline-source/Specter099/demo/*"]]
            },
        }
    ]


def test_role_cannot_read_list_or_delete_backups(tpl):
    actions = {a for st in _role_statements(tpl) for a in st["Action"] if "my-backups" in json.dumps(st["Resource"])}
    assert not {a for a in actions if a.startswith(("s3:Get", "s3:List", "s3:Delete"))}


def test_action_role_is_assumed_by_the_pipeline_role_only(tpl):
    role_arn = backup_action(tpl)["RoleArn"]["Fn::GetAtt"][0]
    trust = tpl.to_json()["Resources"][role_arn]["Properties"]["AssumeRolePolicyDocument"]["Statement"]
    assert [st["Principal"] for st in trust] == [{"AWS": {"Fn::GetAtt": ["PCodePipelineRole8EDFAE72", "Arn"]}}]


# --- the contract -----------------------------------------------------------------------------


def test_standard_contract_holds_with_a_backup(tpl):
    contract(tpl)


def test_contract_needs_the_backup_declared(tpl):
    with pytest.raises(AssertionError, match="Build stage actions"):
        contract(tpl, backup=None)
    with pytest.raises(AssertionError, match="Build stage actions"):
        contract(build(), backup=BACKUP)


def _mutated(change) -> Template:
    doc = copy.deepcopy(build(source_backup=BACKUP).to_json())
    change(doc["Resources"])
    return Template.from_json(doc)


def _role_policy(res) -> list:
    action = next(
        a for r in res.values() if r["Type"] == "AWS::CodePipeline::Pipeline"
        for s in r["Properties"]["Stages"] for a in s["Actions"] if a["Name"] == "Backup"
    )
    role = res[action["Configuration"]["ProjectName"]["Ref"]]["Properties"]["ServiceRole"]["Fn::GetAtt"][0]
    return next(
        r["Properties"]["PolicyDocument"]["Statement"] for r in res.values()
        if r["Type"] == "AWS::IAM::Policy" and {x["Ref"] for x in r["Properties"]["Roles"]} == {role}
    )


def _backup_props(res) -> dict:
    return next(
        r["Properties"] for r in res.values()
        if r["Type"] == "AWS::CodeBuild::Project" and str(r["Properties"].get("Description")).endswith("/Build/Backup")
    )


def _backup_cfg(res) -> dict:
    pipe = next(r for r in res.values() if r["Type"] == "AWS::CodePipeline::Pipeline")
    build_stage = next(s for s in pipe["Properties"]["Stages"] if s["Name"] == "Build")
    return next(a for a in build_stage["Actions"] if a["Name"] == "Backup")


@pytest.mark.parametrize(
    ("extra", "match"),
    [
        ({"Effect": "Allow", "Action": "s3:DeleteObject", "Resource": "arn:aws:s3:::my-backups/*"}, "DeleteObject"),
        ({"Effect": "Allow", "Action": "s3:GetObject", "Resource": "arn:aws:s3:::my-backups/*"}, "GetObject"),
        ({"Effect": "Allow", "Action": "s3:ListBucket", "Resource": "arn:aws:s3:::my-backups"}, "ListBucket"),
        ({"Effect": "Allow", "Action": "s3:*", "Resource": "*"}, "allowed s3:|outside"),
        ({"Effect": "Allow", "Action": "s3:PutObject", "Resource": "arn:aws:s3:::my-backups/*"}, "outside"),
    ],
)
def test_contract_rejects_more_access_to_the_backup_bucket(extra, match):
    t = _mutated(lambda res: _role_policy(res).append(extra))
    with pytest.raises(AssertionError, match=match):
        c.assert_source_backup(t, REPO, BACKUP)


def test_contract_rejects_a_put_without_the_owner_condition():
    def change(res):
        for st in _role_policy(res):
            st.pop("Condition", None)

    with pytest.raises(AssertionError, match="pin the bucket owner"):
        c.assert_source_backup(_mutated(change), REPO, BACKUP)


def test_contract_rejects_other_commands():
    def change(res):
        props = _backup_props(res)
        spec = json.loads(props["Source"]["BuildSpec"])
        spec["phases"]["build"]["commands"].insert(0, "./scripts/backup.sh")
        props["Source"]["BuildSpec"] = json.dumps(spec)

    with pytest.raises(AssertionError, match="commands other than"):
        c.assert_source_backup(_mutated(change), REPO, BACKUP)


def test_contract_rejects_an_extra_project_variable():
    def change(res):
        _backup_props(res)["Environment"]["EnvironmentVariables"].append(
            {"Name": "AWS_CONFIG_FILE", "Type": "PLAINTEXT", "Value": "./aws.cfg"}
        )

    with pytest.raises(AssertionError, match="project variables"):
        c.assert_source_backup(_mutated(change), REPO, BACKUP)


def test_contract_rejects_a_backup_that_waits_for_synth():
    with pytest.raises(AssertionError, match="beside Synth"):
        c.assert_source_backup(_mutated(lambda res: _backup_cfg(res).update(RunOrder=2)), REPO, BACKUP)


def test_contract_rejects_a_backup_of_another_artifact():
    def change(res):
        _backup_cfg(res)["InputArtifacts"] = [{"Name": "Synth_Output"}]

    with pytest.raises(AssertionError, match="source artifact"):
        c.assert_source_backup(_mutated(change), REPO, BACKUP)


def test_contract_rejects_a_fixed_commit():
    def change(res):
        _backup_cfg(res)["Configuration"]["EnvironmentVariables"] = json.dumps(
            [{"name": COMMIT_ENV, "type": "PLAINTEXT", "value": SHA}]
        )

    with pytest.raises(AssertionError, match="commit"):
        c.assert_source_backup(_mutated(change), REPO, BACKUP)


def test_contract_rejects_a_different_prefix():
    with pytest.raises(AssertionError, match="PREFIX"):
        c.assert_source_backup(build(source_backup=BACKUP), REPO, SourceBackup("my-backups", prefix="x/"))


# --- validation -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bucket",
    ["s3://my-backups", "my-backups/path", "My-Backups", "a", "-backups", "my..backups", "10.0.0.1", ""],
)
def test_bucket_must_be_a_bucket_name(bucket):
    with pytest.raises(ValueError, match="bucket must be an S3 bucket name"):
        SourceBackup(bucket=bucket)


@pytest.mark.parametrize(
    "prefix", ["", "demo", "/demo/", "demo//", "a/../b/", "./demo/", "demo/*/", "#{x}/", "de mo/"]
)
def test_prefix_must_be_folders_ending_in_a_slash(prefix):
    with pytest.raises(ValueError, match="prefix must be"):
        SourceBackup(bucket="my-backups", prefix=prefix)


@pytest.mark.parametrize("owner", ["12345", "1234567890123", "abcdefghijkl", 111122223333])
def test_owner_must_be_an_account_id(owner):
    with pytest.raises(ValueError, match="bucket_owner"):
        SourceBackup(bucket="my-backups", bucket_owner=owner)


def test_source_backup_must_be_a_source_backup():
    with pytest.raises(TypeError, match="SourceBackup"):
        build(source_backup="my-backups")


def test_bucket_names_with_dots_are_accepted():
    SourceBackup(bucket="backups.example-org")


# --- the commands, run for real against a stub aws --------------------------------------------


#: The stub aws keeps the file it was asked to upload (the value after --body).
_KEEP_BODY = 'while [ $# -gt 0 ]; do [ "$1" = --body ] && cp "$2" {dest}; shift; done\n'


@pytest.fixture
def run_env(tmp_path):
    src = tmp_path / "src"
    (src / "pkg").mkdir(parents=True)
    (src / "pkg" / "app.py").write_text("print('hi')\n")
    (src / "run.sh").write_text("#!/bin/sh\n")
    (src / "run.sh").chmod(0o755)
    (src / "secret-link").symlink_to("/etc/hostname")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "aws-calls"
    # records its arguments and keeps the file it was asked to upload
    (bin_dir / "aws").write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$@" > {calls}\n{_KEEP_BODY.format(dest=tmp_path / "uploaded.tar.gz")}'
    )
    (bin_dir / "aws").chmod(0o755)
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "CODEBUILD_SRC_DIR": str(src),
        BUCKET_ENV: "my-backups",
        PREFIX_ENV: "pipeline-source/Specter099/demo/",
        OWNER_ENV: "111122223333",
    }
    return tmp_path, env, calls


def _run(env, cwd) -> subprocess.CompletedProcess:
    # CodeBuild runs each command in turn and stops at the first that fails. The archive goes to
    # the test's own directory so parallel workers never share /tmp/source.tar.gz.
    archive = os.path.join(os.path.dirname(env["CODEBUILD_SRC_DIR"]), "source.tar.gz")
    script = "\n".join(f"{cmd.replace(ARCHIVE, archive)} || exit $?" for cmd in backup_commands())
    return subprocess.run(["sh", "-c", script], env=env, cwd=cwd, capture_output=True, text=True, check=False)


@pytest.mark.skipif(shutil.which("tar") is None, reason="needs tar")
def test_commands_upload_the_checkout_as_a_tarball_named_by_commit(run_env):
    tmp, env, calls = run_env
    done = _run({**env, COMMIT_ENV: SHA}, env["CODEBUILD_SRC_DIR"])
    assert done.returncode == 0, done.stderr
    assert calls.read_text().splitlines() == [
        "s3api", "put-object", "--expected-bucket-owner", "111122223333", "--bucket", "my-backups",
        "--key", f"pipeline-source/Specter099/demo/{SHA}.tar.gz", "--body", str(tmp / "source.tar.gz"),
        "--output", "text", "--query", "ETag",
    ]
    assert f"backed up to s3://my-backups/pipeline-source/Specter099/demo/{SHA}.tar.gz" in done.stdout
    with tarfile.open(tmp / "uploaded.tar.gz") as tar:
        members = {m.name: m for m in tar.getmembers()}
        assert {"./pkg/app.py", "./run.sh", "./secret-link"} <= set(members)
        assert tar.extractfile("./pkg/app.py").read() == b"print('hi')\n"
        assert members["./run.sh"].mode & 0o111, "the executable bit is kept"
        # a symlink is kept as a link, never followed out of the checkout
        assert members["./secret-link"].issym() and members["./secret-link"].linkname == "/etc/hostname"


@pytest.mark.parametrize("commit", ["", "#{Source@Specter099_demo.CommitId}", "main", SHA[:39], SHA + "x", SHA.upper()])
def test_commands_refuse_anything_but_a_commit_id(run_env, commit):
    _, env, calls = run_env
    done = _run({**env, COMMIT_ENV: commit}, env["CODEBUILD_SRC_DIR"])
    assert done.returncode != 0
    assert "not a commit id" in done.stdout
    assert not calls.exists(), "nothing is uploaded"


def test_sha256_commit_ids_are_accepted(run_env):
    _, env, calls = run_env
    done = _run({**env, COMMIT_ENV: "a" * 64}, env["CODEBUILD_SRC_DIR"])
    assert done.returncode == 0, done.stderr
    args = calls.read_text().splitlines()
    assert args[args.index("--key") + 1].endswith("a" * 64 + ".tar.gz")


# --- Git history (history_schedule) -----------------------------------------------------------

HISTORY = SourceBackup(bucket="my-backups", history_schedule="cron(17 3 * * ? *)")


@pytest.fixture(scope="module")
def htpl() -> Template:
    return build(source_backup=HISTORY)


def history_project(t: Template) -> tuple[str, dict]:
    (found,) = [
        (lid, r["Properties"]) for lid, r in t.find_resources("AWS::CodeBuild::Project").items()
        if r["Properties"].get("Name") == "demo-history-backup"
    ]
    return found


def test_no_history_backup_unless_scheduled(tpl):
    assert not [
        r for r in tpl.find_resources("AWS::CodeBuild::Project").values()
        if r["Properties"].get("Name") == "demo-history-backup"
    ]


def test_history_backup_clones_the_branch_in_full_through_the_connection(htpl):
    _, props = history_project(htpl)
    assert props["Source"]["Location"] == "https://github.com/Specter099/demo.git"
    assert props["Source"]["Auth"] == {
        "Type": "CODECONNECTIONS", "Resource": "arn:aws:codeconnections:us-east-1:000000000000:connection/abc"
    }
    assert "GitCloneDepth" not in props["Source"], "no depth means CodeBuild clones every commit"
    assert props["SourceVersion"] == "main"
    assert props["Triggers"] == {"Webhook": False}
    assert props["Environment"]["Type"] == "LINUX_LAMBDA_CONTAINER"
    assert json.loads(props["Source"]["BuildSpec"])["phases"]["build"]["commands"] == history_commands()


def test_history_backup_writes_under_its_own_prefix(htpl):
    _, props = history_project(htpl)
    env = {v["Name"]: v["Value"] for v in props["Environment"]["EnvironmentVariables"]}
    assert env[PREFIX_ENV] == "pipeline-history/Specter099/demo/"
    assert env[OWNER_ENV] == {"Ref": "AWS::AccountId"}


def test_history_backup_is_scheduled_and_reports_failures(htpl):
    lid, _ = history_project(htpl)
    rules = htpl.find_resources("AWS::Events::Rule").values()
    schedules = [r["Properties"]["ScheduleExpression"] for r in rules
                 if r["Properties"].get("Targets", [{}])[0].get("Arn") == {"Fn::GetAtt": [lid, "Arn"]}]
    assert schedules == ["cron(17 3 * * ? *)"]
    (failed,) = [r["Properties"] for r in rules
                 if r["Properties"].get("EventPattern", {}).get("detail", {}).get("project-name") == [{"Ref": lid}]]
    assert failed["Targets"][0]["Arn"] == {"Ref": "PNotifications26739D75"}


def test_history_connection_grant_is_ordered_before_the_project(htpl):
    doc = htpl.to_json()["Resources"]
    lid, _ = history_project(htpl)
    (grant,) = [d for d in doc[lid].get("DependsOn", []) if "ConnectionGrant" in d]
    assert doc[grant]["Properties"]["PolicyDocument"]["Statement"][0]["Action"] == [
        "codeconnections:GetConnectionToken", "codeconnections:GetConnection"
    ]


def test_standard_contract_holds_with_history(htpl):
    contract(htpl, HISTORY)


def test_contract_needs_the_history_declared(htpl):
    with pytest.raises(AssertionError, match="history_schedule is not set"):
        c.assert_source_backup(htpl, REPO, BACKUP)
    with pytest.raises(AssertionError, match="expected one Git history"):
        c.assert_source_backup(build(source_backup=BACKUP), REPO, HISTORY)


def _hmutated(change) -> Template:
    doc = copy.deepcopy(build(source_backup=HISTORY).to_json())
    res = doc["Resources"]
    (props,) = [r["Properties"] for r in res.values() if r["Properties"] and r["Properties"].get("Name") == "demo-history-backup"]
    change(res, props)
    return Template.from_json(doc)


def _hrole_policy(res, props) -> list:
    role = props["ServiceRole"]["Fn::GetAtt"][0]
    return next(
        r["Properties"]["PolicyDocument"]["Statement"] for r in res.values()
        if r["Type"] == "AWS::IAM::Policy" and {x["Ref"] for x in r["Properties"]["Roles"]} == {role}
        and "DefaultPolicy" in json.dumps(r["Properties"]["PolicyName"])
    )


@pytest.mark.parametrize(
    ("change", "match"),
    [
        (lambda res, p: p["Source"].update(GitCloneDepth=1), "shallow"),
        (lambda res, p: p.update(SourceVersion="dev"), "checks out"),
        (lambda res, p: p["Source"].update(Location="https://github.com/Specter099/other.git"), "clones"),
        (lambda res, p: p["Source"]["Auth"].update(Resource="arn:aws:codeconnections:us-east-1:000000000000:connection/x"), "another connection"),
        (lambda res, p: p["Source"].update(BuildSpec=json.dumps({"version": "0.2", "phases": {"build": {"commands": ["./backup.sh"]}}})), "commands other than"),
        (lambda res, p: _hrole_policy(res, p).append({"Effect": "Allow", "Action": "s3:DeleteObject", "Resource": "arn:aws:s3:::my-backups/*"}), "DeleteObject"),
        (lambda res, p: _hrole_policy(res, p).append({"Effect": "Allow", "Action": "codeconnections:UseConnection", "Resource": "*"}), "more of the connection"),
    ],
)
def test_contract_rejects_a_weaker_history_backup(change, match):
    with pytest.raises(AssertionError, match=match):
        c.assert_source_backup(_hmutated(change), REPO, HISTORY)


@pytest.mark.parametrize("schedule", ["daily", "cron(0 3 * * ? *", "at(2026-01-01T00:00)"])
def test_history_schedule_must_be_cron_or_rate(schedule):
    with pytest.raises(ValueError, match="history_schedule"):
        SourceBackup(bucket="my-backups", history_schedule=schedule)


def test_history_prefix_needs_a_schedule_and_folders():
    with pytest.raises(ValueError, match="needs history_schedule"):
        SourceBackup(bucket="my-backups", history_prefix="h/")
    with pytest.raises(ValueError, match="history_prefix must be"):
        SourceBackup(bucket="my-backups", history_schedule="rate(1 day)", history_prefix="h")
    assert SourceBackup(bucket="b-b", history_schedule="rate(1 day)", history_prefix="h/x/").history_key_prefix(REPO) == "h/x/"


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
@pytest.mark.parametrize("detached", [False, True], ids=["on-branch", "detached"])
def test_history_commands_bundle_every_ref_and_restore(tmp_path, detached):
    """Laid out like CodeBuild's clone: only the checked-out branch is under refs/heads; every
    other branch is refs/remotes/origin/*. The restore must bring back every branch and tag as on
    GitHub, including a commit that exists only on another branch."""
    env_git = {**os.environ, "HOME": str(tmp_path), "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    origin = tmp_path / "origin"
    origin.mkdir()
    src = tmp_path / "src"

    def git(*args, cwd=origin):
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env=env_git).stdout

    git("init", "-q", "-b", "main")
    for i in range(3):
        (origin / "f.txt").write_text(f"v{i}\n")
        git("add", "f.txt")
        git("commit", "-q", "-m", f"c{i}")
    git("tag", "v1")
    git("checkout", "-q", "-b", "claude/feature")
    (origin / "g.txt").write_text("only on the feature branch\n")
    git("add", "g.txt")
    git("commit", "-q", "-m", "feature only")
    feature_only = git("rev-parse", "HEAD").strip()
    git("checkout", "-q", "main")
    git("clone", "-q", str(origin), str(src), cwd=tmp_path)
    if detached:
        git("checkout", "-q", "--detach", cwd=src)
    assert "refs/heads/claude/feature" not in git("for-each-ref", "--format=%(refname)", cwd=src)
    head = git("rev-parse", "HEAD", cwd=src).strip()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "aws-calls"
    (bin_dir / "aws").write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$@" > {calls}\n{_KEEP_BODY.format(dest=tmp_path / "uploaded.bundle")}'
    )
    (bin_dir / "aws").chmod(0o755)
    bundle = tmp_path / "history.bundle"
    script = "\n".join(f"{cmd.replace(BUNDLE, str(bundle))} || exit $?" for cmd in history_commands())
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "HOME": str(tmp_path), "CODEBUILD_SRC_DIR": str(src),
           BUCKET_ENV: "my-backups", PREFIX_ENV: "pipeline-history/Specter099/demo/", OWNER_ENV: "111122223333"}
    done = subprocess.run(["sh", "-c", script], env=env, cwd=src, capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stdout + done.stderr
    args = calls.read_text().splitlines()
    assert args[:6] == ["s3api", "put-object", "--expected-bucket-owner", "111122223333", "--bucket", "my-backups"]
    assert args[6] == "--key"
    assert re.fullmatch(rf"pipeline-history/Specter099/demo/\d{{4}}-\d{{2}}-\d{{2}}-{head}\.bundle", args[7])
    assert args[8:] == ["--body", str(bundle), "--output", "text", "--query", "ETag"]
    assert "refs/tags/v1" in done.stdout and "refs/heads/claude/feature" in done.stdout
    # the documented restore: every branch and tag, exactly as on the origin, and nothing else
    restored = tmp_path / "restored"
    git("clone", "-q", "--mirror", str(tmp_path / "uploaded.bundle"), str(restored), cwd=tmp_path)
    refs = set(git("for-each-ref", "--format=%(refname) %(objectname)", cwd=restored).splitlines())
    assert refs == set(git("for-each-ref", "--format=%(refname) %(objectname)", "refs/heads", "refs/tags").splitlines())
    assert git("rev-list", "--count", "main", cwd=restored).strip() == "3"
    assert git("cat-file", "-t", feature_only, cwd=restored).strip() == "commit"
    # a plain clone also gets every commit (the other branches as origin/*)
    plain = tmp_path / "plain"
    git("clone", "-q", str(tmp_path / "uploaded.bundle"), str(plain), cwd=tmp_path)
    assert git("cat-file", "-t", feature_only, cwd=plain).strip() == "commit"


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_history_commands_refuse_a_shallow_clone(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    env_git = {**os.environ, "HOME": str(tmp_path), "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    for cmd in (["init", "-q", "-b", "main"], ["commit", "-q", "--allow-empty", "-m", "a"], ["commit", "-q", "--allow-empty", "-m", "b"]):
        subprocess.run(["git", *cmd], cwd=origin, check=True, env=env_git)
    shallow = tmp_path / "shallow"
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{origin}", str(shallow)], check=True, env=env_git)
    script = "\n".join(f"{cmd} || exit $?" for cmd in history_commands()[:2])
    done = subprocess.run(["sh", "-c", script], env={**env_git, "CODEBUILD_SRC_DIR": str(shallow)}, cwd=shallow,
                          capture_output=True, text=True, check=False)
    assert done.returncode != 0
    assert "shallow clone" in done.stdout


# --- the upload commands parse with the real AWS CLI ---------------------------------------------


@pytest.mark.skipif(shutil.which("aws") is None, reason="needs the AWS CLI")
@pytest.mark.parametrize("commands", [backup_commands, history_commands], ids=["source", "history"])
def test_the_upload_command_is_one_the_real_aws_cli_accepts(tmp_path, commands):
    """The stub above accepts any arguments; the real CLI does not. `aws s3 cp` has no
    --expected-bucket-owner, and v0.9.0 failed on its first live run because of it. Here the
    command goes to the real CLI with an endpoint nothing listens on: it must get as far as trying
    to connect, which only happens once every option has been accepted."""
    (upload,) = [c for c in commands() if c.startswith("aws ")]
    body = tmp_path / "file"
    body.write_bytes(b"x")
    upload = upload.replace(ARCHIVE, str(body)).replace(BUNDLE, str(body))
    upload = upload.replace("$(git rev-parse HEAD)", SHA)
    env = {
        **os.environ,
        "AWS_ENDPOINT_URL": "http://127.0.0.1:9",
        "AWS_ACCESS_KEY_ID": "AKIAEXAMPLE",
        "AWS_SECRET_ACCESS_KEY": "example",
        "AWS_DEFAULT_REGION": "us-east-1",
        "AWS_CONFIG_FILE": str(tmp_path / "none"),
        "AWS_SHARED_CREDENTIALS_FILE": str(tmp_path / "none"),
        "AWS_MAX_ATTEMPTS": "1",
        BUCKET_ENV: "my-backups",
        PREFIX_ENV: "pipeline-source/Specter099/demo/",
        OWNER_ENV: "111122223333",
        COMMIT_ENV: SHA,
    }
    done = subprocess.run(["sh", "-c", upload], env=env, capture_output=True, text=True, check=False, timeout=60)
    out = done.stdout + done.stderr
    assert done.returncode != 0  # nothing is listening
    assert "Could not connect to the endpoint URL" in out, out
    assert "Unknown options" not in out and "usage:" not in out, out
