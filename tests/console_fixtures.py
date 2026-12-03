"""The first pilot's mis-approval, replayed with made-up ids: an old commit waits at the approval
while the newer one is queued behind it."""

import json
from datetime import UTC, datetime, timedelta

OLD, NEW = "a" * 40, "b" * 40
TOKEN = "approval-token-that-must-never-leave"
T0 = datetime(2026, 12, 3, 14, 25, tzinfo=UTC)


def at(minutes: int) -> datetime:
    return T0 + timedelta(minutes=minutes)


def execution(eid: str, sha: str, message: str, started: int, status="InProgress", restart=False):
    return {
        "pipelineExecutionId": eid,
        "status": status,
        "startTime": at(started),
        "sourceRevisions": [
            {
                "revisionId": sha,
                "revisionSummary": json.dumps({"ProviderType": "GitHub", "CommitMessage": message}),
            }
        ],
        "trigger": {
            "triggerType": "StartPipelineExecution" if restart else "WebhookV2",
            "triggerDetail": "role/cdk-x-cfn-exec-role-x" if restart else "{}",
        },
    }


def definition(name="demo-pipeline", timeout=2880):
    def action(a, category, order=1, **extra):
        return {"name": a, "actionTypeId": {"category": category}, "runOrder": order, **extra}

    approval = action("Approve-Deploy", "Approval")
    if timeout:
        approval["timeoutInMinutes"] = timeout
    return {
        "name": name,
        "executionMode": "SUPERSEDED",
        "stages": [
            {
                "name": "Source",
                "actions": [
                    action("src", "Source", configuration={"FullRepositoryId": "owner/demo"})
                ],
            },
            {"name": "Deploy", "actions": [approval, action("Deploy-site", "Build", 2)]},
        ],
    }


EXECUTIONS = [
    execution("restart", NEW, "ci: cutover (#13)", 26, restart=True),
    execution("push", NEW, "ci: cutover (#13)", 23, status="Superseded"),
    execution("old", OLD, "chore: bump construct (#12)\n\nbody", 0),
]


def state(waiting="old", closed=False):
    deploy = {
        "stageName": "Deploy",
        "latestExecution": {"pipelineExecutionId": waiting, "status": "InProgress"},
        "inboundExecutions": [{"pipelineExecutionId": "restart", "status": "InProgress"}],
        "inboundTransitionState": {"enabled": not closed, "disabledReason": "held"},
        "actionStates": [
            {
                "actionName": "Approve-Deploy",
                "latestExecution": {
                    "status": "InProgress",
                    "token": TOKEN,
                    "lastStatusChange": at(26),
                },
            }
        ],
    }
    return {"stageStates": [{"stageName": "Source", "actionStates": []}, deploy]}


ACTIONS = [
    {
        "pipelineExecutionId": "old",
        "stageName": "Deploy",
        "actionName": "Deploy-site",
        "status": "Succeeded",
        "lastUpdateTime": at(-60),
    }
]


class FakeCodePipeline:
    def __init__(self, names=("demo-pipeline",), broken=()):
        self.names, self.broken, self.calls = list(names), set(broken), []

    def __getattr__(self, item):  # anything but the reads below does not exist
        raise AssertionError(f"unexpected CodePipeline call: {item}")

    def list_pipelines(self, **kwargs):
        self.calls.append("list_pipelines")
        return {"pipelines": [{"name": n} for n in self.names]}

    def get_pipeline(self, name):
        if name in self.broken:
            raise RuntimeError("ThrottlingException")
        return {"pipeline": definition(name)}

    def get_pipeline_state(self, name):
        return state()

    def list_pipeline_executions(self, pipelineName, maxResults):
        return {"pipelineExecutionSummaries": EXECUTIONS}

    def list_action_executions(self, pipelineName, maxResults):
        return {"actionExecutionDetails": ACTIONS}

    def get_pipeline_execution(self, pipelineName, pipelineExecutionId):
        raise AssertionError("every execution in the fixture is listed")
