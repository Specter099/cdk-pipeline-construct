"""The AWS-run pin updater: what it does to a repo, and what its project may do."""

import base64
import json
import re
import subprocess

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Match, Template

from specter_pipeline import testing as c
from updater import update as u
from updater.stack import PROJECT_NAME, PipelinePinUpdaterStack

CONSTRUCT = "octo/construct"
REPO = "octo/app"
OLD, NEW, TIP = "a" * 40, "b" * 40, "c" * 40
TAG = "v2.0.0"
BRANCH = f"specter-pipeline/{TAG}"


def pins(sha, note="v1.0.0"):
    return (
        "aws-cdk-lib==2.278.0\n"
        f"specter-pipeline @ git+https://github.com/{CONSTRUCT}.git@{sha}  # {note}\n"
        "constructs>=10\n"
    )


class FakeGitHub:
    """Just enough of the API, keeping state, so a second run sees what the first one left."""

    def __init__(self, pin=OLD, *, archived=False, compare="ahead"):
        self.files = {"main": pins(pin)}
        self.pulls = []
        self.archived, self.compare = archived, compare
        self.compare_files = None  # the comparison's changed files, when a test sets them
        self.writes = []
        self.refuse = set()  # (method, path ending) answered with an error, once each

    def pull(self, branch, state="open", kind="Bot", repo=REPO):
        number = len(self.pulls) + 1
        self.pulls.append({
            "number": number, "state": state, "html_url": f"https://github.com/{REPO}/pull/{number}",
            "head": {"ref": branch, "repo": {"full_name": repo}}, "user": {"type": kind},
        })
        return self.pulls[-1]

    def __call__(self, method, path, body=None):
        if method != "GET":
            for rule in list(self.refuse):
                if method == rule[0] and path.endswith(rule[1]):
                    self.refuse.remove(rule)
                    raise RuntimeError("GitHub: 403")
            self.writes.append((method, path))
        if path.startswith(f"repos/{CONSTRUCT}/compare/"):
            if self.compare_files is None:
                return {"status": self.compare}
            return {"status": self.compare, "files": self.compare_files}
        rest = path.removeprefix(f"repos/{REPO}")
        if method == "GET" and rest == "":
            return {"archived": self.archived, "default_branch": "main"}
        if rest.startswith("/contents/"):
            if method == "PUT":
                assert body["sha"] == f"blob-{body['branch']}"
                self.files[body["branch"]] = base64.b64decode(body["content"]).decode()
                return {}
            ref = rest.partition("ref=")[2].replace("%2F", "/")
            if self.files.get(ref) is None:
                return None
            content = base64.encodebytes(self.files[ref].encode()).decode()
            return {"content": content, "sha": f"blob-{ref}"}
        if rest.startswith("/git/ref/heads/"):
            return {"object": {"sha": TIP}} if rest[len("/git/ref/heads/"):] in self.files else None
        if rest == "/git/refs":
            assert body["sha"] == TIP
            self.files[body["ref"].removeprefix("refs/heads/")] = self.files["main"]
            return {}
        if method == "GET" and rest.startswith("/pulls?state=all"):
            head = re.search(r"head=octo%3A([^&]+)", rest).group(1).replace("%2F", "/")
            return [p for p in self.pulls if p["head"]["ref"] == head]
        if method == "GET" and rest.startswith("/pulls?state=open"):
            return [p for p in self.pulls if p["state"] == "open"]
        if rest == "/pulls":
            assert body["base"] == "main"
            return self.pull(body["head"])
        if method == "PATCH":
            self.pulls[int(rest.rpartition("/")[2]) - 1]["state"] = body["state"]
            return {}
        if rest.endswith("/comments"):
            return {}
        raise AssertionError(f"unexpected {method} {path}")


def run(gh, **kwargs):
    return u.update(gh, REPO, CONSTRUCT, TAG, NEW, **kwargs)


def test_opens_a_pr_that_changes_only_the_pin():
    gh = FakeGitHub()
    assert run(gh) == f"opened https://github.com/{REPO}/pull/1"
    assert gh.files[BRANCH] == pins(NEW, TAG)
    assert gh.files["main"] == pins(OLD)
    writes = list(gh.writes)
    assert "already open" in run(gh)
    assert gh.writes == writes, "a second run changes nothing"


