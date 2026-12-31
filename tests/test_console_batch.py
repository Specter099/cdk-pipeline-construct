"""The same change waiting in several pipelines: which approvals the model lets the page group, and
the group card itself (the page's real scripts, run in Node by ``console_page.mjs``)."""

import copy
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from test_console_api import (
    LIVE,
    A,
    B,
    deployed,
    fx,
    handler,
    model,
    pipeline_update_view,
    view,
)

HERE = Path(__file__).resolve().parent
WEB = HERE.parent / "console" / "web"
BUMP = "build(deps): specter-pipeline v0.21.0"
NAMES = ("one-pipeline", "two-pipeline", "three-pipeline")


def bump(number=7, *, title=BUMP, status="InProgress", answered=False, actions=(), name="demo-pipeline", runs=(),
         definition=None):
    """One pipeline where a version bump waits to deploy, right after the live commit."""
    executions = [
        *runs,
        fx.execution("a", A, f"{title} (#{number})", 10, status=status),
        fx.execution("live", LIVE, "fix: retry uploads (#50)", 0, status="Succeeded"),
    ]
    state = fx.state(waiting="a")
    state["stageStates"][1]["inboundExecutions"] = []
    if answered:
        state["stageStates"][1]["actionStates"][0]["latestExecution"] = {"status": "Succeeded"}
    return view(definition=definition or fx.definition(name), state=state, executions=executions,
                actions=[deployed("live", 5), *actions])


def key(shown):
    (waiting,) = shown["waiting"]
    return waiting["groupKey"]


def plan(summary):
    return {"pipelineExecutionId": "a", "stageName": "Gates", "actionName": "Plan", "status": "Succeeded",
            "lastUpdateTime": fx.at(11), "output": {"outputVariables": {"TF_PLAN_SUMMARY": summary}}}


def terraform_definition():
    definition = fx.definition()
    definition["stages"][1]["actions"][0]["configuration"] = {"CustomData": "#{Plan.TF_PLAN_SUMMARY}\ncommit"}
    return definition


# --- what may be grouped ----------------------------------------------------------------------------


def test_the_same_title_under_different_pr_numbers_gets_one_key():
    assert key(bump(7)) == key(bump(31)) == f"Deploy: {BUMP}"
    assert key(bump(7, title="another change")) != key(bump(7))


def test_a_deploy_that_ships_a_second_pr_is_answered_alone():
    earlier = fx.execution("b", B, "feat: something else (#6)", 5, status="Superseded")
    shown = bump()
    shown_with_two = view(
        state=_alone(fx.state(waiting="a")),
        executions=[fx.execution("a", A, f"{BUMP} (#7)", 10), earlier,
                    fx.execution("live", LIVE, "fix: retry uploads (#50)", 0, status="Succeeded")],
        actions=[deployed("live", 5)],
    )
    assert key(shown) and key(shown_with_two) is None


def _alone(state):
    state["stageStates"][1]["inboundExecutions"] = []
    return state


def test_a_newer_commit_behind_the_waiting_one_is_answered_alone():
    newer = fx.execution("n", B, "feat: later (#8)", 20)
    assert key(bump(runs=[newer])) is None


def test_a_deploy_whose_live_commit_cannot_be_placed_is_answered_alone():
    shown = view(state=_alone(fx.state(waiting="a")), executions=[fx.execution("a", A, f"{BUMP} (#7)", 10)],
                 actions=[], get_execution=lambda i: pytest.fail(i))
    assert key(shown) is None


def test_a_change_to_the_pipeline_itself_is_answered_alone():
    assert key(pipeline_update_view()) is None


def test_a_rollback_is_answered_alone():
    newer = fx.execution("l", B, "chore: bump boto3 (#53)", 20, status="Succeeded")
    shown = view(state=_alone(fx.state(waiting="a")), executions=[newer, fx.execution("a", A, f"{BUMP} (#7)", 10)],
                 actions=[deployed("l", 25)])
    assert shown["waiting"][0]["rollback"] and key(shown) is None


