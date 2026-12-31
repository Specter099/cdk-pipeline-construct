"""Claude's readings of what waits behind an approval (approval_readings): what it is given, what a
reading may do, when it is shown, and what it can cost."""

import copy
import dataclasses
import io
import json

import pytest
from test_console_api import CLAIMS, fx, handler
from test_console_live import Taken
from test_console_page import C_RUN, D_RUN, card, waiting_view  # noqa: F401 (card is a fixture)
from test_console_stack import BASE, _as_list, _statements, synth

from pipeline_console_api import feed, reader, readings  # isort: skip

MODEL = "us.anthropic.claude-opus-5-5"
GOOD = {"headline": "Adds an alarm", "risk": "low", "why": "Small.", "together": ["d undoes c"], "check": []}


class Table:
    """Just the three writes and one read of readings.py and reader.py."""

    name = "readings"

    def __init__(self):
        self.items = {}
        exceptions = type("E", (), {"ConditionalCheckFailedException": Taken})
        self.meta = type("M", (), {"client": type("C", (), {
            "exceptions": exceptions, "batch_get_item": lambda _, RequestItems: {"Responses": {self.name: [
                copy.deepcopy(self.items[k["id"]]) for k in RequestItems[self.name]["Keys"] if k["id"] in self.items]}}})()})

    def update_item(self, Key, UpdateExpression, ExpressionAttributeValues, ConditionExpression="", ExpressionAttributeNames=None):
        item, v = self.items.get(Key["id"]), ExpressionAttributeValues
        if ":most" in v and item and not (item["state"] != "ok" and item["at"] < v[":stale"] and item["attempts"] < v[":most"]):
            raise Taken
        if ":limit" in v and item and item["calls"] >= v[":limit"]:
            raise Taken
        item = self.items.setdefault(Key["id"], dict(Key))
        sets, _, adds = UpdateExpression.removeprefix("SET ").partition(" ADD ")
        for part in sets.split(", "):
            field, value = part.split(" = ")
            item[(ExpressionAttributeNames or {}).get(field, field)] = v[value]
        if adds:
            field, value = adds.split()
            item[field] = item.get(field, 0) + v[value]


class Bedrock:
    def __init__(self, answer=GOOD, stop="end_turn", error=None):
        self.answer, self.stop, self.error, self.asked = answer, stop, error, []

    def invoke_model(self, modelId, body, **_):
        self.asked.append((modelId, json.loads(body)))
        if self.error:
            raise self.error
        text = self.answer if isinstance(self.answer, str) else json.dumps(self.answer)
        message = {"stop_reason": self.stop, "usage": {"input_tokens": 9, "output_tokens": 5},
                   "content": [{"type": "thinking", "thinking": ""}, {"type": "text", "text": text}]}
        return {"body": io.BytesIO(json.dumps(message).encode())}


@pytest.fixture(autouse=True)
def environment(monkeypatch):
    for k, v in {"READINGS_TABLE": "readings", "READING_MODEL": MODEL, "READINGS_PER_DAY": "2", "READER_FUNCTION": "reader",
                 "CLIENT_ID": "client", "APPROVERS_GROUP": "approvers", "CACHE_SECONDS": "60"}.items():
        monkeypatch.setenv(k, v)


def two_waiting():
    return waiting_view([D_RUN, C_RUN, fx.execution("live", "1" * 40, "feat: live (#1)", 0)], waiting="c", inbound=["d"])


def read(table, pipelines, bedrock, now=1_800_000_000):
    """What the feed and the reader do between them."""
    for wanted in readings.missing(table, pipelines, now=lambda: now):
        reader.handler(json.loads(json.dumps(wanted)), None, table=table, bedrock=bedrock, now=lambda: now)


def shown(table, pipeline, now=1_800_000_000):
    pipeline = copy.deepcopy(pipeline)
    readings.attach(table, [pipeline], now=lambda: now)
    return pipeline["waiting"][0]


