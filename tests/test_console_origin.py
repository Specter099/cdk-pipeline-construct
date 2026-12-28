"""Requests that skip CloudFront: ignored, logged or refused, by ``origin_check``."""

import json
import logging

import pytest
from pipeline_console_api import approve, handler, origin
from test_console_api import CLAIMS
from test_console_stack import synth

from console.settings import Settings

SECRET = "s" * 48


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("ORIGIN_SECRET_ARN", "arn")
    monkeypatch.setattr(origin, "_secret", SECRET)


def call(headers, monkeypatch, mode):
    if mode:
        monkeypatch.setenv("ORIGIN_CHECK", mode)
    else:
        monkeypatch.delenv("ORIGIN_CHECK", raising=False)
    inner = origin.through_cloudfront_only(lambda event, context: {"statusCode": 200})
    return inner({"headers": headers, "routeKey": "GET /api/overview"}, None)["statusCode"]


@pytest.mark.parametrize("mode", ["", "log", "enforce"])
def test_requests_through_cloudfront_are_answered_and_not_logged(mode, monkeypatch, caplog):
    assert call({origin.HEADER: SECRET}, monkeypatch, mode) == 200
    assert not caplog.records


@pytest.mark.parametrize("headers", [None, {}, {origin.HEADER: ""}, {origin.HEADER: "wrong"}, {origin.HEADER: "é"}])
def test_other_requests_are_logged_then_refused(headers, monkeypatch, caplog):
    assert call(headers, monkeypatch, "") == 200
    assert not caplog.records
    assert call(headers, monkeypatch, "log") == 200
    assert call(headers, monkeypatch, "enforce") == 403
    assert [r.levelno for r in caplog.records] == [logging.WARNING] * 2
    assert "wrong" not in caplog.text and SECRET not in caplog.text


def test_an_unreadable_secret_never_lets_a_request_in_when_enforcing(monkeypatch):
    def broken():
        raise RuntimeError("no secret")

    monkeypatch.setattr(origin, "_origin_secret", broken)
    assert call({origin.HEADER: SECRET}, monkeypatch, "log") == 200
    assert call({origin.HEADER: SECRET}, monkeypatch, "enforce") == 503


@pytest.mark.parametrize("function", [handler.handler, approve.handler])
def test_both_functions_refuse_before_doing_anything(function, monkeypatch):
    monkeypatch.setenv("ORIGIN_CHECK", "enforce")
    event = {"headers": {}, "requestContext": {"authorizer": {"jwt": {"claims": CLAIMS}}}}
    answer = function(event, None)  # would fail without its other settings if it went further
    assert answer["statusCode"] == 403
    assert "own address" in json.loads(answer["body"])["error"]


def test_off_adds_nothing():
    t = synth(approvable_pipelines=("*",))
    t.resource_count_is("AWS::SecretsManager::Secret", 0)
    assert "ORIGIN_CHECK" not in json.dumps(t.to_json())


@pytest.mark.parametrize("mode", ["log", "enforce"])
def test_cloudfront_sends_the_secret_and_both_functions_check_it(mode):
    t = synth(approvable_pipelines=("*",), origin_check=mode)
    (secret,) = t.find_resources("AWS::SecretsManager::Secret")
    (dist,) = t.find_resources("AWS::CloudFront::Distribution").values()
    headers = [o.get("OriginCustomHeaders") for o in dist["Properties"]["DistributionConfig"]["Origins"]]
    ((header,),) = [h for h in headers if h]  # the API only, never the bucket
    assert header["HeaderName"].lower() == origin.HEADER
    assert "{{resolve:secretsmanager:" in json.dumps(header["HeaderValue"])
    assert secret in json.dumps(header["HeaderValue"])

    checking = [
        key
        for key, f in t.find_resources("AWS::Lambda::Function").items()
        if f["Properties"].get("Environment", {}).get("Variables", {}).get("ORIGIN_CHECK") == mode
    ]
    readers = [
        key
        for key, policy in t.find_resources("AWS::IAM::Policy").items()
        for st in policy["Properties"]["PolicyDocument"]["Statement"]
        if st["Action"] == "secretsmanager:GetSecretValue" and st["Resource"] == {"Ref": secret}
    ]
    assert sorted(k[:4] for k in checking) == sorted(k[:4] for k in readers) == ["Appr", "Read"]


def test_a_misspelled_mode_is_refused():
    with pytest.raises(ValueError, match="origin_check"):
        Settings(account="0" * 12, region="us-east-1", user_pool_id="us-east-1_x", auth_domain="a", origin_check="on")
