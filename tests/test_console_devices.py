"""The console with ``sign_in = false``: an approved device certificate is the only way in."""

import base64
import json

import pytest
import test_console_approve as approving
from pipeline_console_api import approve, devices, handler, origin
from test_console_client_certs import LOST, MAC, PEM, PHONE, behaviors
from test_console_page import (
    card,  # noqa: F401  (a fixture)
    four_merges,
)
from test_console_stack import DOMAIN, synth

from console.settings import Settings

SECRET = "s" * 48


def as_cloudfront_sends_it(sha256):
    return base64.urlsafe_b64encode(bytes.fromhex(sha256)).decode()


@pytest.fixture
def no_sign_in(monkeypatch):
    # neither CLIENT_ID nor a group is set: nothing may fall back to the sign-in
    monkeypatch.setenv("SIGN_IN", "off")
    monkeypatch.setenv("APPROVED_DEVICES", f"{MAC},{PHONE}")
    monkeypatch.setenv("ORIGIN_CHECK", "enforce")
    monkeypatch.setenv("ORIGIN_SECRET_ARN", "arn")
    monkeypatch.setenv("CACHE_SECONDS", "0")
    monkeypatch.setattr(origin, "_secret", SECRET)
    for name, value in {
        "APPROVABLE_PIPELINES": "demo-pipeline", "APPROVER_ROLE_ARN": "arn", "AUDIT_TABLE": "audit",
        "ORIGIN": approving.ORIGIN, "FRESH_SIGN_IN_SECONDS": "600",
    }.items():
        monkeypatch.setenv(name, value)


def headers(sha256=MAC, present="1", secret=SECRET, **more):
    return {
        origin.HEADER: secret,
        "cloudfront-viewer-cert-present": present,
        "cloudfront-viewer-cert-sha256": as_cloudfront_sends_it(sha256) if sha256 else "",
        "origin": approving.ORIGIN,
        "content-type": "application/json",
        **more,
    }


def decide(sent):
    approver, audit = approving.Approver(), approving.Audit()
    clients = {
        "codepipeline": approving.Pipelines(), "sts": approving.Sts(), "dynamodb": audit,
        "approver": lambda credentials: approver,
    }
    event = {"headers": sent, "body": json.dumps(approving.request()), "requestContext": {}}
    answer = approve.handler(event, None, clients=clients)
    return answer["statusCode"], approver.decisions, audit.items


@pytest.mark.parametrize("sha256", [MAC, PHONE])
def test_an_approved_device_decides_without_a_sign_in_and_is_named(no_sign_in, sha256):
    status, (decision,), items = decide(headers(sha256))
    assert status == 200
    who = f"device-{sha256[:12]}"
    assert decision["result"]["summary"].startswith(f"via pipeline-console by {who} for ")
    assert {i["user"] for i in items} == {who}


STRANGERS = {
    "another device": headers(LOST),
    "no certificate": headers(present="0"),
    "present is not CloudFront's word": headers(present="1,0"),
    "no fingerprint": headers(None),
    "two fingerprints": headers(**{"cloudfront-viewer-cert-sha256": f"{MAC},{PHONE}"}),
    "skips CloudFront with typed headers": headers(secret="guess"),
    "a sign-in token only": {origin.HEADER: SECRET, "authorization": "Bearer x"},
}


@pytest.mark.parametrize("who", STRANGERS)
def test_everyone_else_is_refused_and_nothing_is_read_or_recorded(no_sign_in, who):
    assert decide(STRANGERS[who]) == (403, [], [])
    event = {"headers": STRANGERS[who], "rawPath": "/api/overview"}
    assert handler.handler(event, None, client=object())["statusCode"] == 403


def test_another_site_cannot_use_the_devices_certificate(no_sign_in):
    status, decisions, _ = decide(headers(origin="https://evil.example.com"))
    assert (status, decisions) == (403, [])


@pytest.mark.parametrize("mode", ["", "log"])
def test_the_device_headers_count_only_while_cloudfront_is_enforced(no_sign_in, monkeypatch, mode):
    event = {"headers": headers()}
    assert devices.device(event)
    monkeypatch.setenv("ORIGIN_CHECK", mode)
    assert devices.device(event) is None


def test_the_sign_in_is_used_unless_it_is_turned_off(no_sign_in, monkeypatch):
    monkeypatch.delenv("SIGN_IN")
    monkeypatch.setenv("CLIENT_ID", "client")
    monkeypatch.setenv("APPROVERS_GROUP", "approvers")
    assert decide(headers()) == (403, [], [])