def test_up_to_date_archived_and_unpinned_repos_are_left_alone():
    for gh in (FakeGitHub(NEW), FakeGitHub(archived=True), FakeGitHub(compare="behind")):
        run(gh)
        assert not gh.writes
    gh = FakeGitHub()
    gh.files["main"] = None
    assert "skipped" in run(gh)
    gh.files["main"] = "aws-cdk-lib\n"
    with pytest.raises(RuntimeError, match="no pin"):
        run(gh)
    assert not gh.writes


@pytest.mark.parametrize("step", [("PUT", "/requirements-pipeline.txt"), ("POST", "/pulls")])
def test_a_run_that_stopped_halfway_is_completed_by_the_next(step):
    """The old workflow took the branch such a run left behind for a finished job."""
    gh = FakeGitHub()
    gh.refuse.add(step)
    with pytest.raises(RuntimeError):
        run(gh)
    assert BRANCH in gh.files and not gh.pulls
    assert run(gh).startswith("opened")
    assert gh.files[BRANCH] == pins(NEW, TAG)


def test_a_pr_someone_closed_stays_closed():
    gh = FakeGitHub()
    gh.pull(BRANCH, state="closed")
    assert "not opening it again" in run(gh)
    assert not gh.writes


def test_closes_only_its_own_older_prs():
    gh = FakeGitHub()
    old = gh.pull("specter-pipeline/v1.5.0")
    others = [
        gh.pull("specter-pipeline/v1.5.0", kind="User"),
        gh.pull("specter-pipeline/v1.5.0", repo="fork/app"),
        gh.pull("feature/x"),
    ]
    run(gh)
    assert old["state"] == "closed"
    assert {p["state"] for p in others} == {"open"}
    assert gh.pulls[-1]["state"] == "open"


def test_a_dry_run_writes_nothing():
    gh = FakeGitHub()
    gh.pull("specter-pipeline/v1.5.0")
    assert "would open" in run(gh, dry_run=True)
    gh.pull(BRANCH)
    run(gh, dry_run=True)
    assert not gh.writes


def _file(name, patch="@@ -1 +1 @@\n-a\n+b", **more):
    return {"filename": name, "patch": patch, **more}


VERSION_ONLY = '@@ -4,7 +4,7 @@ build-backend\n name = "specter-pipeline"\n-version = "0.21.0"\n+version = "0.22.0"\n description = "x"'


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        ([_file("console/web/batch.js"), _file("README.md"), _file("tests/test_x.py")], False),
        ([_file("updater/update.py"), _file("pyproject.toml", VERSION_ONLY)], False),
        ([], False),
        ([_file("README.md"), _file("specter_pipeline/gate.py")], True),
        # moved out of the library: the old name counts
        ([_file("docs/gate.py", previous_filename="specter_pipeline/gate.py")], True),
        ([_file("pyproject.toml", VERSION_ONLY + '\n-    "aws-cdk-lib>=2.200"\n+    "aws-cdk-lib>=2.279"')], True),
        # GitHub sends no patch for a large or binary change: unknown, so it counts
        ([{"filename": "pyproject.toml"}], True),
        ([_file("README.md")] * u.COMPARE_FILE_LIMIT, True),
        (None, True),
    ],
)
def test_only_a_release_that_cannot_change_a_pipeline_is_skipped(files, expected):
    compared = {"status": "ahead"} if files is None else {"status": "ahead", "files": files}
    assert u.changes_pipelines(compared) is expected


def test_a_release_that_changes_no_pipeline_code_opens_nothing():
    gh = FakeGitHub()
    gh.compare_files = [_file("console/web/batch.js"), _file("pyproject.toml", VERSION_ONLY)]
    assert run(gh) == f"{TAG} changes no pipeline code since the pin, left alone"
    assert gh.writes == [] and gh.pulls == []
    gh.compare_files = [_file("specter_pipeline/pipeline.py")]
    assert run(gh).startswith("opened ")


