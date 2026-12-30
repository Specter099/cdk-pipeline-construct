"""Open a pull request in every pipeline repo that is behind the construct's latest release.

Runs in CodeBuild (see stack.py), which embeds this file in its buildspec. Standard library only,
plus the image's ``git`` and ``aws``.

The repos are the ones this account's pipelines build from, so a new pipeline is covered without
any set-up in its repo, and no list of repo names has to live in this public repository.

For each repo whose requirements-pipeline.txt pins an older commit, the branch
``specter-pipeline/<tag>`` moves the pin to the release's commit, and a pull request is opened from
it. Running again is safe: whatever a run that stopped halfway left behind is completed. A pull
request that a person closed is not opened again. When a newer release has its pull request, the
updater's own older ones are closed.

A release that changes no pipeline code since a repo's pin (only the console, the updater, tests
or documents, say) opens nothing there: the repo's checks, its run and its approval would be paid
for and change nothing.

With ``ROLLOUT_DAYS`` set (days of the month, such as ``1,2,3,15,16,17``), releases go out only on
those days, so several releases reach the repos as one pull request. A release with ``[urgent]``
in its title or notes goes out on any day: a pull request title carrying it is enough, because the
generated notes quote it.

One repo's failure does not stop the others, but the run then ends with an error.
"""

from __future__ import annotations

import base64
import datetime
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.github.com"
FILE = "requirements-pipeline.txt"
BRANCH_PREFIX = "specter-pipeline/"
SHA = re.compile(r"[0-9a-f]{40}")
#: The library every pipeline is built from. A release that touches nothing here cannot change one.
LIBRARY = "specter_pipeline/"
PROJECT_FILE = "pyproject.toml"
URGENT = "[urgent]"
#: GitHub lists at most this many changed files in a comparison; at the limit, assume more.
COMPARE_FILE_LIMIT = 300


class GitHub:
    def __init__(self, token: str) -> None:
        self._token = token

    def __call__(self, method: str, path: str, body: dict | None = None):
        """The parsed answer, or None when a GET finds nothing (404)."""
        request = urllib.request.Request(
            f"{API}/{path}",
            method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self._token}",
                "User-Agent": "specter-pipeline-updater",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:  # nosec B310 (fixed https host)
                return json.loads(response.read() or b"null")
        except urllib.error.HTTPError as e:
            if e.code == 404 and method == "GET":
                return None
            detail = e.read()[:300].decode(errors="replace")
            raise RuntimeError(f"GitHub {method} {path}: {e.code} {detail}") from e


