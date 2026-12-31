"""Live updates: the ready-made list (console/lambda feed.py and store.py) must always end up saying
what CodePipeline says, whatever order its events and reads come in."""

import copy
import json
import os
import random
import re

import pytest
from test_console_api import CLAIMS, fx, handler, model
from test_console_stack import _as_list, _statements, synth

from pipeline_console_api import feed, store  # isort: skip  (test_console_api puts it on the path)

#: More for a long run: CONSOLE_HISTORIES=100000 pytest tests/test_console_live.py -k histories
HISTORIES = int(os.environ.get("CONSOLE_HISTORIES", "150"))
SEED = os.environ.get("CONSOLE_SEED", "1")


class Taken(Exception):
    pass


class FakeTable:
    """As much of a DynamoDB table as store.py uses, two items to a page."""

    def __init__(self):
        self.items = {}
        self.meta = type("M", (), {"client": type("C", (), {"exceptions": type("E", (), {
            "ConditionalCheckFailedException": Taken})})})

    def put_item(self, Item, ConditionExpression=None, ExpressionAttributeValues=None):
        old = self.items.get(Item["name"])
        if ConditionExpression and old and not old["began"] < ExpressionAttributeValues[":began"]:
            raise Taken
        self.items[Item["name"]] = Item

    def delete_item(self, Key):
        del self.items[Key["name"]]

    def scan(self, ExclusiveStartKey=None, **_):
        left = [n for n in sorted(self.items) if not ExclusiveStartKey or n > ExclusiveStartKey["name"]]
        page = {"Items": [self.items[n] for n in left[:2]]}
        return {**page, "LastEvaluatedKey": {"name": left[1]}} if len(left) > 2 else page


class PipelineNotFoundException(Exception):
    pass


class World:
    """An account's pipelines, each in a made-up but well-formed state."""

    def __init__(self, rng):
        self.rng, self.pipelines = rng, {}

    def change(self, name):
        self.pipelines[name] = invent(self.rng, name)

    def list_pipelines(self, **_):
        return {"pipelines": [{"name": n} for n in self.pipelines]}

    def _of(self, name):
        if name not in self.pipelines:
            raise PipelineNotFoundException(name)
        return self.pipelines[name]

    def get_pipeline(self, name):
        return {"pipeline": self._of(name)["definition"]}

    def get_pipeline_state(self, name):
        return self._of(name)["state"]

    def list_pipeline_executions(self, pipelineName, maxResults):
        return {"pipelineExecutionSummaries": self._of(pipelineName)["listed"]}

    def list_action_executions(self, pipelineName, maxResults):
        return {"actionExecutionDetails": self._of(pipelineName)["actions"]}

    def get_pipeline_execution(self, pipelineName, pipelineExecutionId):
        return {"pipelineExecution": self._of(pipelineName)["every"][pipelineExecutionId]}


STATUSES = ("InProgress", "Succeeded", "Failed", "Stopped", "Superseded")


def invent(rng, name):
    """Merges, re-runs, rollbacks, runs too old to be listed, several held at the approval."""
    shas = [f"{rng.getrandbits(160):040x}" for _ in range(rng.randint(1, 6))]
    runs = []
    for i in range(rng.randint(1, 9)):
        sha = rng.choice(shas)
        run = fx.execution(f"{name}-{i}", sha, f"change {sha[:4]} (#{shas.index(sha) + 1})", i * 3 + rng.randint(0, 3),
                           status=rng.choice(STATUSES), restart=rng.random() < 0.2)
        if rng.random() < 0.1:
            run["trigger"] = {"triggerType": rng.choice(["ManualRollback", "AutomatedRollback"])}
            run["executionType"] = "ROLLBACK"
        runs.append(run)
    runs.reverse()
    listed = runs[: rng.randint(0, len(runs))] if rng.random() < 0.2 else runs
    ids = [r["pipelineExecutionId"] for r in runs]
    definition = copy.deepcopy(fx.definition(name))
    definition["executionMode"] = rng.choice(["SUPERSEDED", "QUEUED", "PARALLEL"])
    state = fx.state(waiting=rng.choice(ids), closed=rng.random() < 0.1)
    deploy = state["stageStates"][1]
    held = rng.sample(ids, rng.randint(0, min(3, len(ids))))
    deploy["inboundExecutions"] = [{"pipelineExecutionId": i, "status": "InProgress"} for i in held]
    if rng.random() < 0.4:
        deploy["actionStates"][0]["latestExecution"] = {"status": rng.choice(["Succeeded", "Failed"])}
        deploy["latestExecution"]["status"] = rng.choice(STATUSES)
    actions = [
        {"pipelineExecutionId": rng.choice(ids), "stageName": "Deploy", "actionName": "Deploy-site",
         "status": rng.choice(["Succeeded", "Failed"]), "lastUpdateTime": fx.at(rng.randint(0, 60))}
        for _ in range(rng.randint(0, 4))
    ]
    return {"definition": definition, "state": state, "listed": listed, "actions": actions,
            "every": {r["pipelineExecutionId"]: r for r in runs}}


