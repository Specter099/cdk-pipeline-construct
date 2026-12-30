"""Two causes of failed production deploys (December 2026): ``make`` on Lambda compute, and a
download that stalled for longer than pip's default 15 seconds."""

import http.server
import io
import os
import subprocess
import sys
import threading
import time
import zipfile

import pytest

from specter_pipeline import DeployStep, Gate, PostDeployStep
from specter_pipeline.compute import Ec2
from specter_pipeline.gate import runs_make
from specter_pipeline.runtimes import python_prelude


@pytest.mark.parametrize(
    "command",
    [
        "make", "make test", "make -C app lint", "cd app && make test", "set -e; make lint",
        "true || make x", "/usr/bin/make test", "gmake test", "CI=1 make test", "env CI=1 make test",
        "time make test", "timeout 60 make test", "(make test)", "if make lint; then echo ok; fi",
        "for t in a b; do make $t; done", "bash -c 'make test'", 'sh -ec "make test"',
        "cd app\nmake test", "! make test", "echo `make version`", "make test | tee log",
    ],
)
def test_make_is_seen_where_a_shell_would_run_it(command):
    assert runs_make(command)


@pytest.mark.parametrize(
    "command",
    [
        "cmake .", "python make.py", "./make.sh", "make-docs", "make_docs", "echo 'make sure it works'",
        "dnf install -y gcc make", "grep make Makefile", "pytest -k make", "cat Makefile",
        "python -m make_report", "npm run make",
    ],
)
def test_other_uses_of_the_word_make_are_allowed(command):
    assert not runs_make(command)


@pytest.mark.parametrize("step", [Gate, DeployStep, PostDeployStep])
def test_make_is_refused_on_lambda_compute_and_allowed_on_ec2(step):
    with pytest.raises(ValueError, match="runs make, which cannot start programs on Lambda"):
        step("x", ["make test"])
    with pytest.raises(ValueError, match="runs make"):
        step("x", ["pytest"], install=["make deps"])
    assert step("x", ["make test"], ec2=Ec2()).commands == ["make test"]


def _wheel() -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("stallpkg.py", "x = 1\n" + "#" * 200_000)
        z.writestr("stallpkg-1.0.dist-info/METADATA", "Metadata-Version: 2.1\nName: stallpkg\nVersion: 1.0\n")
        z.writestr("stallpkg-1.0.dist-info/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        z.writestr("stallpkg-1.0.dist-info/RECORD", "")
    return out.getvalue()


def test_the_prelude_settings_survive_a_stall_that_a_short_timeout_does_not(tmp_path):
    """Real pip against a server that stops for 3 s in the middle of the file: it fails with a 1 s
    timeout, as the production run did with 15 s, and installs with the prelude's settings."""
    body = _wheel()

    class Stalling(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body[:1000])
                self.wfile.flush()
                time.sleep(3)
                self.wfile.write(body[1000:])
            except OSError:
                pass  # pip gave up

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Stalling)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/stallpkg-1.0-py3-none-any.whl"
    (export,) = [c for c in python_prelude() if c.startswith("export PIP_CONFIG_FILE")]
    clean = {k: v for k, v in os.environ.items() if not k.startswith("PIP_") and "proxy" not in k.lower()}

    def install(settings: str, target: str):
        return subprocess.run(
            ["bash", "-c", f'{settings}; exec "$0" -m pip install --no-cache-dir --no-deps -t "$1" "$2"',
             sys.executable, str(tmp_path / target), url],
            check=False, env=clean, capture_output=True, text=True, timeout=60,
        )

    try:
        short = install("export PIP_CONFIG_FILE=/dev/null PIP_TIMEOUT=1 PIP_RESUME_RETRIES=0", "short")
        assert short.returncode != 0 and "timed out" in short.stderr
        ours = install(export, "ours")
        assert ours.returncode == 0, ours.stderr
        assert (tmp_path / "ours" / "stallpkg.py").exists()
    finally:
        server.shutdown()
