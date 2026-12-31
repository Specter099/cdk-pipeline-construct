"""Runs inside ``Judge-release``: could this deploy go out without asking a person?

It compares the templates this run would deploy with the ones CloudFormation has live, and writes
one line: ``clear: ...`` or ``hold: ...``. It only reports: nothing in the pipeline acts on it.

It judges effects, not file names, against a short list of changes a rollback undoes completely:
the files a site serves and the code of a function. Everything else holds, and so does everything
it cannot read. The code of a function is only seen to have changed, not what it does: that is for
whoever merges it.

It runs none of the repo's code. Run as ``python3 -I -c <compare.py and this file>
<assembly> <out> <stacks> <alarms>``, the last two separated by commas.
"""
import json
import re
import subprocess
import sys

import compare

LIMIT = 200
CLEAR, HOLD = "clear", "hold"

SITE, FUNCTION = "Custom::CDKBucketDeployment", "AWS::Lambda::Function"
#: What may change, for each type of resource, and what to call it.
UNDOABLE = {SITE: ({"SourceObjectKeys"}, "site files"), FUNCTION: ({"Code"}, "function code")}
#: Only a version stamp.
IGNORED = {"AWS::CDK::Metadata"}

#: Types that say who may do what.
ACCESS_TYPE = re.compile(r"::IAM::|::Cognito::|::KMS::|::SecretsManager::|Policy$|Permission$|Authorizer$|SecurityGroup")
#: Functions named after sign-in, keys or permissions: their code decides who gets in.
SENSITIVE = re.compile(
    r"auth|sign|log-?in|session|token|passkey|credential|password|permission|access|secret|cert|"
    r"device|allow|approv",
    re.IGNORECASE,
)


def kind(resource):
    return compare.name(resource.get("Type")).removeprefix("AWS::")


def only_new_code(old, new):
    """Whether a function's ``Code`` differs in nothing but which file in the bucket it is."""
    return all(isinstance(c, dict) and set(c) == {"S3Bucket", "S3Key"} for c in (old, new)) and (
        old["S3Bucket"] == new["S3Bucket"]
    )


def judge(live, new):
    """(problems worst first, what changes that is fine) between two templates."""
    live, new = compare.comparable(live), compare.comparable(new)
    before, after = ({
        logical_id: {k: v for k, v in resource.items() if k != "Metadata"}
        for logical_id, resource in template.get("Resources", {}).items()
        if resource.get("Type") not in IGNORED
    } for template in (live, new))

    removed = [kind(before[i]) for i in before.keys() - after.keys()]
    access, other, fine = [], [], set()
    for logical_id, resource in after.items():
        old = before.get(logical_id)
        if old == resource:
            continue
        what = kind(resource)
        sort = access if ACCESS_TYPE.search(str(resource.get("Type"))) else other
        if old is None:
            sort.append(f"new {what}")
            continue
        if old.get("Type") != resource.get("Type"):
            removed.append(kind(old))
            continue
        if any(old.get(k) != resource.get(k) for k in (old.keys() | resource.keys()) - {"Properties"}):
            sort.append(f"{what} settings")
            continue
        was, now = old.get("Properties", {}), resource.get("Properties", {})
        changed = {k for k in was.keys() | now.keys() if was.get(k) != now.get(k)}
        allowed, label = UNDOABLE.get(resource.get("Type"), (set(), ""))
        if changed - allowed:
            sort += [f"{what}.{compare.name(k)}" for k in changed - allowed]
        elif resource["Type"] == FUNCTION and not only_new_code(was.get("Code"), now.get("Code")):
            other.append(f"{what}.Code moved")
        elif resource["Type"] == FUNCTION and SENSITIVE.search(logical_id):
            access.append(f"code of {compare.name(logical_id)}")
        else:
            fine.add(label)
    sections = [
        compare.name(k) for k in live.keys() | new.keys()
        if k not in ("Resources", "Metadata") and live.get(k) != new.get(k)
    ]
    problems = [
        f"{text} {compare.listed(found, 3)}"
        for text, found in (
            ("removes", removed), ("changes access:", access), ("changes", other),
            ("changes the template's", sections),
        )
        if found
    ]
    return problems, fine


def selected(manifest, stacks):
    """{stack name: template file} of what ``cdk deploy <stacks>`` deploys: their dependencies too."""
    artifacts = manifest["artifacts"]
    found, todo = {}, list(stacks)
    while todo:
        artifact = artifacts[todo.pop()]  # not there: unreadable, so it holds
        if artifact["type"] != "aws:cloudformation:stack":
            continue
        properties = artifact["properties"]
        name = properties.get("stackName") or next(k for k, v in artifacts.items() if v is artifact)
        if name not in found:
            found[name] = properties["templateFile"]
            todo += artifact.get("dependencies", [])
    return found


def alarm_states(names):
    out = subprocess.run(  # fixed command, no shell
        ["aws", "cloudwatch", "describe-alarms", "--alarm-types", "MetricAlarm", "--alarm-names", *names,
         "--query", "MetricAlarms[].[AlarmName,StateValue]", "--output", "json"],
        capture_output=True, text=True, check=False,
    )
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip()[-500:])
    return dict(json.loads(out.stdout))


def verdict(assembly, stacks, alarms, call=compare.aws, states=alarm_states):
    with open(f"{assembly}/manifest.json", encoding="utf-8") as f:
        chosen = selected(json.load(f), stacks)
    problems, fine = [], set()
    for stack, file in sorted(chosen.items()):
        with open(f"{assembly}/{file}", encoding="utf-8") as f:
            new = json.load(f)
        found, good = judge(compare.live_template(stack, call), new)
        problems += found
        fine |= good
    now = states(alarms)
    if any(now.get(a) not in ("OK", "INSUFFICIENT_DATA") for a in alarms):
        problems.append("would run without rollback: its alarm is on or missing")
    if problems:
        return f"{HOLD}: " + "; ".join(problems)
    return f"{CLEAR}: " + (f"only {' and '.join(sorted(fine))} change" if fine else "nothing changes in AWS")


def main(assembly, out, stacks, alarms):
    try:
        text = verdict(assembly, stacks.split(","), alarms.split(","))
    except Exception as e:  # noqa: BLE001 (unsure holds)
        print(f"cannot judge: {type(e).__name__}: {e}")
        text = f"{HOLD}: could not compare it with what is live"
    with open(out, "w", encoding="utf-8") as f:
        f.write(text[:LIMIT])


if __name__ == "__main__":
    main(*sys.argv[1:])
