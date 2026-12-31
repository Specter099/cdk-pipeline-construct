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


def test_the_read_function_gets_a_whole_vcpu(tpl):
    tpl.has_resource_properties(
        "AWS::Lambda::Function", {"Handler": "pipeline_console_api.handler.handler", "MemorySize": 1769}
    )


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


def test_a_browser_stays_signed_in_for_a_day_but_its_access_token_is_short():
    def validity(**changes):
        (client,) = synth(**changes).find_resources("AWS::Cognito::UserPoolClient").values()
        p = client["Properties"]
        assert p["TokenValidityUnits"] == {"AccessToken": "minutes", "IdToken": "minutes", "RefreshToken": "minutes"}
        return p["AccessTokenValidity"], p["RefreshTokenValidity"]

    assert validity() == (15, 24 * 60)
    assert validity(sign_in_hours=8) == (15, 8 * 60)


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


# --- approving -------------------------------------------------------------------------------

APPROVING = {"approvable_pipelines": ("demo-pipeline",)}


@pytest.fixture(scope="module")
def approving() -> Template:
    return synth(**APPROVING)


def _statements(t: Template, prefix: str) -> list[dict]:
    return [
        st
        for key, policy in t.find_resources("AWS::IAM::Policy").items()
        if key.startswith(prefix)
        for st in policy["Properties"]["PolicyDocument"]["Statement"]
    ]


def test_without_approvable_pipelines_nothing_can_approve(tpl):
    tpl.resource_count_is("AWS::DynamoDB::Table", 0)
    tpl.resource_count_is("AWS::Lambda::Function", 2)  # the read API and the file upload
    assert "PutApprovalResult" not in json.dumps(tpl.to_json())


def test_only_the_approver_role_may_answer_and_only_listed_pipelines(approving):
    holders = [
        key
        for key, policy in approving.find_resources("AWS::IAM::Policy").items()
        if "PutApprovalResult" in json.dumps(policy)
    ]
    assert len(holders) == 1 and holders[0].startswith("ApproverDefaultPolicy")
    (statement,) = _statements(approving, "ApproverDefaultPolicy")
    assert statement["Action"] == "codepipeline:PutApprovalResult"
    assert "demo-pipeline/*/*" in json.dumps(statement["Resource"])
    # the read API still only reads
    actions = {a for st in _statements(approving, "ReadServiceRole") for a in _as_list(st["Action"])}
    assert all(a.startswith(("codepipeline:Get", "codepipeline:List")) for a in actions)


def test_a_star_lets_the_approver_answer_every_pipeline_including_later_ones():
    t = synth(approvable_pipelines=("*",))
    (statement,) = _statements(t, "ApproverDefaultPolicy")
    assert statement["Action"] == "codepipeline:PutApprovalResult"
    assert ":*/*/*" in json.dumps(statement["Resource"])
    text = json.dumps(t.to_json())
    assert '"APPROVABLE_PIPELINES": "*"' in text
    t.resource_count_is("AWS::DynamoDB::Table", 1)


def test_the_approve_function_checks_assumes_and_records_but_cannot_decide_itself(approving):
    actions = {a for st in _statements(approving, "ApproveServiceRole") for a in _as_list(st["Action"])}
    assert actions == {
        "codepipeline:GetPipeline",
        "codepipeline:GetPipelineExecution",
        "codepipeline:GetPipelineState",
        "codepipeline:ListPipelineExecutions",
        "dynamodb:PutItem",
        "sts:AssumeRole",
        "sts:SetSourceIdentity",
    }


def test_the_approver_role_trusts_only_the_approve_function_and_takes_a_source_identity(approving):
    (role,) = [
        r for k, r in approving.find_resources("AWS::IAM::Role").items() if k.startswith("Approver")
    ]
    statements = role["Properties"]["AssumeRolePolicyDocument"]["Statement"]
    assert {s["Action"] for s in statements} == {"sts:AssumeRole", "sts:SetSourceIdentity"}
    for s in statements:
        assert s["Principal"]["AWS"]["Fn::GetAtt"][0].startswith("ApproveServiceRole")


def test_the_audit_table_keeps_its_history(approving):
    approving.has_resource_properties(
        "AWS::DynamoDB::Table",
        {"PointInTimeRecoverySpecification": {"PointInTimeRecoveryEnabled": True}},
    )
    approving.has_resource("AWS::DynamoDB::Table", {"DeletionPolicy": "Retain"})


def test_approving_is_one_post_route_behind_the_token(approving):
    routes = approving.find_resources("AWS::ApiGatewayV2::Route").values()
    keys = sorted(r["Properties"]["RouteKey"] for r in routes)
    assert keys == ["GET /api/overview", "GET /api/pipelines/{name}", "POST /api/approve"]
    assert all(r["Properties"]["AuthorizationType"] == "JWT" for r in routes)


def _api_behavior(t: Template) -> dict:
    (dist,) = t.find_resources("AWS::CloudFront::Distribution").values()
    behaviors = dist["Properties"]["DistributionConfig"]["CacheBehaviors"]
    (api,) = [b for b in behaviors if b["PathPattern"] == "/api/*"]
    return api


def test_cloudfront_requires_tls_1_3():
    (dist,) = synth(**DOMAIN).find_resources("AWS::CloudFront::Distribution").values()
    cert = dist["Properties"]["DistributionConfig"]["ViewerCertificate"]
    assert cert["MinimumProtocolVersion"] == "TLSv1.3_2025"


def test_cloudfront_lets_the_approve_post_through(approving):
    # regression: the default GET/HEAD made CloudFront answer POST /api/approve with a 403
    assert "POST" in _api_behavior(approving)["AllowedMethods"]


def test_read_only_console_allows_only_get_and_head(tpl):
    assert sorted(_api_behavior(tpl).get("AllowedMethods", ["GET", "HEAD"])) == ["GET", "HEAD"]


def test_approval_emails_link_to_the_console_and_never_carry_a_token():
    t = synth(notification_emails=("me@example.com",))
    (rule,) = t.find_resources("AWS::Events::Rule").values()
    pattern = rule["Properties"]["EventPattern"]
    assert pattern["detail"] == {"state": ["STARTED"], "type": {"category": ["Approval"]}}
    template = json.dumps(rule["Properties"]["Targets"][0]["InputTransformer"])
    assert "#pipeline/<detail-pipeline>" in template and "token" not in template.lower()
    t.resource_count_is("AWS::SNS::Subscription", 1)