def test_claude_gets_every_commit_and_no_token_and_is_asked_once():
    table, bedrock, p = Table(), Bedrock(), two_waiting()
    read(table, [p], bedrock)
    read(table, [p], bedrock)
    ((model, body),) = bedrock.asked
    sent = body["messages"][0]["content"]
    assert model == MODEL and "feat: alarm (#54)" in sent and "chore: bump boto3 (#53)" in sent
    assert fx.TOKEN not in json.dumps(body) and body["max_tokens"] == reader.MAX_TOKENS
    assert shown(table, p)["reading"]["headline"] == "Adds an alarm"


def test_the_same_approval_asked_for_twice_at_once_costs_one_call():
    table, bedrock = Table(), Bedrock()
    (wanted,) = readings.missing(table, [two_waiting()])
    for _ in range(2):
        reader.handler(wanted, None, table=table, bedrock=bedrock)
    assert len(bedrock.asked) == 1


def test_a_reading_never_shows_beside_anything_but_what_it_was_made_from():
    table, p = Table(), two_waiting()
    read(table, [p], Bedrock())
    for change in (
        lambda w: w["included"].insert(0, {**w["included"][0], "short": "eeeeeee", "title": "one more"}),
        lambda w: w["plans"].append("site: 1 to destroy (plan ab)"),
        lambda w: w["rollback"].append(w["included"][0]),
        lambda w: w["included"][0].update(body="another message"),
        lambda w: w.update(live=None),
    ):
        other = copy.deepcopy(p)
        change(other["waiting"][0])
        assert "reading" not in shown(table, other)


def test_waiting_longer_does_not_ask_again():
    p = two_waiting()
    later = copy.deepcopy(p)
    later["waiting"][0].update(since="2030", expires="2031", latestState="running")
    assert readings.missing(Table(), [p])[0]["id"] == readings.missing(Table(), [later])[0]["id"]


def test_claude_can_raise_the_risk_but_not_lower_it():
    p = two_waiting()
    p["waiting"][0]["briefs"] = [{"risk": "high", "headline": "drops a table"}]
    p["waiting"][0]["groupKey"] = "k"
    table = Table()
    read(table, [p], Bedrock())
    w = shown(table, p)
    assert w["reading"]["risk"] == "high" and w["groupKey"] is None
    rollback = {"terraform": [], "takesOffLive": [1], "changesThePipelineItself": False}
    assert readings.floor(rollback) == "medium"


@pytest.mark.parametrize(("bedrock", "why"), [
    (Bedrock(stop="refusal"), "refusal"),
    (Bedrock(stop="max_tokens"), "max_tokens"),
    (Bedrock(answer="not json"), "could not be read"),
    (Bedrock(answer={**GOOD, "risk": "none"}), "could not be read"),
    (Bedrock(error=RuntimeError("x")), "RuntimeError"),
])
def test_without_a_whole_answer_the_card_says_why_and_it_is_tried_three_times_in_all(bedrock, why):
    table, p, now = Table(), two_waiting(), 1_800_000_000
    for i in range(6):
        table.items.pop("#day-2027-01-15", None)
        read(table, [p], bedrock, now + i * (readings.STALE_SECONDS + 1))
        read(table, [p], bedrock, now + i * (readings.STALE_SECONDS + 1) + 5)
    assert len(bedrock.asked) == readings.ATTEMPTS
    assert shown(table, p)["reading"]["state"] == "unavailable" and why in shown(table, p)["reading"]["why"]


def test_a_day_has_only_so_many_calls():
    table, bedrock = Table(), Bedrock()
    for name in "abcd":
        read(table, [{**two_waiting(), "name": name}], bedrock)
    assert len(bedrock.asked) == 2
    assert "used up" in shown(table, {**two_waiting(), "name": "d"})["reading"]["why"]
    read(table, [{**two_waiting(), "name": "e"}], bedrock, 1_800_000_000 + 86400)
    assert len(bedrock.asked) == 3


def test_long_messages_are_cut_and_say_so():
    p = two_waiting()
    for c in p["waiting"][0]["included"]:
        c["body"] = "x" * 15_000
    given = readings.facts("p", p["waiting"][0])
    assert sum(len(c["message"]) for c in given["commitsNewestFirst"]) == readings.MAX_BODIES
    assert given["commitsNewestFirst"][-1]["messageCut"]


