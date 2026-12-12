"""The pipeline console's read API and the model behind it (console/lambda)."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "console" / "lambda"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import console_fixtures as fx
from pipeline_console_api import handler, model

CLAIMS = {"token_use": "access", "client_id": "client", "cognito:groups": "[approvers]"}


def view(**kwargs):
    kwargs.setdefault("state", fx.state())
    kwargs.setdefault("executions", fx.EXECUTIONS)
    return model.build_view(
        kwargs.get("definition", fx.definition()),
        kwargs["state"],
        kwargs["executions"],
        kwargs.get("actions", fx.ACTIONS),
        kwargs.get("get_execution", lambda i: pytest.fail(f"fetched {i}")),
    )


# --- the commit being approved ----------------------------------------------------------------


def test_the_waiting_approval_names_its_commit_and_the_newer_one_behind_it():
    (waiting,) = view()["waiting"]
    assert waiting["commit"]["short"] == fx.OLD[:7]
    assert waiting["commit"]["title"] == "chore: bump construct (#12)"
    assert waiting["commit"]["url"] == "https://github.com/owner/demo/pull/12"
    # listed once although two executions carry it
    assert [c["pr"] for c in waiting["newer"]] == [13]
    assert waiting["newerUnknown"] is False


def test_the_waiting_approval_lists_the_newer_run_queued_at_its_stage_with_its_plan():
    plan = {
        "pipelineExecutionId": "restart",
        "stageName": "Build",
        "actionName": "Plan-app",
        "status": "Succeeded",
        "lastUpdateTime": fx.at(27),
        "output": {"outputVariables": {"TF_PLAN_SUMMARY": "app: 1 to add"}},
    }
    (waiting,) = view(actions=[*fx.ACTIONS, plan])["waiting"]
    (queued,) = waiting["queued"]
    assert (queued["sha"], queued["execution"], queued["plans"]) == (fx.NEW, "restart", ["app: 1 to add"])
    assert waiting["commit"]["body"] == "body"


def test_the_newest_commit_waiting_has_nothing_newer():
    (waiting,) = view(state=fx.state(waiting="restart"))["waiting"]
    assert waiting["commit"]["pr"] == 13
    assert waiting["newer"] == []


def test_an_execution_too_old_to_be_listed_is_fetched_and_newer_is_unknown_not_none():
    old = {"artifactRevisions": [{"revisionId": "c" * 40, "revisionSummary": "old work"}]}
    (waiting,) = view(state=fx.state(waiting="ancient"), get_execution=lambda i: old)["waiting"]
    assert waiting["commit"]["sha"] == "c" * 40
    assert waiting["newerUnknown"] is True


@pytest.mark.parametrize(("minutes", "hours"), [(2880, 48), (None, 168)])
def test_expiry_follows_the_actions_timeout(minutes, hours):
    (waiting,) = view(definition=fx.definition(timeout=minutes))["waiting"]
    assert waiting["expires"] == fx.at(26 + hours * 60).isoformat()


@pytest.mark.parametrize(
    ("message", "number"),
    [
        ("feat: x (#12)", 12),
        ("Merge pull request #7 from a/b\n\nx", 7),
        ("fix: closes (#3) halfway", None),
        ("no pr here", None),
        ("title\n\nbody (#9)", None),
    ],
)
def test_pr_numbers_are_read_and_never_guessed(message, number):
    assert model.pr_number(message) == number


def test_without_a_pr_number_the_link_goes_to_the_commit():
    run = fx.execution("x", fx.OLD, "hand push", 0)
    assert model.commit_of(run, "o/r")["url"] == f"https://github.com/o/r/commit/{fx.OLD}"


def test_the_waiting_approval_shows_what_each_terraform_plan_of_its_run_would_change():
    def plan(execution, root, summary):
        return {
            "pipelineExecutionId": execution,
            "stageName": "Build",
            "actionName": f"Plan-{root}",
            "status": "Succeeded",
            "lastUpdateTime": fx.at(1),
            "output": {"outputVariables": {"TF_PLAN_SUMMARY": summary, "TF_PLAN_SHA256": "x"}},
        }

    actions = [
        *fx.ACTIONS,
        plan("old", "net", "net: 0 to add, 1 to change, 0 to destroy (plan 1a2b)"),
        plan("old", "app", "app: 3 to add, 0 to change, 0 to destroy (plan 3c4d)"),
        plan("restart", "app", "app: a newer run's plan"),
    ]
    (waiting,) = view(actions=actions)["waiting"]
    assert waiting["plans"] == [
        "app: 3 to add, 0 to change, 0 to destroy (plan 3c4d)",
        "net: 0 to add, 1 to change, 0 to destroy (plan 1a2b)",
    ]
    (waiting,) = view()["waiting"]
    assert waiting["plans"] == []


def test_the_waiting_approval_shows_the_brief_of_each_plan_of_its_run():
    def brief(execution, root, value):
        return {
            "pipelineExecutionId": execution,
            "stageName": "Build",
            "actionName": f"Brief-{root}",
            "status": "Succeeded",
            "lastUpdateTime": fx.at(1),
            "output": {"outputVariables": {"TF_PLAN_BRIEF": value, "TF_PLAN_BRIEF_LINE": "x"}},
        }

    good = {
        "v": 1, "status": "ok", "root": "app", "risk": "high", "plan": "1a2b3c4d5e6f", "headline": "Replaces the bucket",
        "summary": "One bucket\nis replaced.", "blast_radius": "The site", "irreversible": ["Objects", 7],
        "rollback": "Revert", "watch": ["a", "b", "c", "d"], "reasons": ["1 deleted"], "omitted": 2,
        "model": "us.anthropic.claude-opus-5-5", "token": "never shown", "counts": {"add": 1},
    }
    actions = [
        *fx.ACTIONS,
        brief("old", "net", json.dumps({"v": 1, "status": "unavailable", "root": "net", "risk": "low",
                                        "reason": "Bedrock denied the call"})),
        brief("old", "app", json.dumps(good)),
        brief("old", "bad", "not json"),
        brief("old", "odd", json.dumps({"status": "ok", "risk": "<b>catastrophic</b>", "headline": "x" * 900})),
        brief("restart", "app", json.dumps(dict(good, headline="a newer run"))),
    ]
    (waiting,) = view(actions=actions)["waiting"]
    app, net, odd = waiting["briefs"]
    assert app == {
        "root": "app", "ok": True, "risk": "high", "plan": "1a2b3c4d5e6f", "headline": "Replaces the bucket",
        "summary": "One bucket is replaced.", "blastRadius": "The site", "irreversible": ["Objects"],
        "rollback": "Revert", "watch": ["a", "b", "c"], "reasons": ["1 deleted"], "omitted": 2,
        "unavailable": "", "model": "us.anthropic.claude-opus-5-5",
    }
    assert (net["ok"], net["risk"], net["unavailable"]) == (False, "low", "Bedrock denied the call")
    assert odd["risk"] is None and len(odd["headline"]) == 160
    (waiting,) = view()["waiting"]
    assert waiting["briefs"] == []


def test_live_is_the_last_successful_deploy_not_the_latest_execution():
    assert view()["live"]["sha"] == fx.OLD
    assert view(actions=[])["live"] is None


def test_history_is_one_row_per_commit_with_restarts_marked():
    rows = view()["history"]
    assert [r["commit"]["sha"] for r in rows] == [fx.NEW, fx.OLD]
    assert [run["restarted"] for run in rows[0]["runs"]] == [True, False]


def test_a_closed_stage_shows_what_is_parked_in_front_of_it():
    deploy = view(state=fx.state(closed=True))["stages"][1]
    assert deploy["closed"] and deploy["closedReason"] == "held"
    assert [c["pr"] for c in deploy["queued"]] == [13]


def test_the_approval_token_never_leaves_the_model():
    assert fx.TOKEN not in json.dumps(view())


# --- the API ----------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def environment(monkeypatch):
    monkeypatch.setenv("CLIENT_ID", "client")
    monkeypatch.setenv("APPROVERS_GROUP", "approvers")
    monkeypatch.setenv("CACHE_SECONDS", "10")
    handler._cache.clear()


def call(path, claims=CLAIMS, client=None):
    event = {"rawPath": path, "requestContext": {"authorizer": {"jwt": {"claims": claims}}}}
    response = handler.handler(event, None, client=client or fx.FakeCodePipeline())
    return response["statusCode"], response["body"]


@pytest.mark.parametrize(
    "claims",
    [
        {},
        {**CLAIMS, "cognito:groups": "[admins approvers-not]"},
        {**CLAIMS, "client_id": "another-app-in-the-shared-pool"},
        {**CLAIMS, "token_use": "id"},
    ],
)
def test_only_this_apps_access_token_with_the_group_may_read(claims):
    fake = fx.FakeCodePipeline()
    status, _ = call("/api/overview", claims=claims, client=fake)
    assert status == 403
    assert fake.calls == []


def test_group_claim_forms():
    for groups in ("[approvers]", "[admins approvers]", ["approvers"]):
        assert handler.allowed({**CLAIMS, "cognito:groups": groups}, "client", "approvers")


@pytest.mark.parametrize(
    "groups", ["[x,approvers]", "[[approvers]]", "[approvers]x", "approvers", "[ap provers]"]
)
def test_a_lookalike_group_name_does_not_pass(groups):
    assert not handler.allowed({**CLAIMS, "cognito:groups": groups}, "client", "approvers")


def test_overview_never_contains_the_token_and_is_stamped():
    status, body = call("/api/overview")
    assert status == 200
    assert fx.TOKEN not in body
    assert json.loads(body)["asOf"]


def test_one_unreadable_pipeline_is_unknown_and_the_rest_still_load():
    fake = fx.FakeCodePipeline(names=("a", "b"), broken=("a",))
    _, body = call("/api/overview", client=fake)
    assert [p["status"] for p in json.loads(body)["pipelines"]] == ["unknown", "waiting"]


@pytest.mark.parametrize("path", ["/api/pipelines/nope", "/api/pipelines/../x", "/api/approve"])
def test_unknown_paths_are_not_found(path):
    assert call(path)[0] == 404


# --- the release: every commit an approval would make live ------------------------------------

LIVE, A, B, C, D = ("1" * 40, "a" * 40, "b" * 40, "c" * 40, "d" * 40)


def four_merges(live_listed=True, before=()):
    """Four PRs merged while #51 waits: #52 and #53 superseded at the stage entrance, #54 queued."""
    runs = [
        fx.execution("d", D, "feat: alarm on the 5xx rate (#54)", 40),
        fx.execution("c", C, "chore: bump boto3 (#53)", 30, status="Superseded"),
        fx.execution("b", B, "fix: lower the timeout (#52)", 20, status="Superseded"),
        fx.execution("a", A, "feat: add a /health endpoint (#51)", 10),
        *before,
        *([fx.execution("live", LIVE, "fix: retry uploads (#50)", 0, status="Succeeded")] if live_listed else []),
    ]
    state = fx.state(waiting="a")
    state["stageStates"][1]["inboundExecutions"] = [{"pipelineExecutionId": "d", "status": "InProgress"}]
    deploy = {
        "pipelineExecutionId": "live",
        "stageName": "Deploy",
        "actionName": "Deploy-site",
        "status": "Succeeded",
        "lastUpdateTime": fx.at(5),
    }
    live_run = {"sourceRevisions": [{"revisionId": LIVE, "revisionSummary": "fix: retry uploads (#50)"}]}
    return view(state=state, executions=runs, actions=[deploy], get_execution=lambda i: live_run)


