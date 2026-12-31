"""Asks each URL once a minute whether it still answers. A failed run is the signal: the alarm in
``soak.py`` watches this function's own error count, so there is no metric to pay for.

Standard library only. Redirects are not followed: a sign-in redirect is an answer of its own.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request

TIMEOUT_SECONDS = 5
#: Read at most this much of a page when looking for ``contains``.
MAX_BYTES = 1_000_000


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirects)


def problem(check: dict) -> str | None:
    """Why this URL is not healthy, or None when it is."""
    request = urllib.request.Request(check["url"], headers={"User-Agent": "specter-site-check"})
    try:
        with _OPENER.open(request, timeout=TIMEOUT_SECONDS) as response:
            status, body = response.status, response.read(MAX_BYTES)
    except urllib.error.HTTPError as error:  # every status urllib does not like, redirects too
        with error:
            status, body = error.code, error.read(MAX_BYTES)
    except (OSError, ValueError) as error:  # no DNS, no connection, bad certificate, timeout
        return f"{check['url']}: {error}"
    if status != check["status"]:
        return f"{check['url']}: answered {status}, expected {check['status']}"
    if check["contains"] and check["contains"].encode() not in body:
        return f"{check['url']}: the page does not contain {check['contains']!r}"
    return None


def handler(_event: dict, _context: object = None) -> None:
    checks = json.loads(os.environ["CHECKS"])
    problems = [p for p in map(problem, checks) if p]
    if problems:  # one lost packet is not an outage
        time.sleep(2)
        problems = [p for p in map(problem, checks) if p]
    if problems:
        raise RuntimeError("; ".join(problems))