@pytest.mark.parametrize(
    ("summary", "grouped"),
    [
        ("infra: no changes (plan 1a2b3c4d5e6f)", True),
        ("infra: 0 to add, 1 to change, 0 to destroy (plan 1a2b3c4d5e6f)", False),
        ("infra: 0 to add, 0 to change, 1 to destroy (plan 1a2b3c4d5e6f)", False),
        ("the first line of some other summary file", False),
    ],
)
def test_only_a_terraform_plan_that_changes_nothing_is_grouped(summary, grouped):
    assert bool(key(bump(actions=[plan(summary)], definition=terraform_definition()))) is grouped


def test_a_terraform_pipeline_whose_plan_is_missing_is_answered_alone():
    assert key(bump(definition=terraform_definition())) is None


def test_a_brief_that_finds_risk_is_answered_alone():
    brief = plan("infra: no changes (plan 1a2b3c4d5e6f)")
    brief["output"]["outputVariables"]["TF_PLAN_BRIEF"] = json.dumps({"status": "ok", "risk": "high"})
    assert key(bump(actions=[brief], definition=terraform_definition())) is None


def test_the_key_is_part_of_what_the_page_is_given_and_holds_no_token():
    assert fx.TOKEN not in json.dumps(bump(), default=str) and model.UPDATE_STAGE not in key(bump())


# --- the group card -----------------------------------------------------------------------------------


@pytest.fixture
def page(tmp_path):
    for script in WEB.glob("*.js"):
        shutil.copy(script, tmp_path)
    (tmp_path / "package.json").write_text('{"type": "module"}')

    def run(frames, script=(), replies=None, approvable=("*",), sign_in=True, config=(), **more):
        given = {**more, "frames": frames, "signIn": sign_in, "script": list(script), "replies": replies or {}, "config": {"approvable": list(approvable), **dict(config)}}
        done = subprocess.run(["node", str(HERE / "console_page.mjs"), str(tmp_path)],
                              input=json.dumps(given, default=str), capture_output=True, text=True, timeout=60, check=False)
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout)

    return run


def waiting(names=NAMES):
    return [bump(number, name=name) for number, name in enumerate(names, start=7)]


def after(frame, **statuses):
    """The same pipelines once the named ones' approvals are answered and their runs have this status."""
    frame = copy.deepcopy(frame)
    for name, status in statuses.items():
        i = [p["name"] for p in frame].index(name.replace("_", "-") + "-pipeline")
        frame[i] = bump(7 + i, name=frame[i]["name"], status=status, answered=True)
    return frame


START = [{"press": "Deploy 3, one first"}, {"press": "Yes, deploy 3"}]
POLL = {"poll": True}


def sent(shown):
    return [(post["pipeline"], post["decision"], post["sha"]) for post in shown["posts"]]


def test_matching_approvals_show_as_one_card_and_nothing_is_sent_until_confirmed(page):
    shown = page([waiting()])
    (card,) = shown["cards"]
    assert f'Deploy "{BUMP}" to 3 pipelines?' in card and all(name in card for name in NAMES)
    assert "PR #7" in card and "PR #9" in card and "They are grouped by title" in card
    assert shown["posts"] == [] and "3 waiting for you" in shown["page"]
    asked = page([waiting()], START[:1])
    assert asked["posts"] == [] and "Deploy to one-pipeline now, then to 2 more once that run succeeds" in asked["page"]


def test_one_pipeline_goes_first_and_the_others_wait_for_its_run(page):
    frame = waiting()
    running = after(frame, one="InProgress")
    shown = page([frame, running], [*START, POLL, POLL])
    assert sent(shown) == [("one-pipeline", "Approved", A)]
    assert "2 waiting for you" not in shown["page"]  # the group speaks for them
    assert shown["posts"][0]["comment"] == "group of 3, goes first"
    assert "Waiting for one-pipeline to finish. The others are approved only if it succeeds." in shown["page"]
    assert "Keep this page open." in shown["page"]


def test_the_others_are_approved_once_the_first_run_succeeded(page):
    frame = waiting()
    shown = page([frame, after(frame, one="InProgress"), after(frame, one="Succeeded")], [*START, POLL, POLL])
    assert [name for name, *_ in sent(shown)] == list(NAMES)
    assert shown["posts"][1]["comment"] == "group of 3, after one-pipeline succeeded"
    assert all(post["newerShown"] == [] and post["confirm"] == "" for post in shown["posts"])
    assert "Every approval in this group has been sent or left out." in shown["page"]


