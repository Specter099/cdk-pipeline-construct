"""Rehearse a repo's pull-request checks on this machine, before a push costs anything.

Every push to a pull request starts one CodeBuild build per gate, and a push that fails is paid
for in full. A session that already has a machine (a Claude session's container, a laptop) can
run the same commands there first and push once, when they pass::

    python -m specter_pipeline.rehearse pipeline.gates:GATES --assembly pipeline.gates:ASSEMBLY

That runs, for every gate that runs on pull requests, what its PR check runs: the runtime prelude
(the pinned Node, Terraform and Go, a fresh venv), the assembly commands for a gate that reads
``cdk.out``, then the gate's ``install`` and ``commands``, stopping the gate at its first failing
command as CodeBuild does. ``tests/test_rehearse.py`` holds the two recipes together.

What is the same as the PR check, and what is not:

* The source is a fresh clone of ``HEAD``, so uncommitted and ignored files are not there, as they
  are not on GitHub. ``--working-tree`` adds the uncommitted changes, to rehearse before a commit.
* Each gate gets a private, empty ``/tmp`` and ``HOME=/tmp``, as on Lambda compute, so gates cannot
  see each other's venv. This uses Linux mount namespaces (``unshare``). Where they are not
  available, ``--no-isolate`` runs in the real ``/tmp`` and overwrites ``/tmp/venv`` and friends.
* AWS credentials are removed from the environment: a PR check has none either. A gate with AWS
  permissions is not rehearsed (it does not run on pull requests, or it calls AWS there).
* The machine differs: its CPU, its operating system and its Python. An EC2 gate runs like a
  Lambda one (no pyenv). So a pass here is strong evidence, not proof. The PR checks still run.

It also measures each gate: wall time, CPU time and peak memory of everything the gate started.
Lambda compute is priced by memory, and gives one full vCPU at about 1.8 GB and more above it, so
a gate that stays near one core and far below its memory pays for size it does not use. The
``hint`` column says so. It is a hint: confirm it in AWS before changing ``memory_gb``.
"""

from __future__ import annotations

import argparse
import dataclasses
import importlib
import json
import os
import platform
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

from .gate import BASE_ENV, Assembly, Gate
from .runtimes import (
    DEFAULT_CDK_CLI_VERSION,
    DEFAULT_NODE_VERSION,
    DEFAULT_TERRAFORM_VERSION,
    Arch,
    Runtime,
    cdk_cli_install,
    join,
    prelude,
)
from .usage import size_hint, usage_end, usage_start

#: Variables that would give a rehearsed gate more than a PR check has.
_DROPPED_ENV = ("AWS_", "VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME")


def host_arch() -> Arch:
    """The CPU of this machine, for choosing the Node, Terraform and Go downloads."""
    return Arch.ARM64 if platform.machine().lower() in ("arm64", "aarch64") else Arch.X86_64


@dataclasses.dataclass(frozen=True)
class Rehearsal:
    """One gate as it would run on a pull request: its commands and environment, or why not."""

    name: str
    commands: tuple[str, ...] = ()
    env: Mapping[str, str] = dataclasses.field(default_factory=dict)
    #: Memory of the PR check's Lambda compute, or None on EC2.
    memory_gb: int | None = None
    skipped: str | None = None