def plainly(client):
    """The list as it was made before anything was sped up: one call after another."""
    found = []
    for name in sorted(p["name"] for p in client.list_pipelines()["pipelines"]):
        view = model.build_view(
            client.get_pipeline(name=name)["pipeline"],
            client.get_pipeline_state(name=name),
            client.list_pipeline_executions(pipelineName=name, maxResults=30)["pipelineExecutionSummaries"],
            client.list_action_executions(pipelineName=name, maxResults=100)["actionExecutionDetails"],
            lambda i, name=name: client.get_pipeline_execution(pipelineName=name, pipelineExecutionId=i)["pipelineExecution"],
        )
        runs = [{"id": r["id"], "status": r["status"]} for row in view.pop("history") for r in row["runs"]]
        found.append({**view, "runs": runs})
    return json.loads(json.dumps(found))


class Queue:
    def __init__(self):
        self.sent = []

    def send_message(self, QueueUrl, MessageBody, DelaySeconds):
        assert DelaySeconds == feed.AGAIN_SECONDS
        self.sent.append(MessageBody)


def event(name):
    return json.dumps({"source": "aws.codepipeline", "detail": {"pipeline": name, "state": "STARTED"}})


def records(*bodies):
    return {"Records": [{"body": b} for b in bodies]}


@pytest.fixture(autouse=True)
def feed_environment(monkeypatch):
    monkeypatch.setenv("FEED_QUEUE", "https://queue.test")
    monkeypatch.setenv("FEED_TABLE", "views")


def test_whatever_the_order_of_events_and_reads_the_list_ends_up_as_codepipeline_has_it():
    """Invented histories: changes whose events arrive late, twice and out of order, and reads that
    overtake each other. The fast list must equal the plain one every time."""
    for history in range(HISTORIES):
        rng = random.Random(f"{SEED}-{history}")
        world, table, queue, clock = World(rng), FakeTable(), Queue(), iter(range(1, 10**9))
        for i in range(rng.randint(1, 4)):
            world.change(f"p{i}")
        feed.sweep(world, table, clock.__next__)
        waiting, slow = [], []  # events on their way; reads done but not yet written
        for _ in range(rng.randint(1, 8)):
            name = rng.choice(list(world.pipelines))
            world.change(name)
            waiting += [event(name)] * rng.randint(1, 2)
            rng.shuffle(waiting)
            if rng.random() < 0.6:
                batch = [waiting.pop() for _ in range(rng.randint(1, len(waiting)))]
                if rng.random() < 0.4:  # a second copy of the function, slower to write than the next one
                    slow += [(n, handler.read_summary(world, n), next(clock)) for n in feed.names_in(records(*batch)["Records"])[0]]
                else:
                    feed.handler(records(*batch), None, client=world, table=table, queue=queue, now=clock.__next__)
            if slow and rng.random() < 0.5:
                name, summary, began = slow.pop(rng.randrange(len(slow)))
                store.put(table, name, summary, began)
        if waiting:
            feed.handler(records(*waiting), None, client=world, table=table, queue=queue, now=clock.__next__)
        for name, summary, began in slow:
            store.put(table, name, summary, began)
        plain = plainly(world)
        assert store.load(table)[0] == plain, f"history {SEED}-{history}"
        assert json.loads(json.dumps(handler.overview(world)))["pipelines"] == plain, f"history {SEED}-{history}"
        if rng.random() < 0.3:  # deleted pipelines go, new ones come, with the next full read
            world.pipelines.pop(rng.choice(list(world.pipelines)))
            world.change("new")
            feed.sweep(world, table, clock.__next__)
            assert store.load(table)[0] == plainly(world), f"history {SEED}-{history}"


def test_a_pipeline_in_many_events_is_read_once_and_looked_at_once_more_later():
    world, table, queue = World(random.Random(1)), FakeTable(), Queue()
    world.change("a")
    feed.handler(records(*[event("a")] * 30), None, client=world, table=table, queue=queue)
    assert queue.sent == [json.dumps({"again": "a"})]
    feed.handler(records(*queue.sent), None, client=world, table=table, queue=queue)
    assert len(queue.sent) == 1  # the second look asks for no third
    assert list(table.items) == ["a"]


def test_events_of_deleted_pipelines_and_odd_messages_do_not_block_the_others():
    world, table = World(random.Random(1)), FakeTable()
    world.change("z")
    odd = [event("gone"), event("../x"), json.dumps({"detail": None}), event("z")]
    feed.handler(records(*odd), None, client=world, table=table, queue=Queue())
    assert list(table.items) == ["z"]


