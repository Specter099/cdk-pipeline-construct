"""The pipeline console's read API and the model behind it (console/lambda)."""

import base64
import gzip
import json
import sys
import threading
import time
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


def test_calls_run_side_by_side_but_never_more_than_the_limit():
    class Slow(fx.FakeCodePipeline):
        lock, now, most = threading.Lock(), 0, 0

        def get_pipeline_state(self, name):
            with self.lock:
                self.now += 1
                self.most = max(self.most, self.now)
            time.sleep(0.02)
            with self.lock:
                self.now -= 1
            return super().get_pipeline_state(name)

    names = [f"p{i:02d}" for i in range(40)]
    fake = Slow(names=names)
    _, body = call("/api/overview", client=fake)
    assert [p["name"] for p in json.loads(body)["pipelines"]] == names  # still in order
    assert 1 < fake.most <= handler.CALLS_AT_ONCE


def test_runs_that_aged_out_are_fetched_without_running_out_of_threads():
    class Old(fx.FakeCodePipeline):
        def list_pipeline_executions(self, pipelineName, maxResults):
            return {"pipelineExecutionSummaries": []}

        def get_pipeline_execution(self, pipelineName, pipelineExecutionId):
            (found,) = [e for e in fx.EXECUTIONS if e["pipelineExecutionId"] == pipelineExecutionId]
            return {"pipelineExecution": found}

    _, body = call("/api/overview", client=Old(names=[f"p{i}" for i in range(handler.CALLS_AT_ONCE * 2)]))
    assert {p["waiting"][0]["commit"]["short"] for p in json.loads(body)["pipelines"]} == {fx.OLD[:7]}


def test_the_overview_lists_run_statuses_and_leaves_the_history_to_the_pipelines_own_page():
    (listed,) = json.loads(call("/api/overview")[1])["pipelines"]
    own = json.loads(call("/api/pipelines/demo-pipeline")[1])
    runs = [{"id": r["id"], "status": r["status"]} for row in own["history"] for r in row["runs"]]
    assert "history" not in listed and listed["runs"] == runs and len(runs) == 3
    same = set(own) - {"history", "asOf"}
    assert {k: listed[k] for k in same} == {k: own[k] for k in same}


def test_a_browser_that_takes_gzip_gets_the_same_answer_compressed():
    def get(**headers):
        event = {"rawPath": "/api/overview", "headers": headers,
                 "requestContext": {"authorizer": {"jwt": {"claims": CLAIMS}}}}
        return handler.handler(event, None, client=fx.FakeCodePipeline())

    plain, small = get(), get(**{"accept-encoding": "gzip, deflate, br"})
    assert "isBase64Encoded" not in plain and "content-encoding" not in plain["headers"]
    assert small["isBase64Encoded"] is True and small["headers"]["content-encoding"] == "gzip"
    assert small["headers"]["cache-control"] == "no-store"
    assert gzip.decompress(base64.b64decode(small["body"])).decode() == plain["body"]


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


# --- the release when runs are not plain pushes (review findings) -------------------------------

E = "e" * 40


def deployed(execution, minute, stage="Deploy", action="Deploy-site"):
    return {"pipelineExecutionId": execution, "stageName": stage, "actionName": action,
            "status": "Succeeded", "lastUpdateTime": fx.at(minute)}


def scenario(runs, waiting="a", inbound=(), actions=(), definition=None, unlisted=None):
    state = fx.state(waiting=waiting)
    state["stageStates"][1]["inboundExecutions"] = [{"pipelineExecutionId": i, "status": "InProgress"} for i in inbound]
    (w,) = view(
        definition=definition or fx.definition(), state=state, executions=runs, actions=list(actions),
        get_execution=lambda i: (unlisted or {})[i],
    )["waiting"]
    return w


LIVE_RUN = fx.execution("live", LIVE, "fix: retry uploads (#50)", 0, status="Succeeded")
WAITING_RUN = fx.execution("a", A, "feat: health (#51)", 10)


def test_a_later_run_of_an_older_commit_is_never_the_newest():
    # #50 (live) runs again after #51 started waiting, and is held at the stage entrance
    rerun = fx.execution("again", LIVE, "fix: retry uploads (#50)", 40, restart=True)
    w = scenario([rerun, WAITING_RUN, LIVE_RUN], inbound=["again"], actions=[deployed("live", 5)])
    assert w["latest"] is None and w["latestState"] is None
    assert [(c["pr"], c["role"]) for c in w["included"]] == [(51, "waiting")]
    assert [c["pr"] for c in w["reruns"]] == [50]
    assert w["next"]["pr"] == 50  # what reaches the approval if this run is closed


