"""The ready-made list of pipelines, kept by feed.py and read by handler.py (``live_updates``).

One item per pipeline: its summary, gzipped, and when the read behind it began. One more says when
every pipeline was last read. Approving never looks here: approve.py asks CodePipeline.
"""

from __future__ import annotations

import gzip
import json
from collections.abc import Collection

#: Not a possible pipeline name.
SWEEP = "#sweep"


def table_at(name: str):
    import boto3  # provided by the Lambda runtime; tests pass their own table

    return boto3.resource("dynamodb").Table(name)


def put(table, name: str, summary: dict, began: int) -> bool:
    """Keep the summary, unless a read that began later is already there (then False)."""
    try:
        table.put_item(
            Item={"name": name, "began": began, "view": gzip.compress(json.dumps(summary).encode(), 6, mtime=0)},
            ConditionExpression="attribute_not_exists(began) OR began < :began",
            ExpressionAttributeValues={":began": began},
        )
    except table.meta.client.exceptions.ConditionalCheckFailedException:
        return False
    return True


def swept(table, began: int, names: Collection[str]) -> None:
    """Every pipeline was read: drop the ones that no longer exist and say when."""
    for name in _items(table, ConsistentRead=True, ProjectionExpression="#n, began", ExpressionAttributeNames={"#n": "name"}):
        # one read since then is of a pipeline made during the sweep
        if name["name"] != SWEEP and name["name"] not in names and int(name["began"]) < began:
            table.delete_item(Key={"name": name["name"]})
    table.put_item(Item={"name": SWEEP, "began": began})


def load(table) -> tuple[list[dict], int]:
    """Every summary by name, and when the last full read began (0: never)."""
    at, found = 0, {}
    for item in _items(table):
        if item["name"] == SWEEP:
            at = int(item["began"])
        else:
            view = item["view"]
            found[item["name"]] = json.loads(gzip.decompress(getattr(view, "value", view)))
    return [found[name] for name in sorted(found)], at


def _items(table, **query):
    while True:
        page = table.scan(**query)
        yield from page["Items"]
        if not page.get("LastEvaluatedKey"):
            return
        query["ExclusiveStartKey"] = page["LastEvaluatedKey"]
