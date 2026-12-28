"""Runs inside ``Compare-pipeline``: would this commit change the pipeline itself?

It compares the template Synth wrote for the pipeline's own stack with the one CloudFormation has
live, and writes two files: ``yes`` or ``no``, and one line for the approver that says what would
change, worst first (an approval that disappears, new permissions).

It runs none of the repo's code: the template is data, and its names are cut down to plain
characters before they are shown. Being unsure counts as a change. So a wrong answer either asks
for an approval that was not needed or leaves the pipeline as it was; it never updates it unasked.

Run as ``python3 -I -c <this file> <template.json> <stack> <changed> <summary>``.
"""
import json
import re
import subprocess
import sys
import time

#: The console and the approval show this much (see ``gate.SUMMARY_LIMIT``).
LIMIT = 300
#: How long to wait for a running update of the stack: the pipeline restarts while its own stack
#: is still finishing.
WAIT_SECONDS = 300
UNREADABLE = "Pipeline: could not compare it with the live one. Read the commit before approving"


def aws(*args):
    out = subprocess.run(  # fixed command, no shell
        ["aws", "cloudformation", *args, "--output", "json"], capture_output=True, text=True, check=False
    )
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip()[-500:])
    return json.loads(out.stdout)


def live_template(stack, call=aws, sleep=time.sleep, clock=time.monotonic):
    """The stack's live template, once no update of it is running."""
    deadline = clock() + WAIT_SECONDS
    while True:
        status = call("describe-stacks", "--stack-name", stack, "--query", "Stacks[0].StackStatus")
        settled = not status.endswith("_IN_PROGRESS") or status == "UPDATE_COMPLETE_CLEANUP_IN_PROGRESS"
        if settled or clock() > deadline:
            break
        sleep(10)
    body = call("get-template", "--stack-name", stack, "--template-stage", "Original",
                "--query", "TemplateBody")
    body = json.loads(body) if isinstance(body, str) else body
    if not isinstance(body, dict):
        raise TypeError("the live template is not an object")
    return body


def comparable(template):
    """CloudFormation returns "?" for characters outside ASCII: treat them all alike."""
    text = json.dumps(template, sort_keys=True, ensure_ascii=False)
    return json.loads(re.sub(r"(?:[^\x00-\x7f]|\?)+", "?", text))


def name(value):
    text = value if isinstance(value, str) else ""
    return re.sub(r"[^A-Za-z0-9_:*.-]", "", text)[:60] or "unnamed"


def listed(values, most=4):
    values = sorted(set(values))
    more = f" and {len(values) - most} more" if len(values) > most else ""
    return ", ".join(values[:most]) + more


def as_list(value):
    return value if isinstance(value, list) else [] if value is None else [value]


def stages(template):
    found = {}
    for resource in template.get("Resources", {}).values():
        if resource.get("Type") == "AWS::CodePipeline::Pipeline":
            for stage in resource["Properties"]["Stages"]:
                found[stage["Name"]] = stage
    return found


def approvals(template):
    return {
        (stage_name, action["Name"]): action.get("RunOrder", 1)
        for stage_name, stage in stages(template).items()
        for action in stage["Actions"]
        if action["ActionTypeId"]["Category"] == "Approval"
    }


def unguarded(template):
    """(stage, action) of every action that does not wait for the approval in its own stage."""
    asked = approvals(template)
    return {
        (stage_name, action["Name"])
        for stage_name, stage in stages(template).items()
        for order in [min([o for (s, _), o in asked.items() if s == stage_name], default=0)]
        for action in stage["Actions"]
        if action["ActionTypeId"]["Category"] != "Approval" and action.get("RunOrder", 1) <= order
    }


def rules(template):
    return {
        n: [s.get(k) for k in ("BeforeEntry", "OnSuccess", "OnFailure")] for n, s in stages(template).items()
    }


def permissions(resource):
    """{statement as text: its actions}, plus attached policies, of one IAM resource."""
    props = resource.get("Properties", {})
    documents = [props.get("PolicyDocument"), *(p.get("PolicyDocument") for p in as_list(props.get("Policies")))]
    found = {}
    for document in documents:
        for statement in as_list((document or {}).get("Statement")):
            if statement.get("Effect") == "Allow":
                actions = as_list(statement.get("Action")) or ["NotAction"]
                for action in actions:
                    key = json.dumps([action, {k: v for k, v in statement.items() if k != "Action"}], sort_keys=True)
                    found[key] = name(action)
    for arn in as_list(props.get("ManagedPolicyArns")):
        found[json.dumps(arn, sort_keys=True)] = "a managed policy"
    return found


def summary(live, new):
    """One line for the approver, worst first. None when nothing changes."""
    live, new = comparable(live), comparable(new)
    if live == new:
        return None
    old_resources, resources = live.get("Resources", {}), new.get("Resources", {})
    parts = []

    removed = [name(action) for _, action in approvals(live).keys() - approvals(new).keys()]
    if removed:
        parts.append(f"REMOVES APPROVAL {listed(removed)}")
    loose = [name(action) for _, action in unguarded(new) - unguarded(live)]
    if loose:
        parts.append(f"RUNS BEFORE APPROVAL: {listed(loose)}")
    if any(rules(live).get(n, [None] * 3) != r for n, r in rules(new).items()):
        parts.append("changes when stages run or are skipped")

    granted, trust = [], 0
    for logical_id, resource in resources.items():
        if not str(resource.get("Type", "")).startswith("AWS::IAM::"):
            continue
        before = old_resources.get(logical_id, {})
        had = permissions(before)
        granted += [action for key, action in permissions(resource).items() if key not in had]
        trust += before.get("Properties", {}).get("AssumeRolePolicyDocument") != resource.get(
            "Properties", {}
        ).get("AssumeRolePolicyDocument")
    if granted:
        parts.append(f"new permissions: {listed(granted)}")
    if trust:
        parts.append(f"{trust} new or changed role trust{'s' if trust > 1 else ''}")

    steps = [
        name(str(r.get("Properties", {}).get("Description", "")).rsplit("/", 1)[-1])
        for logical_id, r in resources.items()
        if r.get("Type") == "AWS::CodeBuild::Project"
        and logical_id in old_resources
        and r.get("Properties", {}).get("Source") != old_resources[logical_id].get("Properties", {}).get("Source")
    ]
    if steps:
        parts.append(f"changes the commands of {listed(steps)}")

    added, gone = resources.keys() - old_resources.keys(), old_resources.keys() - resources.keys()
    changed = [k for k in resources.keys() & old_resources.keys() if resources[k] != old_resources[k]]
    parts.append(f"resources: {len(added)} added, {len(changed)} changed, {len(gone)} removed")
    return ("Pipeline: " + "; ".join(parts))[:LIMIT]


def main(template_path, stack, changed_path, summary_path, call=aws):
    try:
        with open(template_path, encoding="utf-8") as f:
            text = summary(live_template(stack, call), json.load(f))
    except Exception as e:  # noqa: BLE001 (unsure is a change: ask, never update or skip silently)
        print(f"cannot compare: {type(e).__name__}: {e}")
        text = UNREADABLE
    with open(changed_path, "w", encoding="utf-8") as f:
        f.write("yes" if text else "no")
    with open(summary_path, "w", encoding="utf-8") as f:
        f.write(text or "")
    print(text or "The pipeline stays as it is.")


if __name__ == "__main__":
    main(*sys.argv[1:])
