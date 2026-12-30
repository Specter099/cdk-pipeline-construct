"""The console's parameters: one git-ignored file, and a committed template with no real values."""

import dataclasses
import re
import tomllib
from pathlib import Path

import pytest

from console import settings

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = settings.EXAMPLE_PATH.read_text(encoding="utf-8")


def write(tmp_path, text):
    path = tmp_path / "settings.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_the_template_lists_every_parameter_and_loads():
    assert set(tomllib.loads(EXAMPLE)) == {f.name for f in dataclasses.fields(settings.Settings)}
    assert settings.load(settings.EXAMPLE_PATH).account == "0" * 12


def test_the_template_holds_only_placeholders():
    assert set(re.findall(r"\b\d{12}\b", EXAMPLE)) == {"0" * 12}
    assert set(re.findall(r"[a-z]+\.com\b", EXAMPLE)) == {"example.com"}
    values = tomllib.loads(EXAMPLE)
    assert values["user_pool_id"].endswith("_XXXXXXXXX")
    assert values["hosted_zone_id"] == ""


def test_the_real_file_is_git_ignored():
    assert "console/settings.toml" in (ROOT / ".gitignore").read_text().splitlines()


def test_a_missing_file_says_what_to_copy(tmp_path):
    with pytest.raises(FileNotFoundError, match="settings.example.toml"):
        settings.load(tmp_path / "settings.toml")


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (('poll_seconds', 'pol_seconds'), "unknown settings"),
        (('account = "000000000000"', ""), "missing settings"),
        (('"000000000000"', '"123"'), "12 digits"),
        (('region = "us-east-1"', 'region = "eu-west-1"'), "same region"),
        (('"auth.example.com"', '"https://auth.example.com"'), "without https"),
        (('domain_name = ""', 'domain_name = "x.example.com"'), "go together"),
        (('mcp_domain_name = ""', 'mcp_domain_name = "mcp.example.com"'), "needs the three"),
        (("access_token_minutes = 15", "access_token_minutes = 600"), "5 to 60"),
        (("sign_in_hours = 24", "sign_in_hours = 25"), "1 to 24"),
        (("sign_in = true", "sign_in = false"), "anyone could get in"),
        (("log_retention_days = 30", "log_retention_days = 31"), "one of"),
        (("throttle_rate = 5", 'throttle_rate = "5"'), "of type int"),
        (("approvable_pipelines = []", 'approvable_pipelines = "demo"'), "must be a list"),
        (("approvable_pipelines = []", 'approvable_pipelines = ["a/b"]'), "not a pipeline name"),
        (("approvable_pipelines = []", "approvable_pipelines = [1]"), "list of non-empty strings"),
        (("approvable_pipelines = []", 'approvable_pipelines = ["*", "a"]'), "goes alone"),
        (("fresh_sign_in_minutes = 10", "fresh_sign_in_minutes = 0"), "1 to 60"),
        (("notification_emails = []", 'notification_emails = ["nope"]'), "not an email"),
    ],
)
def test_mistakes_are_refused(tmp_path, change, message):
    assert change[0] in EXAMPLE
    with pytest.raises(ValueError, match=message):
        settings.load(write(tmp_path, EXAMPLE.replace(*change)))


def test_lists_load_as_tuples(tmp_path):
    text = EXAMPLE.replace("approvable_pipelines = []", 'approvable_pipelines = ["a", "b"]')
    assert settings.load(write(tmp_path, text)).approvable_pipelines == ("a", "b")


def test_a_star_approves_every_pipeline(tmp_path):
    text = EXAMPLE.replace("approvable_pipelines = []", 'approvable_pipelines = ["*"]')
    assert settings.load(write(tmp_path, text)).approvable_pipelines == ("*",)