@pytest.mark.parametrize("status", ["Failed", "Stopped", "Cancelled", "Superseded"])
def test_when_the_first_run_does_not_succeed_nothing_else_is_approved(page, status):
    frame = waiting()
    shown = page([frame, after(frame, one=status)], [*START, POLL, POLL])
    assert len(shown["posts"]) == 1
    assert f"Stopped: one-pipeline did not succeed ({status.lower()})." in shown["page"]
    assert "Whatever was not approved is still waiting." in shown["page"]
    # the two that were not approved are back as cards of their own
    assert len([card for card in shown["cards"] if "Deploy PR #" in card]) == 2


def test_a_refused_first_approval_stops_the_group(page):
    refused = {"one-pipeline": [{"status": 409, "code": "changed", "error": "A newer commit arrived after this page loaded. Look again."}]}
    shown = page([waiting()], [*START, POLL], replies=refused)
    assert len(shown["posts"]) == 1 and "Stopped: one-pipeline: A newer commit arrived" in shown["page"]


def test_a_pipeline_that_changed_while_the_first_ran_is_left_out_and_the_rest_go_on(page):
    frame = waiting()
    done = after(frame, one="Succeeded")
    done[1] = bump(8, name="two-pipeline", runs=[fx.execution("n", B, "feat: later (#20)", 20)])
    shown = page([frame, done], [*START, POLL])
    assert [name for name, *_ in sent(shown)] == ["one-pipeline", "three-pipeline"]
    assert "two-pipeline left out: it changed since you confirmed" in shown["page"]


def test_the_server_refusing_one_of_the_others_as_changed_leaves_only_that_one_out(page):
    frame = waiting()
    refused = {"two-pipeline": [{"status": 409, "code": "changed", "error": "Look again."}]}
    shown = page([frame, after(frame, one="Succeeded")], [*START, POLL], replies=refused)
    assert [name for name, *_ in sent(shown)] == list(NAMES)
    assert "two-pipeline left out" in shown["page"] and "three-pipeline approved" in shown["page"]


def test_any_other_refusal_stops_before_the_next_pipeline(page):
    frame = waiting()
    refused = {"two-pipeline": [{"status": 502, "error": "Could not reach CodePipeline."}]}
    shown = page([frame, after(frame, one="Succeeded")], [*START, POLL], replies=refused)
    assert [name for name, *_ in sent(shown)] == ["one-pipeline", "two-pipeline"]
    assert "Stopped: two-pipeline: Could not reach CodePipeline." in shown["page"]


def test_a_sign_in_too_old_for_the_others_pauses_until_the_passkey_is_used_again(page):
    frame = waiting()
    old = {"two-pipeline": [{"status": 401, "code": "sign-in-again", "error": "Sign in again to confirm it is you."}]}
    shown = page([frame, after(frame, one="Succeeded")], [*START, POLL, POLL, POLL], replies=old)
    assert [name for name, *_ in sent(shown)] == ["one-pipeline", "two-pipeline"]  # asked once, not on every refresh
    assert "your sign-in is too old to approve the others" in shown["page"] and not shown["left"]
    again = page([frame, after(frame, one="Succeeded")], [*START, POLL, {"press": "Confirm and approve the others"}], replies=old)
    assert again["left"]


def test_with_the_sign_in_off_a_group_is_approved_without_a_token(page):
    frame = waiting()
    shown = page([frame, after(frame, one="Succeeded")], [*START, POLL], sign_in=False)
    assert [name for name, *_ in sent(shown)] == list(NAMES)
    assert shown["authorized"] == [] and shown["tokenRequests"] == 0 and not shown["left"]


def test_with_the_sign_in_off_a_refusal_stops_the_group_and_never_asks_to_sign_in(page):
    frame = waiting()
    old = {"two-pipeline": [{"status": 401, "code": "sign-in-again", "error": "Not allowed."}]}
    shown = page([frame, after(frame, one="Succeeded")], [*START, POLL], replies=old, sign_in=False)
    assert "Stopped: two-pipeline: Not allowed." in shown["page"] and not shown["left"]