def test_the_release_lists_every_pr_from_live_to_the_newest_superseded_ones_included():
    (waiting,) = four_merges()["waiting"]
    assert [(c["pr"], c["role"], c["status"]) for c in waiting["included"]] == [
        (54, "newest", "InProgress"),
        (53, "included", "Superseded"),
        (52, "included", "Superseded"),
        (51, "waiting", "InProgress"),
    ]
    assert waiting["includedUnknown"] is False
    assert waiting["live"]["sha"] == LIVE
    # the approve function's guard reads these, so they are unchanged
    assert [c["pr"] for c in waiting["newer"]] == [54, 53, 52]
    assert [q["pr"] for q in waiting["queued"]] == [54]


def test_a_commit_merged_before_the_waiting_one_but_not_live_is_in_the_release():
    rejected = fx.execution("x", "e" * 40, "feat: risky change (#49)", 3, status="Failed")
    (waiting,) = four_merges(before=[rejected])["waiting"]
    assert [c["pr"] for c in waiting["included"]] == [54, 53, 52, 51, 49]
    assert waiting["included"][-1]["status"] == "Failed"


def test_when_the_live_commit_is_older_than_the_listed_runs_the_release_says_it_may_be_incomplete():
    (waiting,) = four_merges(live_listed=False)["waiting"]
    assert [c["pr"] for c in waiting["included"]] == [54, 53, 52, 51]
    assert waiting["includedUnknown"] is True


