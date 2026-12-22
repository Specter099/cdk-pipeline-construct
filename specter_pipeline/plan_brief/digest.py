"""Runs inside ``Plan-<name>``: turn the plan JSON into a digest that is safe to show a model.

The plan JSON holds the prior state and every sensitive value in clear text. The digest holds
none of it: resource addresses, types, actions and the *names* of changed attributes, plus a risk
floor worked out by fixed rules. Standard library only; run as
``python3 -I -c <this file> tfplan.json <root name> <plan sha256>`` and read stdout.
"""
import json
import re
import sys

MAX_RESOURCES = 150
MAX_NAMES = 25
LEVELS = ("low", "medium", "high")
#: Resource types whose change deserves a second look: identity, network edges, keys, DNS,
#: and (for the GitHub provider) who can push where.
SENSITIVE = re.compile(
    r"iam|polic|_role|security_group|kms|secret|route53|dns|vpc|subnet|route_table|network_acl"
    r"|firewall|certificate|public_access|branch_protection|ruleset|collaborator|membership"
    r"|deploy_key|webhook|actions_secret|permission"
)


def changed_names(change):
    before, after = change.get("before"), change.get("after")
    if not isinstance(before, dict) or not isinstance(after, dict):
        return []
    unknown = change.get("after_unknown") if isinstance(change.get("after_unknown"), dict) else {}
    names = {k for k in set(before) | set(after) if before.get(k) != after.get(k)}
    names |= {k for k, v in unknown.items() if v}
    return sorted(names)


def sensitive_names(change, names):
    marked = set()
    for key in ("before_sensitive", "after_sensitive"):
        value = change.get(key)
        if isinstance(value, dict):
            marked |= {k for k, v in value.items() if v}
    return sorted(marked & set(names))


def digest(plan, root, sha):
    counts = {k: 0 for k in ("add", "change", "destroy", "replace", "import", "forget", "move")}
    resources, reasons, level = [], [], 0
    destroyed, touched = [], []
    for rc in plan.get("resource_changes") or []:
        change = rc.get("change") or {}
        actions = [a for a in change.get("actions") or [] if a not in ("no-op", "read")]
        moved_from = rc.get("previous_address")
        if not actions and not change.get("importing") and not moved_from:
            continue
        replace = {"delete", "create"} <= set(actions)
        counts["replace"] += replace
        counts["add"] += "create" in actions and not replace
        counts["destroy"] += "delete" in actions and not replace
        counts["change"] += "update" in actions
        counts["forget"] += "forget" in actions
        counts["import"] += bool(change.get("importing"))
        counts["move"] += bool(moved_from)
        address, rtype = str(rc.get("address")), str(rc.get("type"))
        if "delete" in actions or "forget" in actions:
            destroyed.append(address)
        if SENSITIVE.search(rtype):
            touched.append(address)
        names = changed_names(change)
        entry = {"address": address, "type": rtype, "actions": actions}
        if moved_from:
            entry["moved_from"] = str(moved_from)
        if names:
            entry["changed"] = names[:MAX_NAMES]
            marked = sensitive_names(change, names)
            if marked:
                entry["sensitive"] = marked[:MAX_NAMES]
        if rc.get("action_reason"):
            entry["reason"] = str(rc["action_reason"])
        resources.append(entry)
    if destroyed:
        level = 2
        reasons.append(f"{len(destroyed)} deleted, replaced or forgotten: " + ", ".join(destroyed[:5]))
    if touched:
        level = max(level, 1)
        reasons.append(f"{len(touched)} access, network or key resources touched: " + ", ".join(touched[:5]))
    if len(resources) > 20:
        level = max(level, 1)
        reasons.append(f"{len(resources)} resources change in one run")
    return {
        "v": 1,
        "plan": sha,
        "root": root,
        "counts": counts,
        "floor": LEVELS[level],
        "reasons": reasons,
        "total": len(resources),
        "omitted": max(0, len(resources) - MAX_RESOURCES),
        "resources": resources[:MAX_RESOURCES],
    }


if __name__ == "__main__":
    with open(sys.argv[1]) as fh:
        print(json.dumps(digest(json.load(fh), sys.argv[2], sys.argv[3]), sort_keys=True))