def plan(
    gates: Sequence[Gate],
    *,
    assembly: Assembly | None = None,
    cdk_cli_version: str = DEFAULT_CDK_CLI_VERSION,
    node_version: str = DEFAULT_NODE_VERSION,
    terraform_version: str = DEFAULT_TERRAFORM_VERSION,
    arch: Arch | None = None,
    ec2_as_lambda: bool = True,
    usage_report: bool = False,
) -> list[Rehearsal]:
    """What each gate's PR check runs, as ``PullRequestChecks`` builds it.

    ``arch`` is the CPU to download tools for (this machine's by default). ``ec2_as_lambda`` leaves
    out the pyenv selection of an EC2 gate, which only the CodeBuild EC2 image has; pass False to
    get the commands exactly as the project has them. ``usage_report`` adds the commands of
    ``PullRequestChecks(usage_report=True)``."""
    arch = arch or host_arch()
    assembly_commands = (
        join(cdk_cli_install(cdk_cli_version), assembly.install, assembly.commands) if assembly else []
    )
    out = []
    for gate in gates:
        if not gate.runs_on_pull_requests:
            out.append(Rehearsal(gate.name, skipped="does not run on pull requests"))
            continue
        if gate.policy_statements:
            out.append(Rehearsal(gate.name, skipped="calls AWS, which a rehearsal has no access to"))
            continue
        if gate.uses_assembly and assembly is None:
            out.append(Rehearsal(gate.name, skipped="reads the assembly: pass --assembly"))
            continue
        runtime = Runtime.PYTHON_NODE if gate.uses_assembly else gate.runtime
        on_ec2 = gate.ec2 is not None or (gate.uses_assembly and assembly.ec2 is not None)
        env = (
            {**BASE_ENV, **assembly.env, **gate.env} if gate.uses_assembly else gate.environment
        )
        memory = max(gate.memory_gb, assembly.memory_gb) if gate.uses_assembly else gate.memory_gb
        measured = usage_report and not on_ec2
        commands = join(
            prelude(
                runtime,
                node_version,
                terraform_version,
                ec2=on_ec2 and not ec2_as_lambda,
                arch=arch,
                go=gate.go or (gate.uses_assembly and assembly.go),
            ),
            usage_start() if measured else [],
            assembly_commands if gate.uses_assembly else [],
            gate.install,
            gate.commands,
            usage_end() if measured else [],
        )
        out.append(Rehearsal(gate.name, tuple(commands), env, None if on_ec2 else memory))
    return out


def script(commands: Sequence[str], source: str) -> str:
    """The commands as one shell script that stops at the first failing command, as CodeBuild
    does, and says which one it was on the last line of its output."""
    lines = [
        f"cd {shlex.quote(source)} || exit 97",
        # Also names the command when it ends the shell itself (`... || exit 1`).
        """trap '__rc=$?; [ $__rc -eq 0 ] || echo "[rehearse] failed command $__n"' EXIT""",
    ]
    for number, command in enumerate(commands, 1):
        lines += [
            f"__n={number}; echo {shlex.quote(f'[rehearse] command {number}: {command}')}",
            command,
            "__rc=$?; [ $__rc -eq 0 ] || exit $__rc",
        ]
    return "\n".join(lines) + "\n"


def environment(extra: Mapping[str, str], base: Mapping[str, str] | None = None) -> dict[str, str]:
    """This machine's environment without AWS credentials or an active venv, with ``HOME=/tmp``
    (as on Lambda compute) and the gate's own variables."""
    env = {
        key: value
        for key, value in (os.environ if base is None else base).items()
        if not key.startswith(_DROPPED_ENV)
    }
    return {**env, "HOME": "/tmp", **extra}


def can_isolate() -> bool:
    """Whether this machine can give a gate a private /tmp (Linux with user namespaces)."""
    if shutil.which("unshare") is None:
        return False
    probe = ["unshare", "--user", "--map-root-user", "--mount", "true"]
    return subprocess.run(probe, check=False, capture_output=True).returncode == 0


def _tree_memory_kb(session: int) -> int:
    """Memory in use by every process of ``session`` right now, in kB: proportional set size, so
    pages that forked workers share are counted once. Resident size where that is unreadable."""
    total = 0
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat") as f:
                # Field 6, after the command name (which may hold spaces) in parentheses.
                if int(f.read().rsplit(")", 1)[1].split()[3]) != session:
                    continue
            try:
                with open(f"/proc/{entry}/smaps_rollup") as f:
                    total += next(int(line.split()[1]) for line in f if line.startswith("Pss:"))
            except (OSError, StopIteration):
                with open(f"/proc/{entry}/statm") as f:
                    total += int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") // 1024
        except (OSError, ValueError, IndexError):
            continue  # the process ended between the listing and the read
    return total


@dataclasses.dataclass(frozen=True)
class Result:
    name: str
    passed: bool | None  # None: not rehearsed
    seconds: float = 0.0
    cpu_seconds: float = 0.0
    peak_mb: int = 0
    memory_gb: int | None = None
    failed_command: str | None = None
    log: str | None = None
    skipped: str | None = None

    @property
    def cores(self) -> float:
        """CPU cores in use, averaged over the run."""
        return self.cpu_seconds / self.seconds if self.seconds else 0.0

    @property
    def hint(self) -> str:
        return size_hint(self.peak_mb, self.cores, self.memory_gb) if self.passed else ""

    def as_dict(self) -> dict:
        return {**dataclasses.asdict(self), "cores": round(self.cores, 2), "hint": self.hint}


