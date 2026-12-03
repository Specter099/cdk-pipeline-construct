"""Infrastructure guards for the pipeline console."""

import json

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template

from console.stack import PipelineConsoleStack

ACCOUNT = "0" * 12
ENV = cdk.Environment(account=ACCOUNT, region="us-east-1")


def synth(**kwargs) -> Template:
    app = cdk.App()
    stack = PipelineConsoleStack(
        app,
        "Console",
        user_pool_id="us-east-1_TestPool",
        auth_domain="auth.example.com",
        env=ENV,
        **kwargs,
    )
    return Template.from_stack(stack)


@pytest.fixture(scope="module")
def tpl() -> Template:
    return synth()


def _read_role_statements(t: Template) -> list[dict]:
    return [
        st
        for key, policy in t.find_resources("AWS::IAM::Policy").items()
        if key.startswith("ReadServiceRole")
        for st in policy["Properties"]["PolicyDocument"]["Statement"]
    ]


def _as_list(value):
    return value if isinstance(value, list) else [value]


def test_the_api_can_only_read(tpl):
    actions = {a for st in _read_role_statements(tpl) for a in _as_list(st["Action"])}
    assert actions
    assert all(a.startswith(("codepipeline:Get", "codepipeline:List")) for a in actions)
    assert "PutApprovalResult" not in json.dumps(tpl.to_json())


def test_every_route_needs_a_token(tpl):
    routes = tpl.find_resources("AWS::ApiGatewayV2::Route").values()
    assert len(routes) == 2
    for route in routes:
        assert route["Properties"]["AuthorizationType"] == "JWT"
        assert route["Properties"]["RouteKey"].startswith("GET ")


def test_the_shared_pool_is_never_modified(tpl):
    tpl.resource_count_is("AWS::Cognito::UserPool", 0)
    tpl.resource_count_is("AWS::Cognito::UserPoolClient", 1)
    tpl.resource_count_is("AWS::Cognito::UserPoolGroup", 1)
    tpl.has_resource_properties(
        "AWS::Cognito::UserPoolClient",
        {"GenerateSecret": False, "AllowedOAuthFlows": ["code"], "AccessTokenValidity": 15},
    )


def test_the_client_allows_passkey_sign_in(tpl):
    (client,) = tpl.find_resources("AWS::Cognito::UserPoolClient").values()
    assert "ALLOW_USER_AUTH" in client["Properties"]["ExplicitAuthFlows"]


def test_the_bucket_is_private_and_named_by_the_house_rule(tpl):
    tpl.has_resource_properties(
        "AWS::S3::Bucket",
        {
            "BucketNamePrefix": "pipeline-console-web",
            "BucketNamespace": "account-regional",
            "PublicAccessBlockConfiguration": {
                "BlockPublicAcls": True,
                "BlockPublicPolicy": True,
                "IgnorePublicAcls": True,
                "RestrictPublicBuckets": True,
            },
        },
    )


def test_scripts_only_from_the_site_itself(tpl):
    (policy,) = tpl.find_resources("AWS::CloudFront::ResponseHeadersPolicy").values()
    csp = json.dumps(policy["Properties"])
    assert "script-src 'self';" in csp and "unsafe" not in csp


def test_a_domain_needs_its_zone():
    with pytest.raises(ValueError, match="hosted_zone_name"):
        synth(domain_name="x.example.com")


def test_a_domain_adds_a_certificate_and_records():
    t = synth(domain_name="x.example.com", hosted_zone_name="example.com")
    t.resource_count_is("AWS::CertificateManager::Certificate", 1)
    t.resource_count_is("AWS::Route53::RecordSet", 2)
