"""Loads the console's parameters from a TOML file. See settings.example.toml."""

from __future__ import annotations

import dataclasses
import re
import tomllib
from pathlib import Path

DEFAULT_PATH = Path(__file__).parent / "settings.toml"
EXAMPLE_PATH = Path(__file__).parent / "settings.example.toml"
LOG_RETENTION_DAYS = (1, 3, 5, 7, 14, 30, 60, 90, 180, 365)


@dataclasses.dataclass(frozen=True, kw_only=True)
class Settings:
    account: str
    region: str
    user_pool_id: str
    auth_domain: str
    stack_name: str = "PipelineConsole"
    approvers_group: str = "approvers"
    domain_name: str = ""
    hosted_zone_name: str = ""
    hosted_zone_id: str = ""
    mcp_domain_name: str = ""
    access_token_minutes: int = 15
    sign_in_hours: int = 24
    throttle_rate: int = 5
    throttle_burst: int = 10
    log_retention_days: int = 30
    cache_seconds: int = 10
    poll_seconds: int = 15
    stale_seconds: int = 30
    live_updates: bool = False
    approval_readings: bool = False
    reading_model: str = "us.anthropic.claude-opus-5-5"
    readings_per_day: int = 40
    approvable_pipelines: tuple[str, ...] = ()
    fresh_sign_in_minutes: int = 10
    notification_emails: tuple[str, ...] = ()
    client_ca_file: str = ""
    approved_certificates: tuple[str, ...] = ()
    require_client_certificate: bool = False
    origin_check: str = ""
    sign_in: bool = True

    def __post_init__(self) -> None:
        for field in dataclasses.fields(self):
            value = getattr(self, field.name)
            if field.type == "tuple[str, ...]":
                if type(value) is not tuple or not all(type(v) is str and v for v in value):
                    raise ValueError(f"{field.name} must be a list of non-empty strings")
                continue
            expected = {"int": int, "bool": bool}.get(field.type, str)
            if type(value) is not expected:
                raise ValueError(f"{field.name} must be of type {expected.__name__}")
        for name in ("account", "region", "stack_name", "user_pool_id", "auth_domain"):
            if not getattr(self, name):
                raise ValueError(f"{name} is required")
        if not self.approvers_group:
            raise ValueError("approvers_group is required")
        if not re.fullmatch(r"\d{12}", self.account):
            raise ValueError("account must be 12 digits")
        if not self.user_pool_id.startswith(f"{self.region}_"):
            raise ValueError("user_pool_id must be a pool in the same region")
        if "/" in self.auth_domain:
            raise ValueError("auth_domain is a host name, without https://")
        domain = (self.domain_name, self.hosted_zone_name, self.hosted_zone_id)
        if any(domain) and not all(domain):
            raise ValueError("domain_name, hosted_zone_name and hosted_zone_id go together")
        if self.domain_name and self.region != "us-east-1":
            raise ValueError("a domain_name needs region us-east-1 (CloudFront certificate)")
        if self.mcp_domain_name:
            if not self.domain_name:
                raise ValueError("mcp_domain_name needs the three domain settings above it")
            if self.mcp_domain_name == self.domain_name:
                raise ValueError("mcp_domain_name must differ from domain_name")
            if not self.mcp_domain_name.endswith("." + self.hosted_zone_name):
                raise ValueError("mcp_domain_name must be inside hosted_zone_name")
        if not 5 <= self.access_token_minutes <= 60:
            raise ValueError("access_token_minutes must be 5 to 60")
        if not 1 <= self.sign_in_hours <= 24:
            raise ValueError("sign_in_hours must be 1 to 24")
        if self.log_retention_days not in LOG_RETENTION_DAYS:
            raise ValueError(f"log_retention_days must be one of {LOG_RETENTION_DAYS}")
        for name in ("throttle_rate", "throttle_burst", "poll_seconds", "stale_seconds"):
            if getattr(self, name) < 1:
                raise ValueError(f"{name} must be at least 1")
        if self.approval_readings and not self.live_updates:
            raise ValueError("approval_readings needs live_updates = true")
        if not 1 <= self.readings_per_day <= 1000:
            raise ValueError("readings_per_day must be 1 to 1000")
        if self.cache_seconds < 0:
            raise ValueError("cache_seconds cannot be negative")
        if "*" in self.approvable_pipelines and self.approvable_pipelines != ("*",):
            raise ValueError('approvable_pipelines: "*" (every pipeline) goes alone')
        for name in self.approvable_pipelines:
            if name == "*":
                continue
            if not re.fullmatch(r"[A-Za-z0-9.@_-]{1,100}", name):
                raise ValueError(f"approvable_pipelines: {name!r} is not a pipeline name")
        if not 1 <= self.fresh_sign_in_minutes <= 60:
            raise ValueError("fresh_sign_in_minutes must be 1 to 60")
        for email in self.notification_emails:
            if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
                raise ValueError(f"notification_emails: {email!r} is not an email address")
        for sha256 in self.approved_certificates:
            if not re.fullmatch(r"[0-9a-f]{64}", sha256):
                raise ValueError(
                    f"approved_certificates: {sha256!r} is not a SHA-256 fingerprint "
                    "(64 lowercase hex digits, no colons)"
                )
        if self.approved_certificates and not self.client_ca_file:
            raise ValueError("approved_certificates needs client_ca_file")
        if self.require_client_certificate and not self.approved_certificates:
            raise ValueError(
                "require_client_certificate needs approved_certificates, or nobody could get in"
            )
        if self.origin_check not in ("", "log", "enforce"):
            raise ValueError('origin_check must be "", "log" or "enforce"')
        if not self.sign_in and not (
            self.require_client_certificate and self.origin_check == "enforce"
        ):
            raise ValueError(
                "sign_in = false needs require_client_certificate = true and "
                'origin_check = "enforce", or anyone could get in'
            )


