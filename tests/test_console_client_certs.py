"""Client certificates on the console: off, a check that blocks nobody, then a lock."""

import base64
import dataclasses
import hashlib
import json
import subprocess

import pytest
from test_console_stack import DOMAIN, synth

from console import settings
from console.client_certs import check_function, require_function

PEM = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"
MAC, PHONE, LOST = (hashlib.sha256(name).hexdigest() for name in (b"mac", b"phone", b"lost"))


def as_cloudfront_sends_it(sha256: str) -> str:
    """URL-safe base64 with padding, seen on a live distribution. The AWS docs show hex."""
    return base64.urlsafe_b64encode(bytes.fromhex(sha256)).decode()


# --- the template ----------------------------------------------------------------------------


@pytest.fixture(scope="module")
def ca(tmp_path_factory):
    path = tmp_path_factory.mktemp("ca") / "ca.pem"
    path.write_text(PEM)
    return str(path)


def build(ca_file, **changes):
    return synth(**DOMAIN, approvable_pipelines=("*",), client_ca_file=ca_file, **changes)


@pytest.fixture(scope="module")
def off():
    return build("")


@pytest.fixture(scope="module")
def checking(ca):
    return build(ca, approved_certificates=(MAC, PHONE))


@pytest.fixture(scope="module")
def locked(ca):
    return build(ca, approved_certificates=(MAC, PHONE), require_client_certificate=True)


def distribution(t):
    (dist,) = t.find_resources("AWS::CloudFront::Distribution").values()
    return dist["Properties"]["DistributionConfig"]


def behaviors(t):
    config = distribution(t)
    return {"*": config["DefaultCacheBehavior"]} | {b["PathPattern"]: b for b in config["CacheBehaviors"]}


def test_off_by_default(off):
    off.resource_count_is("AWS::CloudFront::TrustStore", 0)
    off.resource_count_is("AWS::CloudFront::Function", 0)
    assert "ViewerMtlsConfig" not in distribution(off)
    assert set(behaviors(off)) == {"*", "/api/*"}


def test_the_check_changes_nothing_for_the_page_and_the_api(off, checking):
    before, after = behaviors(off), behaviors(checking)
    assert set(after) == {"*", "/api/*", "/cert-check"}
    for path, behavior in before.items():
        assert after[path] == behavior
    assert distribution(checking)["ViewerMtlsConfig"]["Mode"] == "optional"


@pytest.mark.parametrize("state", ["checking", "locked"])
def test_cloudfront_can_ask_for_certificates(state, request):
    t = request.getfixturevalue(state)
    config = distribution(t)
    (store,) = t.find_resources("AWS::CloudFront::TrustStore")
    trust = config["ViewerMtlsConfig"]["TrustStoreConfig"]
    assert trust["TrustStoreId"] == {"Fn::GetAtt": [store, "Id"]}
    # viewer mTLS allows neither HTTP/3 nor plain HTTP
    assert config["HttpVersion"] == "http2"
    protocols = {b["ViewerProtocolPolicy"] for b in behaviors(t).values()}
    assert protocols <= {"redirect-to-https", "https-only"}


def test_when_required_every_path_is_gated(locked):
    functions = locked.find_resources("AWS::CloudFront::Function")
    policies = locked.find_resources("AWS::CloudFront::CachePolicy")
    policies |= locked.find_resources("AWS::CloudFront::OriginRequestPolicy")
    found = behaviors(locked)
    assert set(found) == {"*", "/api/*", "/cert-check"}
    for path, behavior in found.items():
        (association,) = behavior["FunctionAssociations"]
        assert association["EventType"] == "viewer-request"
        code = functions[association["FunctionARN"]["Fn::GetAtt"][0]]["Properties"]["FunctionCode"]
        assert MAC in code and PHONE in code
        assert ("return text(403" in code) == (path != "/cert-check")
        # a function sees CloudFront's headers only when a policy of its behavior lists them
        ids = [behavior.get("CachePolicyId"), behavior.get("OriginRequestPolicyId")]
        listed = json.dumps([policies[i["Ref"]] for i in ids if isinstance(i, dict)])
        assert "CloudFront-Viewer-Cert-Present" in listed, path
        assert "CloudFront-Viewer-Cert-Sha256" in listed, path


def test_when_required_the_api_still_gets_its_request_and_shares_no_answer(off, locked):
    before, after = behaviors(off)["/api/*"], behaviors(locked)["/api/*"]
    for key in ("AllowedMethods", "OriginRequestPolicyId", "TargetOriginId"):
        assert after[key] == before[key]
    (policy,) = locked.find_resources("AWS::CloudFront::CachePolicy").values()
    config = policy["Properties"]["CachePolicyConfig"]
    assert (config["MinTTL"], config["DefaultTTL"], config["MaxTTL"]) == (0, 0, 1)
    key = config["ParametersInCacheKeyAndForwardedToOrigin"]
    assert "Authorization" in key["HeadersConfig"]["Headers"]
    assert key["QueryStringsConfig"]["QueryStringBehavior"] == "all"
    assert key["CookiesConfig"]["CookieBehavior"] == "all"