def run(rehearsal: Rehearsal, clone: Path, work: Path, *, isolate: bool = True) -> Result:
    """Run one gate on a copy of ``clone`` and measure it. ``work`` keeps its log."""
    if rehearsal.skipped:
        return Result(rehearsal.name, None, skipped=rehearsal.skipped)
    log = work / f"{rehearsal.name}.log"
    private = Path(tempfile.mkdtemp(prefix="rehearse-", dir=work))
    try:
        shutil.copytree(clone, private / "src", symlinks=True)
        # Inside the gate, `private` is /tmp. Without isolation it keeps its own path.
        inside = Path("/tmp") if isolate else private
        (private / "rehearse.sh").write_text(script(rehearsal.commands, str(inside / "src")))
        shell = ["bash", str(inside / "rehearse.sh")]
        if isolate:
            mount = 'mount --bind "$1" /tmp && shift && exec "$@"'
            shell = ["unshare", "--user", "--map-root-user", "--mount", "bash", "-c", mount, "_",
                     str(private), *shell]
        before, started = os.times(), time.monotonic()
        with open(log, "wb") as out:
            process = subprocess.Popen(
                shell, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                env=environment(rehearsal.env), start_new_session=True,
            )
            peak, done = 0, threading.Event()

            def sample() -> None:
                nonlocal peak
                while not done.is_set():
                    peak = max(peak, _tree_memory_kb(process.pid))
                    done.wait(0.5)

            sampler = threading.Thread(target=sample, daemon=True)
            sampler.start()
            try:
                code = process.wait()
            except BaseException:
                os.killpg(process.pid, signal.SIGKILL)
                raise
            finally:
                done.set()
                sampler.join()
        seconds, after = time.monotonic() - started, os.times()
        cpu = (after.children_user - before.children_user) + (
            after.children_system - before.children_system
        )
        failed = None
        if code:
            text = log.read_text(errors="replace")
            marker = text.rfind("[rehearse] failed command ")
            if marker >= 0:
                number = int(text[marker:].split()[3])
                failed = rehearsal.commands[number - 1]
        return Result(rehearsal.name, code == 0, round(seconds, 1), round(cpu, 1), peak // 1024,
                      rehearsal.memory_gb, failed, str(log))
    finally:
        shutil.rmtree(private, ignore_errors=True)


def clone_source(repo: Path, into: Path, *, working_tree: bool = False) -> Path:
    """A fresh clone of the repo's ``HEAD`` under ``into``: what a push would send. With
    ``working_tree`` the uncommitted changes and untracked files that Git does not ignore are
    copied on top, and files deleted from the working tree are removed."""
    destination = into / "clone"
    subprocess.run(
        ["git", "clone", "--quiet", "--no-hardlinks", f"file://{repo.resolve()}", str(destination)],
        check=True,
    )
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()
    subprocess.run(["git", "-C", str(destination), "checkout", "--quiet", "--detach", head], check=True)
    if working_tree:
        def files(*args: str) -> list[str]:
            listed = subprocess.run(["git", "-C", str(repo), "ls-files", "-z", *args], check=True,
                                    capture_output=True).stdout
            return [os.fsdecode(name) for name in listed.split(b"\0") if name]

        for name in files("--cached", "--others", "--exclude-standard"):
            source, target = repo / name, destination / name
            if source.is_symlink() or source.is_file():
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.is_symlink() or target.exists():
                    target.unlink()
                shutil.copy2(source, target, follow_symlinks=False)
        for name in files("--deleted"):
            (destination / name).unlink(missing_ok=True)
    return destination


def load(spec: str):
    """``module:ATTRIBUTE`` from the current directory: a repo's ``GATES`` or ``ASSEMBLY``."""
    module, _, attribute = spec.partition(":")
    if not module or not attribute:
        raise SystemExit(f"expected module:ATTRIBUTE, got {spec!r}")
    if "" not in sys.path and os.getcwd() not in sys.path:
        sys.path.insert(0, os.getcwd())
    return getattr(importlib.import_module(module), attribute)


