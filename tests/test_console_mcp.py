"""The pipeline console's MCP server (console/claude_mcp): what Claude sees, and what it may do."""

import json
import re
import sys
from pathlib import Path

import pytest
from aws_cdk.assertions import Annotations, Match, Template

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "console" / "lambda"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import console_fixtures as fx
from mcp_gateway.loader import load_server
from mcp_gateway.local import local_environment
from mcp_gateway_cdk.build import build_functions
from pipeline_console_api import handler
from starlette.testclient import TestClient

from console.claude_mcp import app as mcp_app
from console.settings import Settings
from console.stack import READ_ACTIONS

SERVER = ROOT / "console" / "claude_mcp" / "servers" / "pipeline-console"
CONFIG = Settings(
    account="000000000000", region="us-east-1", user_pool_id="us-east-1_XXXXXXXXX",
    auth_domain="auth.example.com", domain_name="pipelines.example.com",
    hosted_zone_name="example.com", hosted_zone_id="Z123", mcp_domain_name="pipelines-mcp.example.com",
)


@pytest.fixture
def pipelines(monkeypatch):
    client = fx.FakeCodePipeline(names=("demo-pipeline", "broken-pipeline"), broken=("broken-pipeline",))
    monkeypatch.setattr(handler, "_client", client)
    return client


@pytest.fixture
def post(monkeypatch, pipelines):
    """JSON-RPC over HTTP to the real app, as Claude sends it (sign-in off, as in `make run`)."""
    for key, value in local_environment("pipeline-console", 8000).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("CONSOLE_URL", "https://pipelines.example.com")
    server = load_server(SERVER / "server.py", module_name="pipeline_console_mcp_under_test")

    def send(method, params=None):
        response = client.post(
            "/pipeline-console/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
            headers={"accept": "application/json, text/event-stream", "mcp-protocol-version": "2025-06-18"},
        )
        assert response.status_code == 200, response.text
        assert fx.TOKEN not in response.text
        return response.json()["result"]

    with TestClient(server.asgi_app(), base_url="http://127.0.0.1:8000") as client:
        yield send


def call(post, tool, **arguments):
    result = post("tools/call", {"name": tool, "arguments": arguments})
    text = result["content"][0]["text"]
    return text if result["isError"] else json.loads(text)


def test_the_tools_only_read(post):
    assert [t["name"] for t in post("tools/list")["tools"]] == ["get_pipeline", "list_pipelines"]


def test_the_list_says_what_waits_and_where_a_person_can_decide(post):
    broken, demo = call(post, "list_pipelines")["pipelines"]
    assert demo["status"] == "waiting"
    assert demo["console_url"] == "https://pipelines.example.com/#pipeline/demo-pipeline"
    (waiting,) = demo["waiting"]
    assert (waiting["commit"]["pr"], waiting["newest"]["pr"], waiting["is_rollback"]) == (12, 13, False)
    # one unreadable pipeline neither hides the others nor looks healthy
    assert broken["status"] == "unknown"
    assert "not known" in broken["error"]


def test_one_pipeline_is_the_view_the_page_shows(post, pipelines):
    seen = call(post, "get_pipeline", name="demo-pipeline", history=1)
    page = handler.pipeline_view(pipelines, "demo-pipeline")
    assert seen["waiting"] == json.loads(json.dumps(page["waiting"]))
    assert seen["stages"] == json.loads(json.dumps(page["stages"]))
    assert len(page["history"]) == 2
    assert len(seen["history"]) == 1


def test_an_unknown_name_and_a_failed_read_are_errors(post, monkeypatch):
    assert "no such pipeline" in call(post, "get_pipeline", name="nope")
    assert "Could not read" in call(post, "get_pipeline", name="broken-pipeline")
    assert "validation error" in call(post, "get_pipeline", name="../overview").lower()


@pytest.fixture(scope="module")
def assets(tmp_path_factory):
    out = tmp_path_factory.mktemp("assets")
    (out / "layer").mkdir()
    (out / "layer" / "placeholder.txt").write_text("the real layer needs a download")
    build_functions(out, mcp_app.SERVERS)
    mcp_app.add_read_api(out)
    return out


def test_the_function_carries_the_read_api_and_not_the_approving_one(assets):
    function = assets / "functions" / "pipeline-console"
    files = {str(p.relative_to(function)) for p in function.rglob("*") if p.is_file()}
    assert files == {
        "run.sh", "server.py", "server.toml",
        *(f"pipeline_console_api/{n}.py" for n in ("__init__", "devices", "handler", "model", "origin", "readings", "store")),
    }


@pytest.fixture(scope="module")
def stacks(assets):
    app = mcp_app.mcp_app(CONFIG, assets)
    return {name: app.node.find_child(f"pipeline-mcp-{name}") for name in ("auth", "gateway")}


def test_the_role_can_read_pipelines_and_nothing_else(stacks):
    policies = Template.from_stack(stacks["gateway"]).find_resources("AWS::IAM::Policy")
    actions = {
        action
        for policy in policies.values()
        for statement in policy["Properties"]["PolicyDocument"]["Statement"]
        for action in ([statement["Action"]] if isinstance(statement["Action"], str) else statement["Action"])
    }
    assert {a for a in actions if a.startswith("codepipeline:")} == {"codepipeline:ListPipelines", *READ_ACTIONS}
    assert {a.split(":")[0] for a in actions} == {"codepipeline", "logs", "xray"}


def test_only_the_group_may_use_it_and_the_function_knows_the_page(stacks):
    Template.from_stack(stacks["auth"]).has_resource_properties(
        "AWS::Cognito::UserPoolGroup", {"GroupName": "pipeline-console"}
    )
    Template.from_stack(stacks["gateway"]).has_resource_properties(
        "AWS::Lambda::Function",
        {"Environment": {"Variables": Match.object_like({
            "MCP_ALLOWED_GROUPS": "pipeline-console",
            "MCP_RESOURCE_URL": "https://pipelines-mcp.example.com/pipeline-console/mcp",
            "CONSOLE_URL": "https://pipelines.example.com",
        })}},
    )


def test_no_security_finding_is_left_open(stacks):
    for stack in stacks.values():
        found = Annotations.from_stack(stack).find_error("*", Match.string_like_regexp("AwsSolutions-.*"))
        assert [f.entry.data for f in found] == []


def test_the_gateway_is_imported_from_main_everywhere():
    """Pinned to a commit, updates to the gateway would stop arriving."""
    source = r"git\+https://github\.com/Specter099/serverless-mcp-gateway@(\S+?)\"?$"
    for path in ("requirements-dev.txt", "console/claude_mcp/deploy.sh"):
        assert re.findall(source, (ROOT / path).read_text(), re.MULTILINE) == ["main"], path


def test_without_an_mcp_domain_there_is_nothing_to_deploy():
    import dataclasses

    with pytest.raises(ValueError, match="mcp_domain_name"):
        mcp_app.gateway_config(dataclasses.replace(CONFIG, mcp_domain_name=""))
