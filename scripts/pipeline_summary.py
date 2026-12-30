"""What from-cloudshell.sh shows before it asks: the stack, its size, and the pipeline's order of steps.

pipeline_summary.py stack CDK_OUT ACCOUNT REGION   the name of the only stack, which must be in that place
pipeline_summary.py show  CDK_OUT                  a summary for a small screen

Standard library only: it runs with the shell's own python3 (3.9), outside the repository's environment.
"""

import collections
import json
import re
import sys
from pathlib import Path

#: Stages that check and prepare. Every other stage changes something, whatever its name.
BEFORE_APPROVAL = {"Source", "Build", "Gates", "Assets"}


def only_stack(out: Path) -> tuple:
    artifacts = json.loads((out / "manifest.json").read_text())["artifacts"]
    stacks = [(key, a) for key, a in artifacts.items() if a["type"] == "aws:cloudformation:stack"]
    nested = [key for key, a in artifacts.items() if a["type"] == "cdk:cloud-assembly"]
    if len(stacks) != 1 or nested:
        raise SystemExit(f"Stopped: expected one stack, found {len(stacks) + len(nested)}")
    return stacks[0]


def name_of(out: Path, account: str, region: str) -> str:
    key, stack = only_stack(out)
    if stack["environment"] != f"aws://{account}/{region}":
        raise SystemExit("Stopped: the stack is for another account or region than this shell")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]*", key) or stack["properties"].get("stackName", key) != key:
        raise SystemExit("Stopped: the stack's name is not a plain name")
    return key


def unapproved(stages: list) -> list:
    """Actions that change something before a person has approved, in the same stage or in a stage
    right before it that holds only the approval."""
    found, before = [], False
    for stage in stages:
        approvals = [a["RunOrder"] for a in stage["Actions"] if a["ActionTypeId"]["Category"] == "Approval"]
        rest = [a for a in stage["Actions"] if a["ActionTypeId"]["Category"] != "Approval"]
        if stage["Name"] not in BEFORE_APPROVAL and not before:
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
        if loose:
            lines.append("WARNING: runs without your approval: " + ", ".join(loose))
        elif any(stage["Name"] not in BEFORE_APPROVAL for stage in pipeline["Stages"]):
            lines.append("Every deploy and pipeline update waits for your approval.")
        else:
            lines.append("It only checks: no stage deploys or updates anything.")
    if kinds["CloudFormation::Stack"]:
        lines.append("WARNING: it contains nested stacks, which this summary does not look into.")
    return ["".join(c if c.isprintable() else "?" for c in line) for line in lines]


if __name__ == "__main__":
    command, out, *rest = sys.argv[1:]
    if command == "stack":
        print(name_of(Path(out), *rest))
    else:  # the file that the CDK CLI deploys, by the same manifest
        file = only_stack(Path(out))[1]["properties"]["templateFile"]
        print("\n".join(show(json.loads((Path(out) / file).read_text()))))