def table(results: Sequence[Result]) -> str:
    rows = [("check", "result", "time", "cores", "peak", "size", "hint")]
    for r in results:
        if r.passed is None:
            rows.append((r.name, "skipped", "", "", "", "", r.skipped or ""))
            continue
        rows.append((
            r.name,
            "passed" if r.passed else "FAILED",
            f"{r.seconds:.0f} s",
            f"{r.cores:.1f}",
            f"{r.peak_mb} MB",
            f"{r.memory_gb} GB" if r.memory_gb else "EC2",
            r.hint if r.passed else (r.failed_command or "")[:70],
        ))
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]) - 1)]
    return "\n".join(
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths)) + "  " + row[-1]
        for row in rows
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m specter_pipeline.rehearse",
        description="Run a repo's pull-request checks on this machine before pushing.",
    )
    parser.add_argument("gates", help="module:ATTRIBUTE of the repo's list of Gate objects")
    parser.add_argument("--assembly", help="module:ATTRIBUTE of the repo's Assembly, for gates that read cdk.out")
    parser.add_argument("--only", nargs="+", metavar="CHECK", help="rehearse only these checks")
    parser.add_argument("--skip", nargs="+", metavar="CHECK", default=[],
                        help="leave these out, such as a check of the CodeBuild image itself")
    parser.add_argument("--working-tree", action="store_true",
                        help="include uncommitted changes (default: HEAD, what a push would send)")
    parser.add_argument("--no-isolate", action="store_true",
                        help="run in the real /tmp (overwrites /tmp/venv, /tmp/nodejs and others)")
    parser.add_argument("--cdk-cli-version", default=DEFAULT_CDK_CLI_VERSION)
    parser.add_argument("--node-version", default=DEFAULT_NODE_VERSION)
    parser.add_argument("--terraform-version", default=DEFAULT_TERRAFORM_VERSION)
    parser.add_argument("--json", metavar="FILE", help="also write the results as JSON")
    parser.add_argument("--logs", metavar="DIR", help="keep each check's output here (default: a temp dir)")
    args = parser.parse_args(argv)

    gates = list(load(args.gates))
    if not all(isinstance(g, Gate) for g in gates):
        raise SystemExit(f"{args.gates} is not a list of Gate objects")
    assembly = load(args.assembly) if args.assembly else None
    if assembly is not None and not isinstance(assembly, Assembly):
        raise SystemExit(f"{args.assembly} is not an Assembly")
    unknown = {*(args.only or []), *args.skip} - {g.name for g in gates}
    if unknown:
        raise SystemExit(f"no such check: {', '.join(sorted(unknown))}")
    gates = [g for g in gates if g.name not in args.skip and (not args.only or g.name in args.only)]
    isolate = not args.no_isolate
    if isolate and not can_isolate():
        raise SystemExit(
            "this machine cannot give each check a private /tmp (needs Linux `unshare` with user "
            "namespaces). Pass --no-isolate to run in the real /tmp, which overwrites /tmp/venv, "
            "/tmp/nodejs and the other paths the checks use."
        )
    repo = Path(subprocess.run(["git", "rev-parse", "--show-toplevel"], check=True,
                               capture_output=True, text=True).stdout.strip())
    logs = Path(args.logs or tempfile.mkdtemp(prefix="rehearse-logs-")).resolve()
    logs.mkdir(parents=True, exist_ok=True)
    rehearsals = plan(gates, assembly=assembly, cdk_cli_version=args.cdk_cli_version,
                      node_version=args.node_version, terraform_version=args.terraform_version)
    results = []
    with tempfile.TemporaryDirectory(prefix="rehearse-src-") as scratch:
        clone = clone_source(repo, Path(scratch), working_tree=args.working_tree)
        for rehearsal in rehearsals:
            print(f"rehearsing {rehearsal.name} ...", flush=True)
            results.append(run(rehearsal, clone, logs, isolate=isolate))
    print()
    print(table(results))
    failed = [r for r in results if r.passed is False]
    for r in failed:
        print(f"\n{r.name} failed at: {r.failed_command}\n  output: {r.log}")
    if args.json:
        Path(args.json).write_text(json.dumps([r.as_dict() for r in results], indent=1) + "\n")
    rehearsed = [r for r in results if r.passed is not None]
    print(f"\n{len(rehearsed) - len(failed)} of {len(rehearsed)} checks passed"
          + (f", {len(results) - len(rehearsed)} not rehearsed" if len(results) != len(rehearsed) else "")
          + f". Output of each: {logs}")
    return 1 if failed or not rehearsed else 0


if __name__ == "__main__":
    sys.exit(main())