def _main(monkeypatch, *, days, today, urgent=False, dry_run=False):
    """Run main() on a given day of the month; returns (exit code, repos it went on to update)."""
    updated = []
    monkeypatch.setenv("CONSTRUCT", CONSTRUCT)
    monkeypatch.setenv("ROLLOUT_DAYS", days)
    monkeypatch.setenv("DRY_RUN", "true" if dry_run else "false")
    monkeypatch.setattr(u, "connection_token", lambda source: "secret-token")
    monkeypatch.setattr(u, "latest_release", lambda gh, construct: (TAG, NEW))
    monkeypatch.setattr(u, "pipeline_repos", lambda owner: [REPO])
    monkeypatch.setattr(u, "update", lambda gh, repo, *a, **k: updated.append(repo) or "opened")
    body = "## What's Changed\n* fix: close a hole [URGENT] by @x in #1" if urgent else "notes"
    monkeypatch.setattr(u.GitHub, "__call__", lambda self, method, path, body_=None: {"name": TAG, "body": body})

    class Day(u.datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2027, 1, today, 14, 23, tzinfo=tz)

    monkeypatch.setattr(u.datetime, "datetime", Day)
    return u.main(), updated


def test_an_ordinary_release_waits_for_a_rollout_day(monkeypatch, capsys):
    assert _main(monkeypatch, days="1,2,3,15,16,17", today=9) == (0, [])
    assert "waits for a rollout day (1, 2, 3, 15, 16, 17" in capsys.readouterr().out
    assert _main(monkeypatch, days="1,2,3,15,16,17", today=15) == (0, [REPO])


def test_an_urgent_release_and_a_dry_run_do_not_wait(monkeypatch):
    assert _main(monkeypatch, days="1,15", today=9, urgent=True) == (0, [REPO])
    assert _main(monkeypatch, days="1,15", today=9, dry_run=True) == (0, [REPO])


def test_without_rollout_days_every_run_sends_the_release(monkeypatch):
    assert _main(monkeypatch, days="", today=9) == (0, [REPO])
    assert _main(monkeypatch, days="any", today=9) == (0, [REPO])
    with pytest.raises(SystemExit, match="ROLLOUT_DAYS"):
        _main(monkeypatch, days="monday", today=9)
    with pytest.raises(SystemExit, match="ROLLOUT_DAYS"):
        _main(monkeypatch, days="1,40", today=9)


def test_repos_come_from_the_accounts_pipelines(monkeypatch):
    repos = {"p1": "Octo/b", "p2": "octo/a", "p3": "other/c", "p4": "octo/a", "p5": None}

    def aws(*args):
        if args[1] == "list-pipelines":
            return {"pipelines": [{"name": n} for n in repos]}
        repo = repos[args[3]]
        action = {"configuration": {"FullRepositoryId": repo}} if repo else {}
        return {"pipeline": {"stages": [{"actions": [action]}]}}

    monkeypatch.setattr(u, "aws", aws)
    assert u.pipeline_repos("octo") == ["Octo/b", "octo/a"]


def test_one_failing_repo_does_not_stop_the_others_but_fails_the_run(monkeypatch, capsys):
    monkeypatch.setenv("CONSTRUCT", CONSTRUCT)
    monkeypatch.setattr(u, "connection_token", lambda source: "secret-token")
    monkeypatch.setattr(u, "latest_release", lambda gh, construct: (TAG, NEW))
    monkeypatch.setattr(u, "pipeline_repos", lambda owner: ["octo/bad", "octo/good"])

    def update(gh, repo, *args, **kwargs):
        if repo == "octo/bad":
            raise RuntimeError("boom")
        return "opened"

    monkeypatch.setattr(u, "update", update)
    assert u.main() == 1
    out = capsys.readouterr().out
    assert "octo/bad: FAILED: boom" in out and "octo/good: opened" in out
    assert "secret-token" not in out
    monkeypatch.setattr(u, "pipeline_repos", lambda owner: ["octo/good"])
    assert u.main() == 0
    monkeypatch.setattr(u, "pipeline_repos", lambda owner: [])
    assert u.main() == 1, "no pipelines at all means something is wrong"


