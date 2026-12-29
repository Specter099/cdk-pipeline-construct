"""Staying signed in to the console: the page's real auth.js, run in Node by console_auth.mjs."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
RENEWED = {"access_token": "renewed", "expires_in": 900}


@pytest.fixture
def visit(tmp_path):
    shutil.copy(HERE.parent / "console" / "web" / "auth.js", tmp_path)
    (tmp_path / "package.json").write_text('{"type": "module"}')

    def run(*calls, replies=(), **given):
        done = subprocess.run(["node", str(HERE / "console_auth.mjs"), str(tmp_path)],
                              input=json.dumps({"calls": calls, "replies": list(replies), **given}),
                              capture_output=True, text=True, timeout=60, check=False)
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout)

    return run


def test_a_sign_in_is_kept_for_the_next_visit(visit):
    pkce = json.dumps({"verifier": "v", "state": "s", "hash": ""})
    seen = visit("accessToken", search="?code=c&state=s", session={"pkce": pkce},
                 replies=[{"access_token": "first", "expires_in": 900, "refresh_token": "r"}])
    assert seen["results"] == ["first"] and seen["local"] == {"refreshToken": "r"}
    assert seen["requests"] == [{
        "grant_type": "authorization_code", "client_id": "client", "code": "c",
        "redirect_uri": "https://console.test/", "code_verifier": "v",
    }]


def test_a_reload_or_new_tab_renews_without_going_to_the_sign_in_page(visit):
    seen = visit("accessToken", "accessToken", local={"refreshToken": "r"}, replies=[RENEWED])
    assert seen["results"] == ["renewed", "renewed"] and seen["redirects"] == []
    assert seen["requests"] == [{"grant_type": "refresh_token", "client_id": "client", "refresh_token": "r"}]
    assert seen["local"] == {"refreshToken": "r"}


def test_an_open_page_renews_before_its_token_runs_out(visit):
    again = {**RENEWED, "access_token": "again"}
    seen = visit("accessToken", "later", "accessToken", local={"refreshToken": "r"}, replies=[RENEWED, again])
    assert seen["results"] == ["renewed", "again"] and seen["redirects"] == []


def test_when_the_sign_in_is_over_it_goes_to_the_sign_in_page(visit):
    seen = visit("accessToken", local={"refreshToken": "old"}, replies=[{"status": 400, "error": "invalid_grant"}])
    assert seen["results"] == [None] and seen["local"] == {}
    assert seen["redirects"][0].startswith("https://auth.test/oauth2/authorize?")


def test_a_passing_failure_keeps_the_sign_in(visit):
    seen = visit("accessToken", "accessToken", local={"refreshToken": "r"}, replies=[{"status": 503}, RENEWED])
    assert seen["results"] == ["error: Could not renew your sign-in (503).", "renewed"]
    assert seen["redirects"] == [] and seen["local"] == {"refreshToken": "r"}


def test_a_refused_token_starts_over(visit):
    seen = visit("accessToken", "forgetSignIn", "accessToken", local={"refreshToken": "r"}, replies=[RENEWED])
    assert seen["results"] == ["renewed", None, None]
    assert seen["local"] == {} and len(seen["redirects"]) == 1
