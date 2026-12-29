"""Did this request come through CloudFront?

CloudFront adds a secret header to what it sends the API. The API's own ``execute-api`` address
skips CloudFront, and with it the device certificate check, so a request without the header came in
that way. ``ORIGIN_CHECK`` says what to do about one: "log" only logs it, "enforce" refuses it.
"""

from __future__ import annotations

import functools
import hmac
import json
import logging
import os
from collections.abc import Callable

HEADER = "x-origin-verify"  # API Gateway lowercases header names
log = logging.getLogger(__name__)

_secret: str | None = None


def _origin_secret() -> str:
    """The header's value, read once per running copy of the function."""
    global _secret
    if _secret is None:
        import boto3  # provided by the Lambda runtime
        from botocore.config import Config

        client = boto3.client(
            "secretsmanager",
            config=Config(connect_timeout=2, read_timeout=2, retries={"total_max_attempts": 2}),
        )
        value = client.get_secret_value(SecretId=os.environ["ORIGIN_SECRET_ARN"])["SecretString"]
        if not value:
            raise ValueError("the origin secret is empty")
        _secret = value
    return _secret


def _refuse(status: int, message: str) -> dict:
    return {
        "statusCode": status,
        "headers": {"content-type": "application/json", "cache-control": "no-store"},
        "body": json.dumps({"error": message}),
    }


def through_cloudfront_only(handler: Callable) -> Callable:
    @functools.wraps(handler)
    def checked(event: dict, *args, **kwargs) -> dict:
        mode = os.environ.get("ORIGIN_CHECK")
        if not mode:
            return handler(event, *args, **kwargs)
        try:
            sent = (event.get("headers") or {}).get(HEADER, "")
            through = hmac.compare_digest(sent.encode(), _origin_secret().encode())
        except Exception:
            log.exception("origin check: could not read the secret")
            if mode != "log":
                return _refuse(503, "This request could not be checked. Try again in a minute.")
            return handler(event, *args, **kwargs)
        if not through:
            # never log the header itself
            log.warning("origin check: not through CloudFront: %s", event.get("routeKey"))
            if mode != "log":
                return _refuse(403, "Use the console's own address.")
        return handler(event, *args, **kwargs)

    return checked