def test_an_unticked_pipeline_is_not_approved_and_another_can_go_first(page):
    frame = waiting()
    steps = [{"untick": "two-pipeline"}, {"first": "three-pipeline"}, {"press": "Deploy 2, one first"}, {"press": "Yes, deploy 2"}]
    shown = page([frame, after(frame, three="Succeeded")], [*steps, POLL])
    assert [name for name, *_ in sent(shown)] == ["three-pipeline", "one-pipeline"]
    assert any("Deploy PR #8?" in card for card in shown["cards"])  # still waiting, on its own card


def test_stopping_by_hand_approves_nothing_more(page):
    frame = waiting()
    steps = [*START, POLL, {"press": "Stop here, leave the rest waiting"}, POLL, POLL]
    shown = page([frame, after(frame, one="InProgress"), after(frame, one="Succeeded")], steps)
    assert len(shown["posts"]) == 1


def test_the_group_can_be_taken_apart_into_the_usual_cards(page):
    shown = page([waiting()], [{"press": "Show separate cards"}])
    assert len(shown["cards"]) == 3 and all("Deploy PR #" in card for card in shown["cards"])


def test_one_matching_approval_alone_and_pipelines_the_console_cannot_approve_are_never_grouped(page):
    assert "pipelines?" not in page([waiting(NAMES[:1])])["page"]
    assert "pipelines?" not in page([waiting()], approvable=("one-pipeline",))["page"]


# --- what the page shows before the API answers -----------------------------------------------------


def saved(frame):
    return {"savedView": json.dumps({"asOf": "2026-12-03T14:00:00+00:00", "pipelines": frame}, default=str)}


def listed(frame):
    """The pipelines as the overview sends them: run statuses, no history."""
    return [handler._summary(p) for p in frame]


def test_the_last_view_is_drawn_at_once_and_cannot_be_approved_until_the_answer_arrives(page):
    early = page([waiting()], hold=True, kept=saved(waiting()))
    assert "3 waiting for you" in early["page"] and "updating…" in early["asof"]
    assert early["inert"] == [True]
    shown = page([after(waiting(), one="Succeeded")], [{"answer": True}], hold=True, kept=saved(waiting()))
    assert "2 waiting for you" in shown["page"] and shown["inert"] == [False]
    assert "updated" in shown["asof"]


def test_nothing_saved_is_shown_before_the_sign_in_is_known_to_be_valid(page):
    # the page left for the sign-in page: no token, so nothing is drawn
    kept = {**saved(waiting()), "refreshToken": "r"}
    shown = page([waiting()], [{"leave": True}], hold=True, kept=kept, tokenStatus=400, noCode=True)
    assert shown["left"] and "waiting for you" not in shown["page"]
    assert "savedView" not in shown["kept"] and "refreshToken" not in shown["kept"]


def test_someone_no_longer_allowed_in_keeps_nothing_on_the_device(page):
    shown = page([waiting()], apiStatus=403, kept=saved(waiting()))
    assert "waiting for you" not in shown["page"] and "savedView" not in shown["kept"]


def test_a_saved_view_this_page_cannot_draw_is_dropped(page):
    shown = page([waiting()], kept={"savedView": '{"pipelines": [{}]}'})
    assert "3 waiting for you" in shown["page"]


def test_opening_a_pipeline_and_going_back_do_not_wait(page):
    steps = [{"hold": True}, {"go": "#pipeline/one-pipeline"}]
    opened = page([listed(waiting())], steps)
    assert "All pipelines" in opened["page"] and "Loading…" in opened["page"]  # only the history is missing
    assert opened["inert"] == [True]
    back = page([listed(waiting())], [*steps, {"go": ""}])
    assert "3 waiting for you" in back["page"] and back["inert"] == [True]


def test_a_group_goes_on_from_the_overviews_run_statuses(page):
    frame = waiting()
    shown = page([listed(frame), listed(after(frame, one="InProgress")), listed(after(frame, one="Succeeded"))],
                 [*START, POLL, POLL])
    assert [name for name, *_ in sent(shown)] == list(NAMES)


# --- live updates -------------------------------------------------------------------------------------

