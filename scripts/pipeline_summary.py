"""What from-cloudshell.sh shows before it asks: the stack, its size, and the pipeline's order of steps.

pipeline_summary.py stack CDK_OUT ACCOUNT REGION   the name of the only stack, which must be in that place
pipeline_summary.py show  CDK_OUT STACK            a summary for a small screen

Standard library only: it runs with the shell's own python3 (3.9), outside the repository's environment.
"""

import collections
import json
import re
import sys
from pathlib import Path


def only_stack(out: Path, account: str, region: str) -> str:
    artifacts = json.loads((out / "manifest.json").read_text())["artifacts"]
    stacks = [(key, a) for key, a in artifacts.items() if a["type"] == "aws:cloudformation:stack"]
    nested = [key for key, a in artifacts.items() if a["type"] == "cdk:cloud-assembly"]
    if len(stacks) != 1 or nested:
        raise SystemExit(f"Stopped: expected one stack, found {len(stacks) + len(nested)}")
    key, stack = stacks[0]
    if stack["environment"] != f"aws://{account}/{region}":
        raise SystemExit(f"Stopped: the stack is for {stack['environment']}, not for this account and region")
    name = stack["properties"].get("stackName", key)
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]*", name) or name != key:
        raise SystemExit("Stopped: the stack's name is not a plain name")
    return name


def unapproved(stages: list) -> list:
    """Actions of a Deploy or Update stage that can run before a person has approved in that stage or an
    approval stage right before it."""
    found, before = [], False
    for stage in stages:
        approvals = [a["RunOrder"] for a in stage["Actions"] if a["ActionTypeId"]["Category"] == "Approval"]
        rest = [a for a in stage["Actions"] if a["ActionTypeId"]["Category"] != "Approval"]
        if re.search("deploy|update", stage["Name"], re.IGNORECASE) and not before:
            found += [a["Name"] for a in rest if not approvals or a["RunOrder"] <= min(approvals)]
        before = bool(approvals) and not rest
    return found


def show(template: dict) -> list:
    resources = template["Resources"].values()
    kinds = collections.Counter(r["Type"].split("::", 1)[-1] for r in resources)
    lines = [f"{sum(kinds.values())} resources: " + ", ".join(f"{n} {kind}" for kind, n in kinds.most_common(6))]
    for pipeline in (r["Properties"] for r in resources if r["Type"] == "AWS::CodePipeline::Pipeline"):
        lines += ["", f"Pipeline {pipeline.get('Name', '(no name)')}, step by step:"]
        for stage in pipeline["Stages"]:
            for action in stage["Actions"]:
                action.setdefault("RunOrder", 1)
            steps = collections.defaultdict(list)
            for action in stage["Actions"]:
                approval = action["ActionTypeId"]["Category"] == "Approval"
                steps[action["RunOrder"]].append("YOU APPROVE" if approval else action["Name"])
            order = [names[0] if len(names) == 1 else f"{len(names)} side by side" for _, names in sorted(steps.items())]
            lines.append(f"  {stage['Name']}: " + " > ".join(order))
        loose = unapproved(pipeline["Stages"])
        lines.append("WARNING: runs without your approval: " + ", ".join(loose) if loose
                     else "Every deploy and pipeline update waits for your approval.")
    return ["".join(c if c.isprintable() else "?" for c in line) for line in lines]


if __name__ == "__main__":
    command, out, *rest = sys.argv[1:]
    if command == "stack":
        print(only_stack(Path(out), *rest))
    else:
        print("\n".join(show(json.loads((Path(out) / f"{rest[0]}.template.json").read_text()))))
