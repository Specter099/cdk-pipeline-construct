"""Infrastructure guards for the pipeline console."""

import dataclasses
import json

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template

from console.settings import Settings
from console.stack import PipelineConsoleStack

BASE = Settings(
    account="0" * 12,
    region="us-east-1",
    user_pool_id="us-east-1_TestPool",
    auth_domain="auth.example.com",
)
DOMAIN = {
    "domain_name": "x.example.com",
    "hosted_zone_name": "example.com",
    "hosted_zone_id": "Z0000000000000",
}


def synth(**changes) -> Template:
    config = dataclasses.replace(BASE, **changes)
    app = cdk.App()
    env = cdk.Environment(account=config.account, region=config.region)
    return Template.from_stack(PipelineConsoleStack(app, "Console", config=config, env=env))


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


def test_a_domain_adds_a_certificate_and_records():
    t = synth(**DOMAIN)
    t.resource_count_is("AWS::CertificateManager::Certificate", 1)
    t.resource_count_is("AWS::Route53::RecordSet", 2)


def test_tuning_settings_reach_the_resources():
    t = synth(access_token_minutes=30, throttle_rate=2, log_retention_days=7, cache_seconds=3)
    t.has_resource_properties("AWS::Cognito::UserPoolClient", {"AccessTokenValidity": 30})
    t.has_resource_properties("AWS::Logs::LogGroup", {"RetentionInDays": 7})
    assert '"ThrottlingRateLimit": 2' in json.dumps(t.to_json())
    assert '"CACHE_SECONDS": "3"' in json.dumps(t.to_json())
