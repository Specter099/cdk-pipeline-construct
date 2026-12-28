"""The approval card on the console's page: the real script, on views built by the real model.

``console_page.mjs`` runs ``console/web/app.js`` in Node (which the CDK tests need anyway) and says
what is in view, what is folded away and what each button sends.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from test_console_api import (
    LIVE_RUN,
    WAITING_RUN,
    A,
    B,
    C,
    D,
    deployed,
    four_merges,
    fx,
    pipeline_update_view,
    view,
)

HERE = Path(__file__).resolve().parent
WEB = HERE.parent / "console" / "web"
LIVE_ACTION = [deployed("live", 5)]


@pytest.fixture
def card(tmp_path):
    """Shows one pipeline's approval card, after opening folds and pressing buttons."""
    for script in ("app.js", "auth.js"):
        shutil.copy(WEB / script, tmp_path)
    (tmp_path / "package.json").write_text('{"type": "module"}')  # as the page loads them

    def run(pipeline, approvable=("*",), **steps):
        given = {"view": pipeline, "config": {"approvable": list(approvable)}, **steps}
        done = subprocess.run(["node", str(HERE / "console_page.mjs"), str(tmp_path)],
                              input=json.dumps(given), capture_output=True, text=True, timeout=60, check=False)
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout)

    return run


def waiting_view(runs, inbound=(), waiting="a", actions=LIVE_ACTION, **kwargs):
    state = fx.state(waiting=waiting)
    state["stageStates"][1]["inboundExecutions"] = [{"pipelineExecutionId": i, "status": "InProgress"} for i in inbound]
    return view(state=state, executions=runs, actions=list(actions), **kwargs)


def recommended(shown):
    return [b["label"] for b in shown["buttons"] if b["recommended"]]


def in_view(shown):
    return [b["label"] for b in shown["buttons"] if not b["folded"]]


def folds(shown):
    return [f["label"] for f in shown["folds"]]


D_RUN = fx.execution("d", D, "feat: alarm (#54)", 40)
C_RUN = fx.execution("c", C, "chore: bump boto3 (#53)", 30)


def test_one_button_deploys_the_newest_and_the_older_prs_are_folded_under_it(card):
    shown = card(four_merges())
    assert shown["ask"] == "Deploy PR #54?"
    assert in_view(shown) == recommended(shown) == ["Deploy PR #54"]
    assert "PR #54 is the newest and already contains the 3 older PRs, so this one approval deploys them all." in shown["shown"]
    assert folds(shown) == ["Also included (3)", "Other options"]
    assert not any(f["open"] for f in shown["folds"])
    assert "bump boto3" not in shown["shown"]
    included, options = shown["folds"]
    assert all(pr in included["text"] for pr in ("PR #53", "PR #52", "PR #51"))
    assert "Deploy only up to" not in shown["shown"] and "Reject" in options["text"]


def test_deploying_the_newest_still_asks_first_and_sends_what_it_showed(card):
    first = card(four_merges(), steps=["Deploy PR #54"])
    assert first["posts"] == [] and in_view(first) == ["Cancel", "Yes, deploy ddddddd"]
    (post,) = card(four_merges(), steps=["Deploy PR #54", "Yes, deploy ddddddd"])["posts"]
    assert (post["decision"], post["sha"], post["latest"]) == ("ApproveLatest", A, D)
    assert post["newerShown"] == [D, C, B]


def test_deploying_only_an_older_pr_still_needs_its_commit_typed(card):
    steps = {"open": ["Other options"], "steps": ["Deploy only PR #51 first", "Yes, deploy aaaaaaa"]}
    refused = card(four_merges(), **steps)
    assert refused["posts"] == [] and "Type aaaaaaa to confirm." in refused["shown"]
    (post,) = card(four_merges(), type="aaaaaaa", **steps)["posts"]
    assert (post["decision"], post["sha"], post["confirm"]) == ("Approved", A, "aaaaaaa")


def test_what_the_reader_opened_stays_open_when_the_page_refreshes(card):
    shown = card(four_merges(), open=["Also included"], refresh=True)
    assert {f["label"]: f["open"] for f in shown["folds"]} == {"Also included (3)": True, "Other options": False}


def test_while_the_newest_is_in_its_checks_the_card_says_to_wait_for_it(card):
    shown = card(waiting_view([D_RUN, WAITING_RUN, LIVE_RUN]))
    assert shown["ask"] == "Wait for PR #54"
    assert in_view(shown) == recommended(shown) == ["Close #51's run, wait for #54"]
    assert "its checks are still running. Close the older run now, then approve PR #54 when it comes up here." in shown["shown"]
    steps = ["Close #51's run, wait for #54", "Yes, close aaaaaaa's run"]
    (post,) = card(waiting_view([D_RUN, WAITING_RUN, LIVE_RUN]), steps=steps)["posts"]
    assert (post["decision"], post["comment"]) == ("Rejected", "folded into ddddddd")