def test_an_older_commit_first_seen_in_a_run_started_by_hand_has_no_place_in_the_release():
    # #49's push is older than the listed runs; only a run started by hand at t25 is listed
    by_hand = fx.execution("hand", E, "feat: old (#49)", 25, restart=True)
    d = fx.execution("d", D, "feat (#54)", 30)
    w = scenario([d, by_hand, WAITING_RUN, LIVE_RUN], inbound=["d"], actions=[deployed("live", 5)])
    assert [(c["pr"], c["role"]) for c in w["included"]] == [(54, "newest"), (51, "waiting")]
    assert [c["pr"] for c in w["reruns"]] == [49]
    assert w["latestState"] == "next"


def test_a_newest_run_that_failed_cannot_be_waited_for():
    d = fx.execution("d", D, "feat (#54)", 40, status="Failed")
    c = fx.execution("c", C, "chore (#53)", 30, status="Superseded")
    state = fx.state(waiting="a")
    state["stageStates"][1]["inboundExecutions"] = []
    v = view(state=state, executions=[d, c, WAITING_RUN, LIVE_RUN], actions=[deployed("live", 5)])
    (w,) = v["waiting"]
    assert (w["latest"]["pr"], w["latest"]["status"], w["latestState"]) == (54, "Failed", "stopped")
    # only what the waiting run itself would deploy is "in the waiting deploy"
    assert {r["commit"]["pr"]: r["deployed"] for r in v["history"]} == {54: None, 53: None, 51: "waiting", 50: "live"}


def test_a_middle_commit_queued_while_the_newest_is_still_in_its_checks_comes_up_next():
    d = fx.execution("d", D, "feat (#54)", 40)
    c = fx.execution("c", C, "chore (#53)", 30)
    w = scenario([d, c, WAITING_RUN, LIVE_RUN], inbound=["c"], actions=[deployed("live", 5)])
    assert (w["latest"]["pr"], w["latestState"], w["next"]["pr"]) == (54, "running", 53)


def test_in_queued_mode_the_first_queued_run_is_next_and_the_newest_waits_its_turn():
    d = fx.execution("d", D, "feat (#54)", 40)
    c = fx.execution("c", C, "chore (#53)", 30)
    w = scenario([d, c, WAITING_RUN, LIVE_RUN], inbound=["d", "c"], actions=[deployed("live", 5)])
    assert (w["latestState"], w["next"]["pr"]) == ("queued", 53)


def test_a_live_commit_newer_than_the_waiting_one_makes_the_approval_a_rollback():
    l53 = fx.execution("l", C, "chore (#53)", 20, status="Succeeded")
    b = fx.execution("b", B, "fix (#52)", 15, status="Superseded")
    w = scenario([l53, b, WAITING_RUN], actions=[deployed("l", 25)])
    assert [(c["pr"], c["role"]) for c in w["included"]] == [(51, "waiting")]
    assert [c["pr"] for c in w["rollback"]] == [53, 52]
    assert (w["latest"], w["includedUnknown"]) == (None, False)


def test_a_waiting_run_older_than_the_listed_runs_is_not_placed_by_a_later_run_of_its_commit():
    later = fx.execution("b2", B, "fix (#52)", 40, restart=True)
    c = fx.execution("c", C, "chore (#53)", 30)
    old = {"pipelineExecutionId": "b-old", "sourceRevisions": later["sourceRevisions"]}
    w = scenario([later, c, LIVE_RUN], waiting="b-old", actions=[deployed("live", 5)], unlisted={"b-old": old})
    assert [(x["pr"], x["role"]) for x in w["included"]] == [(52, "waiting")]
    assert w["includedUnknown"] is True and w["latest"] is None


def test_the_waiting_row_has_the_waiting_runs_status_not_a_later_runs():
    failed_restart = fx.execution("a2", A, "feat: health (#51)", 40, status="Failed", restart=True)
    w = scenario([failed_restart, WAITING_RUN, LIVE_RUN], actions=[deployed("live", 5)])
    (row,) = w["included"]
    assert (row["role"], row["status"]) == ("waiting", "InProgress")


def test_a_rerun_of_the_live_commit_is_marked_already_live_not_counted_as_new():
    (w,) = view()["waiting"]  # the fixture: OLD is live and waits again, NEW is queued
    assert [(c["sha"], c.get("alreadyLive", False)) for c in w["included"]] == [(fx.NEW, False), (fx.OLD, True)]


def test_runs_started_at_the_same_moment_keep_the_order_they_were_listed_in():
    second = fx.execution("y", B, "fix (#52)", 10)
    first = fx.execution("x", A, "feat (#51)", 10)
    merges = model._merges([second, first], "o/r")
    assert [m["commit"]["pr"] for m in merges] == [51, 52]


def test_a_run_without_a_start_time_is_left_out_rather_than_failing_the_page():
    broken = {k: v for k, v in fx.execution("z", E, "x (#9)", 0).items() if k != "startTime"}
    assert [m["commit"]["pr"] for m in model._merges([broken, WAITING_RUN], "o/r")] == [51]


