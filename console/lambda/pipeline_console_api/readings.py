"""Claude's reading of what waits behind an approval (``approval_readings``): the facts it is given and
where its answers are kept. reader.py asks Claude; feed.py says when; handler.py shows the answer.

A reading is kept under a hash of the exact facts it was made from. The read API works that hash out
again from the approval it is about to show, so a reading never appears beside anything else: one more
commit, or another plan, and it is gone until the new one is there.

Advice only. approve.py knows nothing of it.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import Iterator

log = logging.getLogger(__name__)

#: Part of every hash. Raise it when the question to Claude changes.
VERSION = 1
RISKS = ("low", "medium", "high")
#: Characters of commit messages (without their titles) given to Claude, newest commit first.
MAX_BODIES = 20_000
#: A reading that has not come back after this long never will.
STALE_SECONDS = 360
#: How often the same facts are tried before the page is left without a reading.
ATTEMPTS = 3


def _briefs(briefs: list[dict]) -> list[dict]:
    keep = ("root", "risk", "headline", "summary", "blastRadius", "irreversible", "rollback", "reasons", "omitted")
    return [{k: b[k] for k in keep if b.get(k)} for b in briefs]


def _named(commits: list[dict]) -> list[dict]:
    return [{"commit": c["short"], "title": c["title"]} for c in commits]


def facts(pipeline: str, w: dict) -> dict | None:
    """What the console already knows about a waiting approval. No code, logs or plan values.

    Only what a decision depends on: what changes by itself (how long it has waited, whether a newer
    run's checks are done) is left out, or it would ask for a new reading each time.
    """
    if not w.get("commit"):
        return None
    left, commits = MAX_BODIES, []
    for c in w["included"]:
        body = c["body"][:left]
        left -= len(body)
        commits.append({"commit": c["short"], "title": c["title"], "message": body, "role": c["role"],
                        **({"messageCut": True} if len(body) < len(c["body"]) else {}),
                        **({"alreadyLive": True} if c.get("alreadyLive") else {})})
    newest = next((q for q in w["queued"] if w["latest"] and q["sha"] == w["latest"]["sha"]), None)
    return {
        "pipeline": pipeline,
        "stage": w["stage"],
        "changesThePipelineItself": w["updatesPipeline"],
        "live": _named([w["live"]])[0] if w["live"] else None,
        "waiting": w["commit"]["short"],
        "commitsNewestFirst": commits,
        "listMayMissCommits": w["includedUnknown"] or w["newerUnknown"],
        "takesOffLive": _named(w["rollback"]),
        "newerRunsOfOlderCommits": _named(w["reruns"]),
        "terraform": [
            {"commit": q["short"], "plans": q["plans"], "briefs": _briefs(q["briefs"])}
            for q in ({**w["commit"], "plans": w["plans"], "briefs": w["briefs"]}, newest)
            if q and (q["plans"] or q["briefs"])
        ],
    }


def floor(given: dict) -> str:
    """The least risk the facts allow, whatever Claude says."""
    found = [b["risk"] for t in given["terraform"] for b in t["briefs"] if b.get("risk") in RISKS]
    if given["takesOffLive"] or given["changesThePipelineItself"]:
        found.append("medium")
    return max(found, key=RISKS.index, default="low")


def key(given: dict) -> str:
    return hashlib.sha256(json.dumps([VERSION, given], sort_keys=True).encode()).hexdigest()


def _waiting(pipelines: list[dict]) -> Iterator[tuple[dict, dict, str]]:
    for p in pipelines:
        for w in p.get("waiting", []):
            given = facts(p["name"], w)
            if given:
                yield w, given, key(given)


def _items(table, keys: list[str]) -> dict[str, dict]:
    found, keys = {}, sorted(set(keys))
    for i in range(0, len(keys), 100):
        page = table.meta.client.batch_get_item(
            RequestItems={table.name: {"Keys": [{"id": k} for k in keys[i : i + 100]]}}
        )
        found.update({item["id"]: item for item in page["Responses"].get(table.name, [])})
    return found


def _over(item: dict, now: float) -> bool:
    return item["state"] != "ok" and now - int(item["at"]) > STALE_SECONDS


def missing(table, pipelines: list[dict], now=time.time) -> list[dict]:
    """The approvals to ask Claude about: not read yet, or failed a while ago and worth another try."""
    wanted = {k: given for _, given, k in _waiting(pipelines)}
    have = _items(table, list(wanted)) if wanted else {}
    return [
        {"id": k, "facts": given}
        for k, given in wanted.items()
        if k not in have or (_over(have[k], now()) and int(have[k]["attempts"]) < ATTEMPTS)
    ]


def attach(table, pipelines: list[dict], now=time.time) -> None:
    """Put each approval's reading beside it, as ``reading``. An approval Claude finds riskier than low
    keeps its own card, as one with such a plan brief does."""
    found = list(_waiting(pipelines))
    have = _items(table, [k for _, _, k in found]) if found else {}
    for w, _, k in found:
        item = have.get(k)
        if not item:
            continue
        if item["state"] == "ok":
            w["reading"] = {"state": "ok", **json.loads(item["reading"])}
            if w["reading"]["risk"] != "low":
                w["groupKey"] = None
        elif item["state"] == "reading" and not _over(item, now()):
            w["reading"] = {"state": "reading"}
        else:
            w["reading"] = {"state": "unavailable", "why": item.get("why") or "it did not finish"}