def test_another_run_that_comes_up_before_the_newest_is_named_in_view(card):
    running = card(waiting_view([D_RUN, C_RUN, WAITING_RUN, LIVE_RUN], inbound=["c"]))
    queued = card(waiting_view([D_RUN, C_RUN, WAITING_RUN, LIVE_RUN], inbound=["d", "c"]))
    for shown in (running, queued):
        assert shown["ask"] == "Wait for PR #54" and "PR #53 comes up first." in shown["shown"]
    assert "another run is ahead of it in line" in queued["shown"]


def test_when_the_newest_run_failed_the_card_warns_and_recommends_the_waiting_pr(card):
    failed = fx.execution("d", D, "feat: alarm (#54)", 40, status="Failed")
    shown = card(waiting_view([failed, WAITING_RUN, LIVE_RUN]))
    assert shown["ask"] == "Deploy PR #51?" and recommended(shown) == ["Deploy PR #51"]
    assert "PR #54's run failed. It can't reach the approval" in shown["shown"]
    assert folds(shown) == ["Not in this deploy (1)", "Other options"]


def test_a_rollback_is_in_view_and_neither_choice_is_recommended(card):
    newer = fx.execution("l", C, "chore: bump boto3 (#53)", 20, status="Succeeded")
    shown = card(waiting_view([newer, WAITING_RUN], actions=[deployed("l", 25)]))
    assert shown["ask"] == "Roll back to aaaaaaa?" and "approving takes #53 off live" in shown["shown"]
    assert recommended(shown) == [] and in_view(shown) == ["Roll back to aaaaaaa", "Reject…"]


def test_a_list_that_may_be_incomplete_says_so_in_view(card):
    assert "There may be more." in card(four_merges(live_listed=False))["shown"]
    old = {"pipelineExecutionId": "a", "sourceRevisions": WAITING_RUN["sourceRevisions"]}
    unlisted = waiting_view([LIVE_RUN], get_execution=lambda i: old)
    assert "This run is old." in card(unlisted)["shown"]


def test_a_rerun_of_an_older_commit_is_named_in_view(card):
    again = fx.execution("again", LIVE_RUN["sourceRevisions"][0]["revisionId"], "fix: retry uploads (#50)", 40, restart=True)
    shown = card(waiting_view([again, WAITING_RUN, LIVE_RUN], inbound=["again"]))
    assert "Not in this list: 1111111 (PR #50)" in shown["shown"] and recommended(shown) == ["Deploy PR #51"]


def test_a_waiting_commit_that_is_already_live_is_not_counted_as_included(card):
    shown = card(view())
    assert shown["ask"] == "Deploy PR #13?" and folds(shown) == ["Other options"]
    assert "The run at the approval now is for #12, which is already live." in shown["shown"]


def plan(run, summary):
    return {"pipelineExecutionId": run, "stageName": "Gates", "actionName": "Plan", "status": "Succeeded",
            "lastUpdateTime": fx.at(1), "output": {"outputVariables": {"TF_PLAN_SUMMARY": summary}}}


def test_the_plan_of_what_the_button_deploys_is_in_view_and_the_older_plan_goes_with_its_choice(card):
    plans = [*LIVE_ACTION, plan("a", "infra: 1 to add"), plan("d", "infra: 2 to destroy")]
    shown = card(waiting_view([D_RUN, WAITING_RUN, LIVE_RUN], inbound=["d"], actions=plans))
    assert "infra: 2 to destroy" in shown["shown"] and "infra: 1 to add" not in shown["shown"]
    assert "infra: 1 to add" in shown["folds"][-1]["text"]
    missing = card(waiting_view([D_RUN, WAITING_RUN, LIVE_RUN], inbound=["d"], actions=plans[:-1]))
    assert "No Terraform plan was found for ddddddd." in missing["shown"]
    alone = card(waiting_view([WAITING_RUN, LIVE_RUN], actions=plans))
    assert "infra: 1 to add" in alone["shown"]


def test_a_pipeline_this_console_cannot_approve_says_what_to_do_in_the_aws_console(card):
    shown = card(four_merges(), approvable=())
    assert shown["buttons"] == [] and folds(shown) == ["Also included (3)"]
    assert "In the AWS console, reject the older run, then approve PR #54 when it comes up." in shown["shown"]


def test_a_pipeline_update_never_says_it_deploys(card):
    shown = card(pipeline_update_view())
    text = json.dumps(shown)
    assert "Update the pipeline with" in text and "This changes the pipeline itself" in text
    assert "new permissions: s3:*" in text
    assert not [b for b in shown["buttons"] if b["label"].startswith("Deploy")]