def test_pipelines_that_build_more_than_one_branch_get_no_release():
    definition = fx.definition()
    definition["triggers"] = [{"gitConfiguration": {"push": [{"branches": {"includes": ["main", "release/*"]}}]}}]
    d = fx.execution("d", D, "feat (#54)", 40)
    w = scenario([d, WAITING_RUN, LIVE_RUN], inbound=["d"], actions=[deployed("live", 5)], definition=definition)
    assert ([c["pr"] for c in w["included"]], w["includedUnknown"], w["latest"]) == ([51], True, None)
    for trigger in ({"pullRequest": [{}]}, {"push": [{"tags": {"includes": ["v*"]}}]}):
        definition["triggers"] = [{"gitConfiguration": trigger}]
        assert not model._one_branch(definition)
    definition["triggers"] = [{"gitConfiguration": {"push": [{"branches": {"includes": ["main"]}, "filePaths": {"excludes": ["docs/**"]}}]}}]
    assert model._one_branch(definition)


def test_an_approval_that_ends_its_stage_releases_the_next_stages_deploys():
    definition = fx.definition()
    gate = {"name": "ProdGate", "actions": [{"name": "Approve-Prod", "actionTypeId": {"category": "Approval"}, "runOrder": 1}]}
    prod = {"name": "Prod", "actions": [{"name": "Deploy-prod", "actionTypeId": {"category": "Build"}, "runOrder": 1}]}
    definition["stages"] += [gate, prod]
    assert model._behind(definition, "ProdGate", gate["actions"][0]) == {("Prod", "Deploy-prod")}
    live = model._live(definition, [deployed("old", 30, stage="Prod", action="Deploy-prod")], lambda i: {"sha": fx.OLD}, "ProdGate")
    assert live["sha"] == fx.OLD


def test_with_several_approval_stages_a_commit_waiting_for_prod_reads_as_waiting_in_history():
    definition = fx.definition()
    prod = json.loads(json.dumps(definition["stages"][1]))
    prod["name"] = "Prod"
    definition["stages"].append(prod)
    state = fx.state()
    staging = state["stageStates"][1]
    staging["actionStates"][0]["latestExecution"]["status"] = "Succeeded"
    staging["inboundExecutions"] = []
    waiting_prod = {**staging, "stageName": "Prod", "inboundExecutions": [],
                    "actionStates": [{"actionName": "Approve-Deploy", "latestExecution": {"status": "InProgress", "token": fx.TOKEN}}],
                    "latestExecution": {"pipelineExecutionId": "restart", "status": "InProgress"}}
    state["stageStates"].append(waiting_prod)
    # NEW reached staging; prod still runs OLD; NEW waits at the prod approval
    actions = [deployed("restart", 30), deployed("old", 20, stage="Prod")]
    result = view(definition=definition, state=state, actions=actions)
    assert {r["commit"]["sha"]: r["deployed"] for r in result["history"]} == {fx.NEW: "waiting", fx.OLD: "live"}


def pipeline_update_view():
    """OLD is live; A waits to update the pipeline itself."""
    definition = fx.definition()
    stage = json.loads(json.dumps(definition["stages"][1]).replace("Deploy-site", "Update-pipeline")
                       .replace("Approve-Deploy", "Approve-pipeline-update"))
    stage["name"] = "UpdatePipeline"
    definition["stages"].insert(1, stage)
    state = fx.state(waiting="a")
    update = state["stageStates"][1]
    update["stageName"] = "UpdatePipeline"
    update["inboundExecutions"] = []
    update["actionStates"][0]["actionName"] = "Approve-pipeline-update"
    compared = {
        "pipelineExecutionId": "a", "stageName": "Build", "actionName": "Compare-pipeline", "status": "Succeeded",
        "lastUpdateTime": fx.at(11), "output": {"outputVariables": {"TF_PLAN_SUMMARY": "Pipeline: new permissions: s3:*"}},
    }
    # an older run updated the pipeline after the live deploy: that put no code live
    actions = [
        deployed("live", 5), deployed("other", 8, "UpdatePipeline", "Update-pipeline"), compared,
        {**compared, "actionName": "Plan-app", "output": {"outputVariables": {"TF_PLAN_SUMMARY": "app: 1 to add"}}},
    ]
    runs = [WAITING_RUN, fx.execution("other", B, "chore: pin (#52)", 6, status="Failed"), LIVE_RUN]
    return view(definition=definition, state=state, executions=runs, actions=actions)


def test_a_pipeline_update_waits_as_one_and_never_counts_as_live():
    shown = pipeline_update_view()
    (waiting,) = shown["waiting"]
    assert waiting["updatesPipeline"] is True
    assert waiting["plans"] == ["Pipeline: new permissions: s3:*"]
    assert shown["live"]["sha"] == waiting["live"]["sha"] == LIVE
    (deploy,) = view()["waiting"]
    assert deploy["updatesPipeline"] is False