def test_a_read_that_fails_brings_the_message_back():
    fake = fx.FakeCodePipeline(names=("a",), broken=("a",))
    with pytest.raises(RuntimeError):
        feed.handler(records(event("a")), None, client=fake, table=FakeTable(), queue=Queue())


# --- the read API --------------------------------------------------------------------------------


@pytest.fixture
def listed(monkeypatch):
    monkeypatch.setenv("CLIENT_ID", "client")
    monkeypatch.setenv("APPROVERS_GROUP", "approvers")
    monkeypatch.setenv("CACHE_SECONDS", "0")
    world, table = World(random.Random(3)), FakeTable()
    for name in ("a", "b"):
        world.change(name)
    monkeypatch.setattr(handler, "_table", table)
    feed.sweep(world, table, handler.time.time_ns)
    return world, table


def get(client, **query):
    request = {"rawPath": "/api/overview", "queryStringParameters": query or None,
               "requestContext": {"authorizer": {"jwt": {"claims": CLAIMS}}}}
    answer = handler.handler(request, None, client=client)
    assert answer["statusCode"] == 200 and fx.TOKEN not in answer["body"]
    return json.loads(answer["body"])


def test_the_list_is_answered_without_asking_codepipeline(listed):
    body = get(object())  # any call would fail
    assert body["pipelines"] == plainly(listed[0]) and body["asOf"]
    again = get(object(), seen=body["version"])
    assert set(again) == {"same", "version", "asOf"}


def test_a_change_gets_a_new_version(listed):
    world, table = listed
    before = get(object())["version"]
    world.change("a")
    feed.handler(records(event("a")), None, client=world, table=table, queue=Queue())
    assert get(object(), seen=before)["pipelines"] == plainly(world)


def test_after_a_decision_the_page_can_have_that_pipeline_read_itself(listed):
    world, _ = listed
    world.change("a")
    assert get(world)["pipelines"] != plainly(world)
    assert get(world, fresh="a,not-a-pipeline")["pipelines"] == plainly(world)


def test_a_list_that_is_too_old_or_missing_is_not_used(listed):
    world, table = listed
    world.change("a")
    table.items[store.SWEEP]["began"] = handler.time.time_ns() - (handler.LIST_TOO_OLD_SECONDS + 5) * 10**9
    body = get(world)
    assert body["pipelines"] == plainly(world) and "version" not in body
    table.items.clear()
    assert get(world)["pipelines"] == plainly(world)


def test_nobody_reads_the_list_without_the_group(listed):
    request = {"rawPath": "/api/overview", "requestContext": {"authorizer": {"jwt": {"claims": {}}}}}
    assert handler.handler(request, None, client=object())["statusCode"] == 403


# --- infrastructure --------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def live():
    return synth(live_updates=True, approvable_pipelines=("*",))


def test_off_by_default():
    text = json.dumps(synth().to_json())
    assert "FEED_TABLE" not in text and "AWS::SQS::Queue\"" not in text


def test_the_feed_reads_codepipeline_and_writes_only_the_list(live):
    actions = {a for st in _statements(live, "FeedServiceRole") for a in _as_list(st["Action"])}
    assert {a for a in actions if a.startswith("codepipeline:")} and all(
        re.match("codepipeline:(Get|List)|sqs:|lambda:InvokeFunction$|dynamodb:(PutItem|DeleteItem|Scan)$", a) for a in actions)
    tables = [st["Resource"] for st in _statements(live, "FeedServiceRole") if "dynamodb:Scan" in _as_list(st["Action"])]
    (invoked,) = [st["Resource"] for st in _statements(live, "FeedServiceRole") if st["Action"] == "lambda:InvokeFunction"]
    assert "Read" in json.dumps(invoked) and "Approve" not in json.dumps(invoked)  # it can wake the read function, not decide
    assert "Views" in json.dumps(tables) and "Audit" not in json.dumps(tables)


def test_the_read_function_can_only_read_the_list(live):
    actions = {a for st in _statements(live, "ReadServiceRole") for a in _as_list(st["Action"])}
    assert {a for a in actions if not a.startswith("codepipeline:")} == {"dynamodb:Scan"}


def test_approving_never_uses_the_list(live):
    assert "Views" not in json.dumps(_statements(live, "ApproveServiceRole"))
    (approve,) = [f for k, f in live.find_resources("AWS::Lambda::Function").items() if k.startswith("Approve")]
    assert "FEED_TABLE" not in approve["Properties"]["Environment"]["Variables"]


def test_every_kind_of_change_reaches_the_queue(live):
    (rule,) = [r for k, r in live.find_resources("AWS::Events::Rule").items() if k.startswith("PipelineChanged")]
    assert len(rule["Properties"]["EventPattern"]["detail-type"]) == 3
    live.has_resource_properties("AWS::Events::Rule", {"ScheduleExpression": "rate(5 minutes)"})