# --- the template ----------------------------------------------------------------------------


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    ca = tmp_path_factory.mktemp("ca") / "ca.pem"
    ca.write_text(PEM)
    options = {
        **DOMAIN, "approvable_pipelines": ("*",), "client_ca_file": str(ca), "origin_check": "enforce",
        "approved_certificates": (MAC, PHONE), "require_client_certificate": True,
    }
    return {on: synth(**options, sign_in=on) for on in (True, False)}


def test_turning_it_off_removes_the_authorizer_and_tells_both_functions(built):
    t = built[False]
    t.resource_count_is("AWS::ApiGatewayV2::Authorizer", 0)
    routes = t.find_resources("AWS::ApiGatewayV2::Route").values()
    assert {r["Properties"]["AuthorizationType"] for r in routes} == {"NONE"}
    told = [
        v for f in t.find_resources("AWS::Lambda::Function").values()
        if (v := f["Properties"].get("Environment", {}).get("Variables", {})).get("SIGN_IN") == "off"
    ]
    assert len(told) == 2
    for variables in told:
        assert set(variables["APPROVED_DEVICES"].split(",")) == {MAC, PHONE}
        assert variables["ORIGIN_CHECK"] == "enforce"
    assert "https://auth.example.com" not in json.dumps(t.find_resources("AWS::CloudFront::ResponseHeadersPolicy"))


def test_the_api_is_told_which_certificate_cloudfront_saw(built):
    # headers in the cache policy also go to the origin
    used = behaviors(built[False])["/api/*"]["CachePolicyId"]["Ref"]
    policy = built[False].find_resources("AWS::CloudFront::CachePolicy")[used]
    listed = json.dumps(policy)
    assert "CloudFront-Viewer-Cert-Present" in listed and "CloudFront-Viewer-Cert-Sha256" in listed


def test_a_connection_without_a_certificate_is_dropped_only_when_there_is_no_sign_in(built):
    def mode(t):
        (dist,) = t.find_resources("AWS::CloudFront::Distribution").values()
        return dist["Properties"]["DistributionConfig"]["ViewerMtlsConfig"]["Mode"]

    assert (mode(built[False]), mode(built[True])) == ("required", "optional")
    # plain HTTP cannot carry a certificate: with no sign-in, nothing answers on it, not even a redirect
    assert {b["ViewerProtocolPolicy"] for b in behaviors(built[False]).values()} == {"https-only"}


def test_every_path_still_has_the_gate(built):
    functions = built[False].find_resources("AWS::CloudFront::Function")
    for path, behavior in behaviors(built[False]).items():
        (association,) = behavior["FunctionAssociations"]
        code = functions[association["FunctionARN"]["Fn::GetAtt"][0]]["Properties"]["FunctionCode"]
        assert ("return text(403" in code) == (path != "/cert-check")


def test_the_pool_keeps_what_turning_it_back_on_needs(built):
    for kind in ("UserPoolClient", "UserPoolGroup", "ManagedLoginBranding"):
        on, off = (built[s].find_resources(f"AWS::Cognito::{kind}") for s in (True, False))
        assert on == off and len(off) == 1


def test_with_the_sign_in_on_nothing_mentions_devices(built):
    text = json.dumps(built[True].to_json())
    assert "APPROVED_DEVICES" not in text and '"SIGN_IN"' not in text


@pytest.mark.parametrize("missing", [{"origin_check": "log"}, {"require_client_certificate": False}])
def test_it_needs_the_lock_and_the_closed_address(missing):
    options = {
        "account": "0" * 12, "region": "us-east-1", "user_pool_id": "us-east-1_x", "auth_domain": "a",
        "client_ca_file": "ca.pem", "approved_certificates": (MAC,), "require_client_certificate": True,
        "origin_check": "enforce", "sign_in": False,
    }
    assert Settings(**options)
    with pytest.raises(ValueError, match="anyone could get in"):
        Settings(**{**options, **missing})


# --- the page --------------------------------------------------------------------------------


def test_the_page_shows_and_approves_without_signing_in(card):  # noqa: F811
    done = card(four_merges(), signIn=False, steps=["Deploy PR #54", "Yes, deploy ddddddd"])
    assert len(done["posts"]) == 1
    assert done["authorized"] == [] and done["tokenRequests"] == 0
    signed_in = card(four_merges())
    assert signed_in["authorized"] and signed_in["tokenRequests"] == 1