# --- the feed and the read API ------------------------------------------------------------------------


def test_the_feed_asks_only_for_what_is_missing_and_never_fails_for_it(monkeypatch):
    table, asked = Table(), []
    feed.ask_claude([two_waiting()], table=table, invoke=lambda **k: asked.append(k))
    assert len(asked) == 1 and asked[0]["InvocationType"] == "Event"
    reader.handler(json.loads(asked[0]["Payload"]), None, table=table, bedrock=Bedrock())
    feed.ask_claude([two_waiting()], table=table, invoke=lambda **k: asked.append(k))
    assert len(asked) == 1
    feed.ask_claude([two_waiting()], table=object(), invoke=lambda **k: 1 / 0)
    monkeypatch.delenv("READER_FUNCTION")
    feed.ask_claude([two_waiting()], table=table, invoke=lambda **k: 1 / 0)


@pytest.mark.parametrize("path", ["/api/overview", "/api/pipelines/a"])
def test_the_api_adds_a_reading_even_to_an_answer_it_had_kept(monkeypatch, path):
    table, client = Table(), fx.FakeCodePipeline(names=("a",))
    monkeypatch.setattr(handler, "_readings_table", table)
    monkeypatch.setattr(handler, "_cache", {})

    def waiting():
        event = {"rawPath": path, "requestContext": {"authorizer": {"jwt": {"claims": CLAIMS}}}}
        body = json.loads(handler.handler(event, None, client=client)["body"])
        return body.get("pipelines", [body])[0]["waiting"][0]

    assert "reading" not in waiting()
    read(table, [handler.pipeline_view(client, "a")], Bedrock(), int(handler.time.time()))
    assert waiting()["reading"]["state"] == "ok"
    monkeypatch.setattr(handler, "_readings_table", object())  # cannot be read: the approval still shows
    assert "reading" not in waiting()


# --- the card --------------------------------------------------------------------------------------------


def test_the_card_shows_the_reading_as_text_and_what_it_did_not_see(card):  # noqa: F811
    p = two_waiting()
    plain = card(p)
    p["waiting"][0]["reading"] = {"state": "ok", **GOOD, "headline": "<b>Adds</b>", "model": MODEL}
    seen = card(p)
    assert "<b>Adds</b>" in seen["shown"] and "d undoes c" in seen["shown"] and "has not seen the code" in seen["shown"]
    assert seen["buttons"] == plain["buttons"]
    p["waiting"][0]["reading"] = {"state": "unavailable", "why": "Bedrock is busy"}
    assert "No reading from Claude: Bedrock is busy." in card(p)["shown"]


# --- infrastructure ----------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def on():
    return synth(live_updates=True, approval_readings=True, approvable_pipelines=("*",))


def test_off_by_default_and_never_without_live_updates():
    assert "bedrock" not in json.dumps(synth(live_updates=True).to_json())
    with pytest.raises(ValueError, match="live_updates"):
        dataclasses.replace(BASE, approval_readings=True)


def test_the_reader_can_call_one_model_and_write_readings_and_nothing_else(on):
    found = _statements(on, "ReaderServiceRole")
    assert {a for st in found for a in _as_list(st["Action"])} == {"bedrock:InvokeModel", "dynamodb:UpdateItem"}
    assert all("claude-opus-5-5" in json.dumps(st["Resource"]) for st in found if "bedrock" in json.dumps(st["Action"]))
    for other in ("Read", "Approve", "Feed"):
        assert "bedrock" not in json.dumps(_statements(on, f"{other}ServiceRole"))


def test_approving_knows_nothing_of_readings(on):
    assert "Readings" not in json.dumps(_statements(on, "ApproveServiceRole"))
    (approve,) = [f for k, f in on.find_resources("AWS::Lambda::Function").items() if k.startswith("Approve")]
    assert "READINGS_TABLE" not in approve["Properties"]["Environment"]["Variables"]


def test_a_failed_reader_is_not_run_again_by_lambda(on):
    on.has_resource_properties("AWS::Lambda::EventInvokeConfig", {"MaximumRetryAttempts": 0})