def test_nothing_deployed_yet_is_an_incomplete_release_not_an_empty_one():
    state = fx.state(waiting="old")
    (waiting,) = view(state=state, actions=[])["waiting"]
    assert waiting["live"] is None
    assert [c["sha"] for c in waiting["included"]] == [fx.NEW, fx.OLD]
    assert waiting["includedUnknown"] is True


def test_a_restarted_commit_keeps_its_place_in_the_release():
    # NEW ran at 23 and again at 26 (the pipeline restarting itself); OLD waits and is live
    (waiting,) = view()["waiting"]
    assert [(c["sha"], c["role"], c["status"]) for c in waiting["included"]] == [
        (fx.NEW, "newest", "InProgress"),
        (fx.OLD, "waiting", "InProgress"),
    ]
    assert waiting["includedUnknown"] is False


def test_the_newest_commit_waiting_alone_is_a_release_of_itself_and_what_came_before():
    (waiting,) = view(state=fx.state(waiting="restart"))["waiting"]
    assert [(c["sha"], c["role"]) for c in waiting["included"]] == [(fx.NEW, "waiting")]


def test_an_unlisted_waiting_run_is_a_release_of_its_commit_marked_incomplete():
    old = {"artifactRevisions": [{"revisionId": "c" * 40, "revisionSummary": "old work"}]}
    (waiting,) = view(state=fx.state(waiting="ancient"), get_execution=lambda i: old)["waiting"]
    assert [(c["sha"], c["role"]) for c in waiting["included"]] == [("c" * 40, "waiting")]
    assert waiting["includedUnknown"] is True


