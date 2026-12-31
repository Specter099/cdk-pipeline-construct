"""Keeps the ready-made list of pipelines current (``live_updates``).

CodePipeline announces every change on EventBridge. An event only says "read this pipeline again", so
one that arrives twice, late or out of order does no harm. The events pass through a queue, which
gathers a second's worth: a pipeline in several of them is read once. A read can start before
CodePipeline's own answers have caught up with the event, so each is repeated ten seconds later. A
full read every few minutes repairs whatever was missed and drops deleted pipelines.

It reads CodePipeline and writes the list. With ``approval_readings`` it also has reader.py ask Claude about
each approval that has no reading yet.
"""

from __future__ import annotations

import json
import logging
import os
import time

from . import readings, store
from .handler import _NAME, _codepipeline, overview, read_summary

log = logging.getLogger(__name__)

AGAIN_SECONDS = 10


def names_in(records: list[dict]) -> tuple[list[str], list[str]]:
    """(every pipeline the messages name, those to read once more later), each once."""
    every, later = set(), set()
    for record in records:
        body = json.loads(record["body"])
        name = body.get("again") or (body.get("detail") or {}).get("pipeline")
        if not isinstance(name, str) or not _NAME.match(name):
            log.warning("a message names no pipeline")
            continue
        every.add(name)
        if "again" not in body:
            later.add(name)
    return sorted(every), sorted(later)


def sweep(client, table, now) -> None:
    began = now()
    pipelines = overview(client)["pipelines"]
    for summary in pipelines:
        store.put(table, summary["name"], summary, began)
    store.swept(table, began, {p["name"] for p in pipelines})
    ask_claude(pipelines)


def ask_claude(pipelines: list[dict], table=None, invoke=None) -> None:
    """Have reader.py read each waiting approval that has no reading. It must not hold up the list."""
    if not os.environ.get("READER_FUNCTION"):
        return
    try:
        if invoke is None:
            import boto3  # provided by the Lambda runtime

            invoke = boto3.client("lambda").invoke
        for wanted in readings.missing(table or store.table_at(os.environ["READINGS_TABLE"]), pipelines):
            invoke(FunctionName=os.environ["READER_FUNCTION"], InvocationType="Event", Payload=json.dumps(wanted))
    except Exception:
        log.exception("could not ask for readings")


def keep_warm() -> None:
    """Keep a copy of the read function running, so that opening the console never waits for one."""
    if not os.environ.get("READ_FUNCTION"):
        return
    import boto3  # provided by the Lambda runtime

    boto3.client("lambda").invoke(
        FunctionName=os.environ["READ_FUNCTION"], InvocationType="Event", Payload=json.dumps({"warm": True})
    )


def handler(event: dict, context: object, client=None, table=None, queue=None, now=time.time_ns) -> None:
    client = client or _codepipeline()
    table = table or store.table_at(os.environ["FEED_TABLE"])
    if "Records" not in event:
        sweep(client, table, now)
        keep_warm()
        return
    every, later = names_in(event["Records"])
    if later:  # first: if a read below fails, the retry still comes with its second look
        if queue is None:
            import boto3  # provided by the Lambda runtime

            queue = boto3.client("sqs")
        for name in later:
            queue.send_message(
                QueueUrl=os.environ["FEED_QUEUE"],
                MessageBody=json.dumps({"again": name}),
                DelaySeconds=AGAIN_SECONDS,
            )
    changed = []
    for name in every:
        began = now()
        try:
            summary = read_summary(client, name)
        except Exception as error:
            if type(error).__name__ == "PipelineNotFoundException":
                continue  # deleted: the next full read drops it
            raise  # the queue brings the message back
        if store.put(table, name, summary, began):
            changed.append(summary)
    ask_claude(changed)