# --- the functions ---------------------------------------------------------------------------


def run(code, requests):
    script = f"{code}\nconst rs = {json.dumps(requests)};\nconsole.log(JSON.stringify(rs.map(r => handler({{request: r}}))));"
    done = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    return json.loads(done.stdout)


def req(present=None, sha256=None, uri="/"):
    headers = {}
    if present is not None:
        headers["cloudfront-viewer-cert-present"] = {"value": present}
    if sha256 is not None:
        headers["cloudfront-viewer-cert-sha256"] = {"value": sha256}
    return {"uri": uri, "headers": headers}


def twice(header, first, second):
    request = req("1", MAC)
    request["headers"][header] = {"value": first, "multiValue": [{"value": first}, {"value": second}]}
    return request


def test_only_approved_devices_get_through():
    code = require_function([MAC, PHONE])
    friends = [req("1", as_cloudfront_sends_it(s), uri) for s in (MAC, PHONE) for uri in ("/", "/api/x")]
    friends.append(req("1", MAC))  # hex, should CloudFront ever follow its docs
    assert run(code, friends) == friends
    sent = as_cloudfront_sends_it(MAC)
    strangers = [
        req(),
        req("0"),
        req("1"),
        req("1", ""),
        req("1", "constructor"),
        req("1", as_cloudfront_sends_it(LOST)),  # issued by the CA, not on the list
        req("0", sent),  # typed headers: CloudFront says no certificate arrived
        req(None, sent),
        twice("cloudfront-viewer-cert-present", "1", "0"),
        twice("cloudfront-viewer-cert-sha256", MAC, LOST),
        *(req("1", s) for s in (sent.swapcase(), sent[:-2], sent + sent)),
    ]
    assert {r.get("statusCode") for r in run(code, strangers)} == {403}


def test_every_fingerprint_survives_the_conversion():
    hashes = [hashlib.sha256(str(i).encode()).hexdigest() for i in range(200)]
    sent = [req("1", as_cloudfront_sends_it(h)) for h in hashes]
    assert run(require_function(hashes), sent) == sent


def test_the_check_page_tells_a_device_where_it_stands():
    requests = [req("1", as_cloudfront_sends_it(MAC)), req("1", as_cloudfront_sends_it(LOST)), req("0"), req()]
    pages = run(check_function([MAC], required=False), requests)
    assert {p["statusCode"] for p in pages} == {200}
    approved, unknown, missing, silent = (p["body"] for p in pages)
    assert approved.startswith("Certificate received. This device is approved.\n")
    assert unknown.startswith("Certificate received, but this device is not approved.\n")
    assert f"\nFingerprint: {LOST}\n" in unknown  # as it goes in the settings
    assert missing.startswith("No certificate received.\n")
    assert silent.startswith("CloudFront did not say")
    assert "Blocking: off" in approved
    assert "Blocking: on" in run(check_function([MAC], required=True), requests)[0]["body"]


# --- the settings ----------------------------------------------------------------------------


def load(tmp_path, *changes, pem=PEM):
    text = settings.EXAMPLE_PATH.read_text(encoding="utf-8")
    for old, new in changes:
        assert old in text
        text = text.replace(old, new)
    if pem is not None:
        (tmp_path / "client-ca.pem").write_text(pem)
    path = tmp_path / "settings.toml"
    path.write_text(text)
    return settings.load(path)


CA = ('client_ca_file = ""', 'client_ca_file = "client-ca.pem"')
LIST = ("approved_certificates = []", f'approved_certificates = ["{MAC}"]')
REQUIRE = ("require_client_certificate = false", "require_client_certificate = true")


def test_the_ca_file_is_found_next_to_the_settings(tmp_path):
    config = load(tmp_path, CA, LIST, REQUIRE)
    assert config.client_ca_file == str((tmp_path / "client-ca.pem").resolve())
    assert config.approved_certificates == (MAC,) and config.require_client_certificate


@pytest.mark.parametrize(
    ("changes", "pem", "message"),
    [
        ([CA], None, "not found"),
        ([CA], PEM + "-----BEGIN ENCRYPTED PRIVATE KEY-----\n", "private key"),
        ([CA], "", "not a PEM certificate"),
        ([LIST], PEM, "needs client_ca_file"),
        ([CA, REQUIRE], PEM, "nobody could get in"),
        ([CA, ("approved_certificates = []", 'approved_certificates = ["AB:CD"]')], PEM, "64 lowercase"),
        ([(REQUIRE[0], "require_client_certificate = 1")], PEM, "of type bool"),
    ],
)
def test_mistakes_are_refused(tmp_path, changes, pem, message):
    with pytest.raises((ValueError, OSError), match=message):
        load(tmp_path, *changes, pem=pem)


def test_the_ca_file_is_git_ignored():
    ignored = (settings.DEFAULT_PATH.parents[1] / ".gitignore").read_text().splitlines()
    assert "console/client-ca.pem" in ignored


def test_the_lock_is_off_unless_asked_for():
    fields = {f.name: f.default for f in dataclasses.fields(settings.Settings)}
    assert fields["client_ca_file"] == "" and fields["require_client_certificate"] is False