def connection_token(source: str) -> str:
    """The GitHub token CodeBuild cloned this build's source with, from its git credential helper.

    The helper answers for the project's own source repo, so the request names it: git leaves the
    path out unless ``useHttpPath`` is on."""
    answer = subprocess.run(
        ["git", "-c", "credential.useHttpPath=true", "credential", "fill"],
        input=f"protocol=https\nhost=github.com\npath={source}.git\n\n",
        capture_output=True, text=True, check=False, timeout=60,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    for line in answer.stdout.splitlines():
        key, _, value = line.partition("=")
        if key == "password" and value:
            return value
    # git's own words, never its output: that is where a credential would be.
    raise SystemExit(f"no GitHub credential for {source}: {answer.stderr.strip()[-500:]}")


def aws(*args: str) -> dict:
    run = subprocess.run(
        ["aws", *args, "--output", "json"], capture_output=True, text=True, check=False, timeout=120
    )
    if run.returncode:
        raise RuntimeError(f"aws {' '.join(args[:2])}: {run.stderr.strip()[-300:]}")
    return json.loads(run.stdout)


def pipeline_repos(owner: str) -> list[str]:
    """The repos of ``owner`` that this account's pipelines (in this region) build from."""
    repos = set()
    for summary in aws("codepipeline", "list-pipelines").get("pipelines", []):
        pipeline = aws("codepipeline", "get-pipeline", "--name", summary["name"])["pipeline"]
        for stage in pipeline["stages"]:
            for action in stage["actions"]:
                repo = action.get("configuration", {}).get("FullRepositoryId", "")
                if repo.partition("/")[0].lower() == owner.lower():
                    repos.add(repo)
    return sorted(repos)


def latest_release(gh: GitHub, construct: str) -> tuple[str, str] | None:
    release = gh("GET", f"repos/{construct}/releases/latest")
    if release is None:
        return None
    tag = release["tag_name"]
    sha = gh("GET", f"repos/{construct}/commits/{urllib.parse.quote(tag, safe='')}")["sha"]
    if not SHA.fullmatch(sha):
        raise RuntimeError(f"bad commit for {tag}: {sha!r}")
    return tag, sha


def changes_pipelines(compared: dict) -> bool:
    """Whether a comparison of two construct commits can change what a pipeline is.

    True unless it certainly cannot: every changed file is listed, none is in the library, and
    pyproject.toml changed at most its ``version`` line (its dependencies decide what a repo
    installs)."""
    files = compared.get("files")
    if files is None or len(files) >= COMPARE_FILE_LIMIT:
        return True
    for changed in files:
        names = {changed.get("filename", ""), changed.get("previous_filename", "")}
        if any(name.startswith(LIBRARY) for name in names):
            return True
        if PROJECT_FILE in names:
            patch = changed.get("patch")
            if not patch or len(names - {""}) > 1:
                return True
            edits = [
                line for line in patch.splitlines()
                if line[:1] in "+-" and not line.startswith(("+++", "---"))
            ]
            if not all(re.fullmatch(r'[+-]version = "[0-9]+\.[0-9]+\.[0-9]+"', line) for line in edits):
                return True
    return False


def rollout_days(text: str) -> frozenset[int]:
    """``ROLLOUT_DAYS`` as days of the month; empty or ``any`` means every day."""
    if text.strip().lower() == "any":
        return frozenset()
    if not re.fullmatch(r"[0-9, ]*", text):
        raise SystemExit(f"ROLLOUT_DAYS must be days of the month, got {text!r}")
    days = frozenset(int(part) for part in text.replace(" ", "").split(",") if part)
    if any(not 1 <= day <= 31 for day in days):
        raise SystemExit(f"ROLLOUT_DAYS must be days of the month, got {text!r}")
    return days


def is_urgent(gh: GitHub, construct: str, tag: str) -> bool:
    """Whether the release says it should not wait for a rollout day."""
    release = gh("GET", f"repos/{construct}/releases/tags/{urllib.parse.quote(tag, safe='')}") or {}
    return URGENT in f"{release.get('name') or ''}\n{release.get('body') or ''}".lower()


def read_pin(gh: GitHub, repo: str, ref: str, construct: str) -> tuple[str, str, str] | None:
    """(pinned commit, file text, file blob sha) at ``ref``; None without the file."""
    found = gh("GET", f"repos/{repo}/contents/{FILE}?ref={urllib.parse.quote(ref, safe='')}")
    if found is None:
        return None
    text = base64.b64decode(found["content"]).decode()
    pin = re.search(rf"{re.escape(construct)}\.git@([0-9a-f]{{40}})(?![0-9a-f])", text)
    if pin is None:
        raise RuntimeError(f"no pin to a commit of {construct} in {FILE}")
    return pin.group(1), text, found["sha"]


def move_pin(text: str, construct: str, tag: str, sha: str) -> str:
    return re.sub(
        rf"({re.escape(construct)}\.git@)[0-9a-f]{{40}}.*", rf"\g<1>{sha}  # {tag}", text
    )


def close_older(gh: GitHub, repo: str, branch: str, number: int) -> None:
    """Close the updater's own pull requests for earlier releases (never a person's)."""
    for pull in gh("GET", f"repos/{repo}/pulls?state=open&per_page=100") or []:
        head = pull["head"]
        if (
            head["ref"].startswith(BRANCH_PREFIX)
            and head["ref"] != branch
            and (head.get("repo") or {}).get("full_name", "").lower() == repo.lower()
            and pull["user"]["type"] == "Bot"
        ):
            gh("POST", f"repos/{repo}/issues/{pull['number']}/comments",
               {"body": f"Superseded by #{number}, which moves to a newer release."})
            gh("PATCH", f"repos/{repo}/pulls/{pull['number']}", {"state": "closed"})
            print(f"{repo}: closed #{pull['number']}, superseded by #{number}")


def update(gh: GitHub, repo: str, construct: str, tag: str, sha: str, *, dry_run: bool = False) -> str:
    """Bring one repo's pin to the release; returns what happened, for the log."""
    info = gh("GET", f"repos/{repo}")
    if info is None:
        raise RuntimeError("not found: is the connection's GitHub app installed on it?")
    if info["archived"]:
        return "archived, skipped"
    base = info["default_branch"]
    current = read_pin(gh, repo, base, construct)
    if current is None:
        return f"no {FILE}, skipped"
    pinned = current[0]
    if pinned == sha:
        return f"already on {tag}"
    # A repo can be pinned ahead of the last release (a commit of main): never move it back.
    compared = gh("GET", f"repos/{construct}/compare/{pinned}...{sha}")
    if compared is not None and compared["status"] == "behind":
        return f"pinned ahead of {tag}, left alone"
    if compared is not None and not changes_pipelines(compared):
        return f"{tag} changes no pipeline code since the pin, left alone"

    branch = f"{BRANCH_PREFIX}{tag}"
    owner = repo.partition("/")[0]
    head = urllib.parse.quote(f"{owner}:{branch}", safe="")
    pulls = gh("GET", f"repos/{repo}/pulls?state=all&head={head}&per_page=100") or []
    for pull in pulls:
        if pull["state"] == "open":
            if not dry_run:
                close_older(gh, repo, branch, pull["number"])
            return f"{pull['html_url']} is already open"
    if pulls:
        return f"{pulls[0]['html_url']} was closed, not opening it again"
    if dry_run:
        access = "" if info.get("permissions", {}).get("push") else " (but GitHub shows no push access)"
        return f"would open a pull request for {tag}{access}"

    if gh("GET", f"repos/{repo}/git/ref/heads/{branch}") is None:
        tip = gh("GET", f"repos/{repo}/git/ref/heads/{base}")["object"]["sha"]
        gh("POST", f"repos/{repo}/git/refs", {"ref": f"refs/heads/{branch}", "sha": tip})
    on_branch = read_pin(gh, repo, branch, construct)
    if on_branch is None:
        raise RuntimeError(f"{branch} exists but has no {FILE}")
    if on_branch[0] != sha:
        gh("PUT", f"repos/{repo}/contents/{FILE}", {
            "branch": branch,
            "message": f"build(deps): specter-pipeline {tag}",
            "content": base64.b64encode(move_pin(on_branch[1], construct, tag, sha).encode()).decode(),
            "sha": on_branch[2],
        })
    opened = gh("POST", f"repos/{repo}/pulls", {
        "title": f"build(deps): specter-pipeline {tag}",
        "head": branch,
        "base": base,
        "body": (
            f"Moves the specter-pipeline pin to [{tag}](https://github.com/{construct}/releases/tag/{tag})"
            f" (`{sha}`).\n\n"
            f"Changes since the current pin: https://github.com/{construct}/compare/{pinned}...{sha}\n\n"
            f"Opened by the pin updater in {construct} (`updater/`), which runs in AWS. Close this"
            " pull request to skip the release."
        ),
    })
    close_older(gh, repo, branch, opened["number"])
    return f"opened {opened['html_url']}"


def main() -> int:
    construct = os.environ["CONSTRUCT"]
    dry_run = os.environ.get("DRY_RUN", "") == "true"
    gh = GitHub(connection_token(construct))
    release = latest_release(gh, construct)
    if release is None:
        print(f"{construct} has no release yet; nothing to do")
        return 0
    tag, sha = release
    days = rollout_days(os.environ.get("ROLLOUT_DAYS", ""))
    today = datetime.datetime.now(datetime.UTC).day
    if days and today not in days and not dry_run and not is_urgent(gh, construct, tag):
        print(
            f"latest release {tag} waits for a rollout day ({', '.join(map(str, sorted(days)))} of "
            f"the month, UTC). Put {URGENT} in the release's title or notes to send it today."
        )
        return 0
    repos = pipeline_repos(construct.partition("/")[0])
    print(f"latest release {tag} ({sha}); {len(repos)} pipeline repos")
    if not repos:
        print("FAILED: found no pipelines to update")
        return 1
    failed = 0
    for repo in repos:
        try:
            print(f"{repo}: {update(gh, repo, construct, tag, sha, dry_run=dry_run)}")
        except Exception as e:  # noqa: BLE001 (the other repos still get their update)
            failed += 1
            print(f"{repo}: FAILED: {e}")
    if failed:
        print(f"{failed} of {len(repos)} repos failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