def test_history_says_where_each_commits_code_is_whatever_its_own_runs_did():
    rows = {r["commit"]["pr"]: r["deployed"] for r in four_merges()["history"]}
    assert rows == {54: "waiting", 53: "waiting", 52: "waiting", 51: "waiting", 50: "live"}
    # once #54 deploys, the superseded #52 and #53 are live inside it
    runs = [
        fx.execution("d", D, "feat (#54)", 40, status="Succeeded"),
        fx.execution("c", C, "chore (#53)", 30, status="Superseded"),
        fx.execution("b", B, "fix (#52)", 20, status="Superseded"),
    ]
    deploy = {**fx.ACTIONS[0], "pipelineExecutionId": "d", "lastUpdateTime": fx.at(50)}
    shipped = view(state={"stageStates": []}, executions=runs, actions=[deploy])["history"]
    assert [(r["commit"]["pr"], r["deployed"]) for r in shipped] == [(54, "live"), (53, "in-live"), (52, "in-live")]


def test_each_approval_stage_has_its_own_live_commit():
    definition = fx.definition()
    prod = json.loads(json.dumps(definition["stages"][1]))
    prod["name"] = "Prod"
    definition["stages"].append(prod)
    # NEW reached staging (Deploy); prod still runs OLD, and OLD waits at the prod approval
    deploys = [
        {**fx.ACTIONS[0], "pipelineExecutionId": "restart", "lastUpdateTime": fx.at(30)},
        {**fx.ACTIONS[0], "stageName": "Prod", "pipelineExecutionId": "old", "lastUpdateTime": fx.at(20)},
    ]
    state = fx.state()
    staging, waiting_prod = state["stageStates"][1], json.loads(json.dumps(state["stageStates"][1], default=str))
    staging["actionStates"][0]["latestExecution"]["status"] = "Succeeded"
    waiting_prod["stageName"] = "Prod"
    waiting_prod["actionStates"][0]["latestExecution"]["lastStatusChange"] = fx.at(26)
    state["stageStates"].append(waiting_prod)
    result = view(definition=definition, state=state, actions=deploys)
    assert result["live"]["sha"] == fx.NEW
    (waiting,) = result["waiting"]
    assert (waiting["stage"], waiting["live"]["sha"]) == ("Prod", fx.OLD)
    # the pipeline's own "live" still weighs every stage, the second one included
    later = [deploys[0], {**deploys[1], "lastUpdateTime": fx.at(40)}]
    assert view(definition=definition, state=state, actions=later)["live"]["sha"] == fx.OLD


def test_path_filtered_triggers_are_flagged_because_their_skipped_pushes_are_not_listed():
    assert view()["pathFilters"] is False
    definition = fx.definition()
    definition["triggers"] = [
        {"gitConfiguration": {"push": [{"branches": {"includes": ["main"]}, "filePaths": {"excludes": ["docs/**"]}}]}}
    ]
    assert view(definition=definition)["pathFilters"] is True
