"""Which approved device sent this request? Used instead of the sign-in when ``SIGN_IN`` is "off".

CloudFront checks the device certificate, refuses every device that is not on the list, and tells the
API which certificate it saw. Those headers are only worth something on a request that came through
CloudFront, so this trusts them only while ``origin.py`` refuses every other request.
"""

from __future__ import annotations

import base64
import os
import re

_HEX = re.compile(r"[0-9a-f]{64}")
_BASE64 = re.compile(r"[A-Za-z0-9_-]{43}=?")


def fingerprint(sent: str) -> str:
    """As hex. CloudFront sends URL-safe base64, although its docs show hex. "" if malformed."""
    if _HEX.fullmatch(sent):
        return sent
    if _BASE64.fullmatch(sent):
        return base64.urlsafe_b64decode(sent.rstrip("=") + "=").hex()
    return ""


def device(event: dict) -> str | None:
    """A name for the approved device behind this request, or None: refuse it."""
    if os.environ.get("ORIGIN_CHECK") != "enforce":
        return None
    headers = event.get("headers") or {}  # API Gateway lowercases the names
    if headers.get("cloudfront-viewer-cert-present") != "1":
        return None
    sha256 = fingerprint(headers.get("cloudfront-viewer-cert-sha256", ""))
    if not sha256 or sha256 not in os.environ.get("APPROVED_DEVICES", "").split(","):
        return None
    return f"device-{sha256[:12]}"
