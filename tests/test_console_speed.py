"""The console's speed budget, in numbers that do not depend on the machine; the timings its page
sends; and what slow_visits.py makes of them."""

import json
import re
import sys
from pathlib import Path

import pytest
from test_console_api import CLAIMS, fx, handler, model, view

from console import slow_visits

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "console" / "bench"))
import run as bench


def test_reading_everything_stays_inside_the_budget():
    seen = bench.measure(bench.ROOT, 25, 0.002, 1)
    assert seen["list"]["calls"] <= 1 + 4 * 25 and seen["pipeline"]["calls"] <= 5
    assert 8 <= seen["list"]["at_once"] <= handler.CALLS_AT_ONCE
    assert seen["list"]["bytes"] < 80_000 and seen["pipeline"]["bytes"] < 20_000


# --- timings ------------------------------------------------------------------------------------------

TOOK = "again~0123abcd~list~480~1500~200~130~900~12~40~25"


@pytest.fixture
def asked(monkeypatch, capsys):
    for key, value in {"CLIENT_ID": "client", "APPROVERS_GROUP": "approvers", "CACHE_SECONDS": "0"}.items():
        monkeypatch.setenv(key, value)

    def ask(took, claims=CLAIMS):
        event = {"rawPath": "/api/overview", "queryStringParameters": {"took": took},
                 "requestContext": {"authorizer": {"jwt": {"claims": claims}}}}
        answer = handler.handler(event, None, client=fx.FakeCodePipeline())
        return answer, capsys.readouterr().out

    return ask


def test_a_visits_timings_are_logged_and_read_back(asked):
    answer, logged = asked(TOOK)
    assert re.fullmatch(r"codepipeline;dur=\d+", answer["headers"]["server-timing"])
    (visit,) = slow_visits.parse(logged.splitlines())
    assert visit == {"kind": "again", "release": "0123abcd", "source": "list", "shown": 480, "fresh": 1500,
                     "start": 200, "sign": 130, "wait": 900, "server": 12, "draw": 40, "pipelines": 25}


@pytest.mark.parametrize("took", [TOOK + "\nvisit {}", TOOK.replace("again", "else"), TOOK + "~1", "", TOOK.replace("0123abcd", "<b>")])
def test_anything_but_numbers_and_known_words_is_not_logged(asked, took):
    answer, logged = asked(took)
    assert answer["statusCode"] == 200 and logged == ""


def test_a_stranger_cannot_write_to_the_log(asked):
    answer, logged = asked(TOOK, claims={})
    assert answer["statusCode"] == 403 and logged == ""


def test_the_warm_up_answers_nothing_and_no_request_can_pose_as_one(monkeypatch):
    monkeypatch.setenv("ORIGIN_CHECK", "")
    assert handler.handler({"warm": True}, None, client=object()) == {"warm": True}
    monkeypatch.setenv("CLIENT_ID", "client")
    monkeypatch.setenv("APPROVERS_GROUP", "approvers")
    assert handler.handler({"warm": True, "requestContext": {}}, None, client=object())["statusCode"] == 403


def visit(**changes):
    base = {"kind": "first", "release": "aaaaaaa", "source": "list", "shown": 500, "fresh": 500, "start": 100, "sign": 50, "wait": 300,
                "server": 20, "draw": 30, "pipelines": 25}
    return {**base, **changes}


def test_each_slow_visit_gets_its_cause_and_a_new_cause_names_its_release():
    slow = {"shown": 2600, "fresh": 2600, "wait": 2300, "server": 2100, "source": "codepipeline"}
    text = slow_visits.report([visit(), visit(shown=1200, fresh=1200, start=900), visit(release="bbbbbbb", **slow)])
    assert "aaaaaaa first: 2 visits" in text and "1 x loading the page's own files\n" in text
    assert "1 x asking CodePipeline  <- first seen with this release" in text
    assert slow_visits.report([]) == "No visits were logged in this time."


def test_a_step_after_the_last_view_was_shown_is_not_blamed():
    assert slow_visits.cause(visit(kind="again", shown=700, fresh=3000, sign=550, wait=2300, server=2200)) == "sign"


# --- when the next approval should come up ------------------------------------------------------------


def runs(*minutes, status="InProgress"):
    """Earlier runs that reached the approval after so many minutes, and a new one started at 1000."""
    listed = [fx.execution("new", "9" * 40, "feat: next (#90)", 1000, status=status)]
    actions = []
    for i, took in enumerate(minutes):
        listed.append(fx.execution(f"r{i}", f"{i}" * 40, f"feat: {i} (#{i})", 900 - i * 100, status="Succeeded"))
        actions.append({"pipelineExecutionId": f"r{i}", "stageName": "Deploy", "actionName": "Approve-Deploy",
                        "status": "Succeeded", "startTime": fx.at(900 - i * 100 + took), "lastUpdateTime": fx.at(950 - i * 100)})
    idle = fx.state()
    idle["stageStates"][1].update(inboundExecutions=[], latestExecution={"pipelineExecutionId": "r0", "status": "Succeeded"})
    idle["stageStates"][1]["actionStates"][0]["latestExecution"] = {"status": "Succeeded"}
    return {"state": idle, "executions": listed, "actions": actions}


def test_the_next_approval_is_expected_after_the_median_of_earlier_runs():
    expected = view(**runs(8, 10, 45))["expected"]
    assert expected["at"] == fx.at(1010).isoformat() and expected["commit"]["pr"] == 90 and expected["samples"] == 3


@pytest.mark.parametrize("given", [runs(8, 10), runs(8, 10, 12, status="Failed"), {**runs(8, 10, 12), "state": fx.state(waiting="r0")}])
def test_nothing_is_expected_without_enough_runs_a_running_one_or_a_free_approval(given):
    if given["state"]["stageStates"][1]["inboundExecutions"]:
        given["state"]["stageStates"][1]["inboundExecutions"] = []
    assert view(**given)["expected"] is None


def test_a_run_past_its_approval_is_not_expected_there():
    given = runs(8, 10, 12)
    given["actions"].append({**given["actions"][0], "pipelineExecutionId": "new", "startTime": fx.at(1009)})
    assert view(**given)["expected"] is None and model.MIN_SAMPLES == 3


def test_the_nightly_instructions_name_things_that_exist():
    text = (bench.ROOT / "console" / "bench" / "NIGHTLY.md").read_text()
    for path in re.findall(r"(?:console|tests)/[\w/.]+\.py", text):
        assert (bench.ROOT / path).is_file(), path
    assert json.dumps(bench.STAGES)
