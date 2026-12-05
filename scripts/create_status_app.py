#!/usr/bin/env python3
"""Create the GitHub App that posts pipeline results, and put its key into KMS. Run once per account.

    python3 create_status_app.py [--owner Specter099] [--org] [--name NAME] [--region us-east-1]

What it does:

1. Opens GitHub's "create app from manifest" page: an app named ``<owner>-pipeline-status`` with
   only "Commit statuses: write" and "Pull requests: read", no webhook, private. You click Create.
2. Swaps the one-time code GitHub returns for the app's id and private key (in memory only).
3. Creates a KMS signing key (RSA_2048, imported material), imports the private key into it,
   tags it ``GitHubAppId=<id>`` and points ``alias/specter-pipeline-github-status`` at it. The key
   can then only be used to sign; it is never written to disk and cannot be read back.
4. Opens the app's install page: choose the repositories whose pipelines should report.

Needs python3 and AWS credentials for the account (the default profile, or AWS_PROFILE). It installs
``cryptography`` and ``boto3`` into a throwaway virtual environment for the key wrapping.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer

ALIAS = "alias/specter-pipeline-github-status"
APP_ID_TAG = "GitHubAppId"
PERMISSIONS = {"statuses": "write", "pull_requests": "read"}
VENV_FLAG = "SPECTER_STATUS_APP_VENV"


def in_venv() -> None:
    """Re-run this script inside a temporary venv with cryptography and boto3."""
    if os.environ.get(VENV_FLAG):
        return
    venv = tempfile.mkdtemp(prefix="specter-status-app-")
    print("Preparing a temporary Python environment (cryptography, boto3)...")
    subprocess.run([sys.executable, "-m", "venv", venv], check=True)
    python = os.path.join(venv, "bin", "python")
    subprocess.run(
        [python, "-m", "pip", "install", "-q", "--disable-pip-version-check", "cryptography", "boto3"],
        check=True,
    )
    os.execve(python, [python, os.path.abspath(__file__), *sys.argv[1:]], {**os.environ, VENV_FLAG: "1"})


def manifest(name: str, redirect: str, home: str) -> dict:
    return {
        "name": name,
        "url": home,
        "description": "Posts CodePipeline and CodeBuild results as commit statuses.",
        "redirect_url": redirect,
        "public": False,
        "hook_attributes": {"url": "https://example.com/unused", "active": False},
        "default_permissions": PERMISSIONS,
        "default_events": [],
    }


def create_app(owner: str, org: bool, name: str) -> dict:
    """Run GitHub's manifest flow through a one-shot local web server; return the conversion."""
    state = secrets.token_urlsafe(16)
    result: dict = {}
    done = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # quiet
            pass

        def _send(self, body: str) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body.encode())

        def do_GET(self):
            url = urllib.parse.urlparse(self.path)
            if url.path == "/":
                target = (
                    f"https://github.com/organizations/{owner}/settings/apps/new"
                    if org
                    else "https://github.com/settings/apps/new"
                )
                data = html.escape(json.dumps(manifest(name, redirect, f"https://github.com/{owner}")))
                self._send(
                    f'<form id="f" method="post" action="{target}?state={state}">'
                    f'<input type="hidden" name="manifest" value="{data}"></form>'
                    '<p>Opening GitHub...</p><script>document.getElementById("f").submit()</script>'
                )
            elif url.path == "/callback":
                query = urllib.parse.parse_qs(url.query)
                if query.get("state") != [state] or "code" not in query:
                    self._send("<p>Unexpected response from GitHub. Close this tab and run the script again.</p>")
                    return
                result["code"] = query["code"][0]
                self._send("<p>App created. You can close this tab and go back to the terminal.</p>")
                done.set()

    server = HTTPServer(("127.0.0.1", 0), Handler)
    redirect = f"http://127.0.0.1:{server.server_port}/callback"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    start = f"http://127.0.0.1:{server.server_port}/"
    print(f"Opening {start} in your browser. On GitHub, check the name and click 'Create GitHub App'.")
    webbrowser.open(start)
    if not done.wait(timeout=600):
        sys.exit("Timed out waiting for GitHub (10 minutes).")
    server.shutdown()

    # The code is single-use and valid for an hour; the exchange needs no authentication.
    request = urllib.request.Request(
        f"https://api.github.com/app-manifests/{result['code']}/conversions",
        method="POST",
        headers={"Accept": "application/vnd.github+json", "User-Agent": "specter-pipeline-setup"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:  # nosec B310 (fixed https host)
        return json.loads(response.read())


def wrap_for_kms(pem: str, wrapping_public_key_der: bytes) -> bytes:
    """RSA_AES_KEY_WRAP_SHA_256: an AES key wrapped with RSA-OAEP(SHA-256), then the PKCS#8 private
    key wrapped with AES-KWP under it (RFC 5649), in that order."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    from cryptography.hazmat.primitives.keywrap import aes_key_wrap_with_padding

    private = serialization.load_pem_private_key(pem.encode(), password=None)
    material = private.private_bytes(
        serialization.Encoding.DER,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    aes_key = os.urandom(32)
    wrapping_key = serialization.load_der_public_key(wrapping_public_key_der)
    encrypted_aes = wrapping_key.encrypt(
        aes_key,
        padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None),
    )
    return encrypted_aes + aes_key_wrap_with_padding(aes_key, material)


def import_into_kms(app: dict, region: str) -> str:
    import boto3

    kms = boto3.client("kms", region_name=region)
    key_id = kms.create_key(
        Origin="EXTERNAL",
        KeySpec="RSA_2048",
        KeyUsage="SIGN_VERIFY",
        Description=f"GitHub App {app['slug']} ({app['id']}): signs JWTs for pipeline commit statuses",
        Tags=[{"TagKey": APP_ID_TAG, "TagValue": str(app["id"])}],
    )["KeyMetadata"]["KeyId"]
    params = kms.get_parameters_for_import(
        KeyId=key_id, WrappingAlgorithm="RSA_AES_KEY_WRAP_SHA_256", WrappingKeySpec="RSA_4096"
    )
    kms.import_key_material(
        KeyId=key_id,
        ImportToken=params["ImportToken"],
        EncryptedKeyMaterial=wrap_for_kms(app["pem"], params["PublicKey"]),
        ExpirationModel="KEY_MATERIAL_DOES_NOT_EXPIRE",
    )
    try:
        old = kms.describe_key(KeyId=ALIAS)["KeyMetadata"]["KeyId"]
    except kms.exceptions.NotFoundException:
        kms.create_alias(AliasName=ALIAS, TargetKeyId=key_id)
    else:
        kms.update_alias(AliasName=ALIAS, TargetKeyId=key_id)
        print(f"{ALIAS} now points at the new key. The old key {old} is unused: once the new one")
        print("works, schedule it for deletion (aws kms schedule-key-deletion --key-id ...).")
    return key_id


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--owner", default="Specter099", help="GitHub user or organization")
    parser.add_argument("--org", action="store_true", help="the owner is an organization")
    parser.add_argument("--name", help="app name (default: <owner>-pipeline-status)")
    parser.add_argument("--region", default="us-east-1", help="the pipelines' AWS region")
    args = parser.parse_args()
    in_venv()

    import boto3

    account = boto3.client("sts", region_name=args.region).get_caller_identity()["Account"]
    print(f"AWS account {account}, region {args.region}.")
    app = create_app(args.owner, args.org, args.name or f"{args.owner}-pipeline-status")
    print(f"Created GitHub App {app['slug']} (id {app['id']}).")
    key_id = import_into_kms(app, args.region)
    app["pem"] = None  # done with it
    print(f"Imported its private key into KMS key {key_id} ({ALIAS}). It was never written to disk.")
    install = f"https://github.com/apps/{app['slug']}/installations/new"
    print(f"Last step, in the browser: install the app on the repositories with pipelines:\n  {install}")
    webbrowser.open(install)


if __name__ == "__main__":
    main()