def test_the_token_comes_from_the_source_repos_credential(monkeypatch, tmp_path):
    """Real git, with a helper that answers only for the source repo, as CodeBuild's does."""
    helper = tmp_path / "helper"
    helper.write_text(
        "#!/bin/sh\n"
        f"grep -qx 'path={CONSTRUCT}.git' && printf 'username=x\\npassword=tok\\n' || exit 0\n"
    )
    helper.chmod(0o755)
    config = tmp_path / "gitconfig"
    config.write_text(f"[credential]\n\thelper = {helper}\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.chdir(tmp_path)
    assert u.connection_token(CONSTRUCT) == "tok"
    with pytest.raises(SystemExit, match="no GitHub credential for octo/other: .+"):
        u.connection_token("octo/other")


# --- the stack ---------------------------------------------------------------------------------

CONN = f"arn:aws:codeconnections:us-east-1:{'0' * 12}:connection/abc"


@pytest.fixture(scope="module")
def tpl():
    app = cdk.App()
    return Template.from_stack(PipelinePinUpdaterStack(
        app, "Updater", connection_arn=CONN, notification_emails=["a@example.com"],
        env=cdk.Environment(account="0" * 12, region="us-east-1"),
        synthesizer=cdk.BootstraplessSynthesizer(),
    ))


def test_the_buildspec_carries_the_script_unchanged(tpl, tmp_path):
    (project,) = [r["Properties"] for r in c.projects(tpl).values()]
    assert project["Name"] == PROJECT_NAME
    assert project["Source"]["Auth"] == {"Type": "CODECONNECTIONS", "Resource": CONN}
    spec = json.loads(project["Source"]["BuildSpec"])
    assert spec["env"] == {"git-credential-helper": "yes"}
    write, start = spec["phases"]["build"]["commands"]
    target = tmp_path / "update.py"
    subprocess.run(["sh", "-ec", write.replace("/tmp/update.py", str(target))], check=True)
    with open(u.__file__) as f:
        assert target.read_text() == f.read()
    assert start == "python3 /tmp/update.py", "never a file from the checkout"


def test_nothing_starts_it_but_the_schedule(tpl):
    (project,) = [r["Properties"] for r in c.projects(tpl).values()]
    assert project.get("Triggers", {}).get("Webhook", False) is False
    tpl.has_resource_properties("AWS::Events::Rule", {"ScheduleExpression": "cron(23 14 * * ? *)"})


def test_the_project_is_told_the_rollout_days(tpl):
    (project,) = [r["Properties"] for r in c.projects(tpl).values()]
    env = {v["Name"]: v["Value"] for v in project["Environment"]["EnvironmentVariables"]}
    assert env["ROLLOUT_DAYS"] == "1,2,3,15,16,17"
    with pytest.raises(ValueError, match="rollout_days"):
        PipelinePinUpdaterStack(cdk.App(), "Bad", connection_arn=CONN, rollout_days=[0])


def test_the_role_reads_pipelines_and_the_connection_only(tpl):
    actions = set()
    for policy in tpl.find_resources("AWS::IAM::Policy").values():
        if any("Project" in r["Ref"] for r in policy["Properties"]["Roles"]):
            for s in policy["Properties"]["PolicyDocument"]["Statement"]:
                actions |= {s["Action"]} if isinstance(s["Action"], str) else set(s["Action"])
    assert {a for a in actions if a.split(":")[0] not in ("logs", "codebuild")} == {
        "codepipeline:ListPipelines", "codepipeline:GetPipeline",
        "codeconnections:GetConnectionToken", "codeconnections:GetConnection",
    }


def test_build_logs_expire(tpl):
    tpl.has_resource_properties("AWS::Logs::LogGroup", {
        "LogGroupName": f"/aws/codebuild/{PROJECT_NAME}/builds", "RetentionInDays": 90})


def test_a_failed_run_is_emailed(tpl):
    tpl.has_resource_properties("AWS::SNS::Subscription", {"Protocol": "email"})
    tpl.has_resource_properties("AWS::Events::Rule", {
        "EventPattern": {"detail": {"project-name": [PROJECT_NAME],
                                    "build-status": Match.array_with(["FAILED"])}},
    })