LIVE_PAGE = {"live": True, "pollSeconds": 2}


def test_with_live_updates_the_page_asks_only_for_what_it_does_not_have(page):
    frame = waiting()
    shown = page([listed(frame), listed(frame), listed(after(frame, one="Succeeded"))], [POLL, POLL], config=LIVE_PAGE)
    assert shown["reads"] == ["/api/overview", "/api/overview?seen=v0", "/api/overview?seen=v1"]
    assert "2 waiting for you" in shown["page"] and shown["pause"] == 2


def test_an_open_pipeline_is_read_again_only_when_it_changed(page):
    frame = waiting()
    changed = listed(after(frame, one="Succeeded"))
    steps = [{"go": "#pipeline/one-pipeline"}]
    own = "/api/pipelines/one-pipeline"
    still = page([listed(frame)], [*steps, POLL, POLL], config=LIVE_PAGE)
    assert still["reads"].count(own) == 1
    moved = page([listed(frame), changed, changed], [*steps, POLL, POLL], config=LIVE_PAGE)
    assert moved["reads"].count(own) == 2


def test_after_a_decision_the_page_has_that_pipeline_read_itself(page):
    frame = [bump(7, name="one-pipeline")]
    shown = page([listed(frame)], [{"press": "Deploy PR #7"}, {"press": "Yes, deploy aaaaaaa"}, POLL], config=LIVE_PAGE)
    assert len(shown["posts"]) == 1
    assert shown["reads"][-1] == "/api/overview?seen=v0&fresh=one-pipeline"


def test_when_the_server_has_no_ready_made_list_the_page_asks_less_often(page):
    assert page([waiting()], config=LIVE_PAGE, noVersion=True)["pause"] == 15


def test_a_group_works_with_live_updates_too(page):
    frame = waiting()
    shown = page([listed(frame), listed(after(frame, one="InProgress")), listed(after(frame, one="InProgress")),
                  listed(after(frame, one="Succeeded"))], [*START, POLL, POLL, POLL], config=LIVE_PAGE)
    assert [name for name, *_ in sent(shown)] == list(NAMES)


# --- timings, predictions and the tap itself ------------------------------------------------------------


def test_the_page_sends_one_timing_per_visit_and_nothing_that_names_anyone(page):
    shown = page([waiting()], [POLL, POLL], config=LIVE_PAGE)
    (visit,) = shown["visits"]
    assert re.fullmatch(r"first~~list(~\d+){8}", visit)
    again = page([waiting()], [{"answer": True}, POLL], hold=True, kept=saved(waiting()), config=LIVE_PAGE)
    assert again["visits"][0].startswith("again~")


def test_a_tap_shows_its_outcome_at_once_as_not_yet_confirmed(page):
    frame = [bump(7, name="one-pipeline")]
    steps = [{"press": "Deploy PR #7"}, {"press": "Yes, deploy aaaaaaa"}]
    tapped = page([frame], steps, slowApproval=True)
    assert "Deploying PR #7 Sending, not confirmed yet It ships #7." in tapped["page"]
    assert "Yes, deploy aaaaaaa" not in tapped["buttons"]  # no second tap


def test_a_tap_that_is_refused_goes_back_to_the_question(page):
    frame = [bump(7, name="one-pipeline")]
    steps = [{"press": "Deploy PR #7"}, {"press": "Yes, deploy aaaaaaa"}]
    refused = page([frame], steps, replies={"one-pipeline": [{"status": 502, "error": "Could not reach CodePipeline."}]})
    assert "Could not reach CodePipeline." in refused["page"] and "Sending" not in refused["page"]
    assert "Yes, deploy aaaaaaa" in refused["buttons"]


def test_an_approval_that_is_on_its_way_is_announced_until_it_is_overdue(page):
    frame = [bump(7, name="one-pipeline", answered=True)]
    for at, said in (("2999-01-01T00:00:00+00:00", True), ("2020-01-01T00:00:00+00:00", False)):
        frame[0]["expected"] = {"at": at, "stage": "Deploy", "commit": frame[0]["history"][0]["commit"], "samples": 5}
        assert ("PR #7 should ask for approval in" in page([frame])["page"]) is said