def _check_ca_file(path: Path) -> None:
    """Refuse to upload anything but certificates."""
    if not path.is_file():
        raise FileNotFoundError(f"client_ca_file: {path} not found")
    pem = path.read_text(encoding="utf-8")
    if "PRIVATE KEY" in pem:
        raise ValueError(f"client_ca_file: {path} holds a private key; use the certificate only")
    if "-----BEGIN CERTIFICATE-----" not in pem:
        raise ValueError(f"client_ca_file: {path} is not a PEM certificate")


def load(path: str | Path = DEFAULT_PATH) -> Settings:
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"{path} not found: copy {EXAMPLE_PATH.name} and fill it in")
    values = tomllib.loads(path.read_text(encoding="utf-8"))
    # a misspelled key must not silently fall back to a default
    known = {field.name: field for field in dataclasses.fields(Settings)}
    if unknown := sorted(set(values) - set(known)):
        raise ValueError(f"unknown settings in {path.name}: {', '.join(unknown)}")
    required = [n for n, f in known.items() if f.default is dataclasses.MISSING]
    if missing := [n for n in required if n not in values]:
        raise ValueError(f"missing settings in {path.name}: {', '.join(missing)}")
    lists = {n for n, f in known.items() if f.type == "tuple[str, ...]"}
    for name in lists & set(values):
        if not isinstance(values[name], list):
            # ValueError like every other settings mistake: app.py reports those to the user
            raise ValueError(f"{name} must be a list, e.g. [\"a\", \"b\"]")  # noqa: TRY004
        values[name] = tuple(values[name])
    config = Settings(**values)
    if config.client_ca_file:
        # relative to the settings file, so it does not depend on the current directory
        ca_file = path.resolve().parent / config.client_ca_file
        _check_ca_file(ca_file)
        config = dataclasses.replace(config, client_ca_file=str(ca_file))
    return config
