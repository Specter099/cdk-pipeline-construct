import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template
from test_pipeline import GATES, POST, build

from specter_pipeline import PipelineToolsStack, tools_role
from specter_pipeline.testing import assert_standard_contract

ACCOUNT = "1" * 12
ENV = cdk.Environment(account=ACCOUNT, region="us-east-1")
START = "codepipeline:StartPipelineExecution"
APPROVE = "codepipeline:PutApprovalResult"
TAG = "aws:ResourceTag/specter:claude-start"


def _template(**kwargs) -> Template:
    return Template.from_stack(PipelineToolsStack(cdk.App(), "T", env=ENV, **kwargs))


def _statements(template: Template) -> dict[str, dict]:
    (policy,) = template.find_resources("AWS::IAM::ManagedPolicy").values()
    statements = policy["Properties"]["PolicyDocument"]["Statement"]
    assert len({s["Sid"] for s in statements}) == len(statements)
    return {s["Sid"]: s for s in statements}


def _actions(statement: dict, key: str = "Action") -> list[str]:
    value = statement[key]
    return [value] if isinstance(value, str) else list(value)


@pytest.fixture(scope="module")
def statements() -> dict[str, dict]:
    return _statements(_template())


def test_approval_is_denied_by_name(statements):
    deny = statements["NeverApproveOrChangePipelines"]
    assert deny["Effect"] == "Deny" and deny["Resource"] == "*" and "Condition" not in deny
    assert APPROVE in _actions(deny)
    # the tag that opens a pipeline to starts is not the role's to set
    assert {"codepipeline:TagResource", "codepipeline:UntagResource"} <= set(_actions(deny))


def test_everything_off_the_list_is_denied(statements):
    deny = statements["NothingElse"]
    assert deny["Effect"] == "Deny" and deny["Resource"] == "*" and "Condition" not in deny
    assert "Action" not in deny
    assert sorted(_actions(deny, "NotAction")) == list(tools_role.ALLOWED_ACTIONS)
    assert APPROVE not in tools_role.ALLOWED_ACTIONS


def test_allows_are_exactly_the_list_and_read_only_but_for_start(statements):
    allowed = [a for s in statements.values() if s["Effect"] == "Allow" for a in _actions(s)]
    assert sorted(allowed) == list(tools_role.ALLOWED_ACTIONS)
    assert not [a for a in allowed if "*" in a]
    reads = ("Get", "List", "Describe", "BatchGet", "Filter")
    writes = [a for a in allowed if not a.split(":")[1].startswith(reads)]
    assert writes == [START]
    assert not set(tools_role.NEVER_ACTIONS) & set(allowed)


def test_start_needs_the_opt_in_tag(statements):
    allow = statements["StartOptedInPipelines"]
    assert _actions(allow) == [START]
    assert allow["Condition"] == {"StringEquals": {TAG: "allow"}}
    deny = statements["NeverStartOtherPipelines"]
    assert deny["Effect"] == "Deny" and _actions(deny) == [START] and deny["Resource"] == "*"
    assert deny["Condition"] == {"StringNotEquals": {TAG: "allow"}}
    # no other statement allows a start
    others = [s for sid, s in statements.items() if sid != "StartOptedInPipelines"]
    assert not [s for s in others if s["Effect"] == "Allow" and START in _actions(s)]


def test_scoped_reads_stay_in_the_account(statements):
    for sid in ("ReadPipelines", "ReadBuilds", "ReadBuildLogs", "ReadStacks", "StartOptedInPipelines"):
        text = str(statements[sid]["Resource"])
        assert ACCOUNT in text and text != "*", sid
    assert "log-group:/aws/codebuild/*" in str(statements["ReadBuildLogs"]["Resource"])
    assert set(_actions(statements["ListAccount"])) == set(tools_role.ACCOUNT_LISTS)


def test_the_policy_is_also_the_boundary():
    template = _template()
    ((policy_id, _),) = template.find_resources("AWS::IAM::ManagedPolicy").items()
    (role,) = template.find_resources("AWS::IAM::Role").values()
    props = role["Properties"]
    assert props["RoleName"] == "claude-pipeline-tools"
    assert props["PermissionsBoundary"] == {"Ref": policy_id}
    assert props["ManagedPolicyArns"] == [{"Ref": policy_id}]
    assert props["MaxSessionDuration"] == 3600
    assert "Policies" not in props
    assert not template.find_resources("AWS::IAM::Policy")


def test_trust_defaults_to_the_account_and_takes_named_principals():
    def principal(template: Template):
        (role,) = template.find_resources("AWS::IAM::Role").values()
        (statement,) = role["Properties"]["AssumeRolePolicyDocument"]["Statement"]
        assert statement["Action"] == "sts:AssumeRole" and statement["Effect"] == "Allow"
        return statement["Principal"]["AWS"]

    assert f":iam::{ACCOUNT}:root" in str(principal(_template()))
    user = f"arn:aws:iam::{ACCOUNT}:user/brian"
    assert principal(_template(trusted_principals=[user])) == user
    assert principal(_template(trusted_principals=user)) == user


@pytest.mark.parametrize(
    "kwargs",
    [
        {"role_name": "has space"},
        {"role_name": ""},
        {"trusted_principals": "arn:aws:iam::111111111111:root,arn:aws:iam::111111111111:user/a"},
        {"trusted_principals": ["*"]},
        {"trusted_principals": ["arn:aws:s3:::bucket"]},
    ],
)
def test_bad_arguments_are_refused(kwargs):
    with pytest.raises(ValueError):
        _template(**kwargs)


def test_stack_outputs_the_role_arn():
    assert "RoleArn" in _template().to_json()["Outputs"]


def _pipeline_tags(template: Template) -> list:
    (pipeline,) = template.find_resources("AWS::CodePipeline::Pipeline").values()
    # every pipeline carries the cost tag (costs.py); only the start tag matters here
    return [t for t in pipeline["Properties"].get("Tags", []) if t["Key"] != "specter:pipeline"]


def test_pipelines_are_closed_to_starts_unless_they_opt_in():
    assert _pipeline_tags(build()) == []
    opted_in = build(claude_can_start=True)
    assert _pipeline_tags(opted_in) == [{"Key": "specter:claude-start", "Value": "allow"}]
    # only the pipeline carries the tag
    tagged = [
        lid
        for lid, res in opted_in.to_json()["Resources"].items()
        if any(
            isinstance(t, dict) and t.get("Key") == "specter:claude-start"
            for t in res.get("Properties", {}).get("Tags", [])
        )
    ]
    assert len(tagged) == 1


def test_opting_in_keeps_the_standard_contract():
    assert_standard_contract(
        build(claude_can_start=True),
        repo="Specter099/demo",
        gates=GATES,
        node_gates=["synth-check", "lint"],
        deploy_stage="Prod",
        post_deploy=[POST],
    )
