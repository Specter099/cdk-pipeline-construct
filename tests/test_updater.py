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
            return {"status": self.compare}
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
    tpl.has_resource_properties("AWS::Events::Rule", {"ScheduleExpression": "cron(23 14 ? * MON *)"})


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
