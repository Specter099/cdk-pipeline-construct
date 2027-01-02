"""The usage line of a Lambda build, and what it says about the build's size."""

import importlib.util
import shutil
import subprocess
from pathlib import Path

import pytest
from test_assembly import ASM_GATES, asm_build
from test_pipeline import GATES, build

from specter_pipeline import Ec2, Gate, Runtime
from specter_pipeline import testing as c
from specter_pipeline.runtimes import prelude
from specter_pipeline.usage import (
    USAGE_MARK,
    fitted_size,
    parse_usage,
    size_hint,
    usage_end,
    usage_start,
)

_spec = importlib.util.spec_from_file_location(
    "fit_memory", Path(__file__).resolve().parent.parent / "scripts" / "fit_memory.py"
)
fit_memory = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fit_memory)


def pr_commands(template) -> dict[str, list[str]]:
    return {
        res["Properties"]["Name"]: c._buildspec_commands(res["Properties"])
        for res in c.pr_projects(template, "demo").values()
    }


# --- the commands --------------------------------------------------------------------------------


@pytest.mark.parametrize("shell", ["bash", "sh"])
def test_a_build_prints_one_line_with_what_it_used(shell, tmp_path):
    if shutil.which(shell) is None:
        pytest.skip(f"no {shell}")
    burn = "python3 -c \"import time; t = time.time()\nwhile time.time() - t < 2: pass\""
    body = "\n".join([*usage_start(), burn, *usage_end()]).replace("/tmp/.specter-usage", str(tmp_path / "u"))
    done = subprocess.run([shell, "-c", body], capture_output=True, text=True, check=False, timeout=60)
    assert done.returncode == 0, done.stderr
    assert done.stdout.count(USAGE_MARK) == 1
    usage = parse_usage(done.stdout)
    assert usage["wall_s"] >= 2 and usage["cpu_s"] >= 1 and usage["cpus"] >= 1
    assert 0 < usage["peak_mb"] <= usage["total_mb"]
    pid = (tmp_path / "u" / "pid").read_text().strip()
    stat = Path(f"/proc/{pid}/stat")
    # Gone, or dead and waiting for the machine's init to collect it.
    assert not stat.exists() or stat.read_text().rsplit(")", 1)[1].split()[0] == "Z", (
        "the sampler outlived the build"
    )


def test_the_commands_never_fail_a_build(tmp_path):
    # Nothing was started, and /proc may be unreadable: the end still exits 0.
    body = "\n".join(usage_end()).replace("/tmp/.specter-usage", str(tmp_path / "missing"))
    for shell in ("sh", "bash"):
        done = subprocess.run([shell, "-c", body + "\necho still-here"], check=False, capture_output=True, text=True)
        assert done.returncode == 0 and "still-here" in done.stdout
    for command in [*usage_start(), *usage_end()]:
        assert command.rstrip().endswith("|| true")


def test_parse_takes_the_last_line_and_ignores_the_echoed_command():
    log = (
        f'[Container] Running command {{ echo "{USAGE_MARK} peak_mb=$(sort ...)"; }}\n'
        f"{USAGE_MARK} peak_mb=1 total_mb=2 cpu_s=3 wall_s=4 cpus=5\n"
        f"{USAGE_MARK} peak_mb=612 total_mb=3884 cpu_s=41 wall_s=63 cpus=2\n"
    )
    assert parse_usage(log) == {"peak_mb": 612, "total_mb": 3884, "cpu_s": 41, "wall_s": 63, "cpus": 2}
    assert parse_usage("nothing here") is None


# --- sizing --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("peak_mb", "size"),
    [(100, 2), (1228, 2), (1229, 4), (2457, 4), (2458, 8), (4915, 8), (4916, 10), (20000, 10)],
)
def test_the_fitted_size_leaves_room_and_never_goes_below_a_full_core(peak_mb, size):
    assert fitted_size(peak_mb) == size


def test_hints():
    assert size_hint(700, 1.0, 4) == "try 2 GB: about one core and 700 MB used of 4 GB"
    assert "smaller would be slower" in size_hint(700, 3.5, 8)
    assert size_hint(700, 1.0, 2) == ""
    assert size_hint(3000, 1.0, 4) == "", "works, with less room than a new size would get: left alone"
    assert size_hint(3600, 1.0, 4) == "peak is 3600 MB of 4 GB: 8 GB is safer"
    assert size_hint(9500, 5.0, 10) == "peak is 9500 MB of 10 GB: nothing larger on Lambda"
    assert size_hint(300, 0.4, 1) == "", "a step put below a full core on purpose is left alone"
    assert "2 GB is safer" in size_hint(900, 0.4, 1)
    assert size_hint(700, 1.0, None) == "", "EC2 has no Lambda size"


# --- in the pipeline -----------------------------------------------------------------------------


def test_off_by_default_nothing_changes():
    assert USAGE_MARK not in str(build().to_json())


def test_every_lambda_pr_check_reports_after_its_toolchain_and_at_its_end():
    ec2_gate = Gate("long", ["true"], Runtime.PYTHON, ec2=Ec2("small", 20))
    gates = [*GATES, ec2_gate]
    with_report, without = pr_commands(build(gates=gates, usage_report=True)), pr_commands(build(gates=gates))
    for gate in gates:
        name = f"demo-pr-{gate.name}"
        if gate.ec2 is not None:
            assert with_report[name] == without[name], "EC2 builds already have CloudWatch metrics"
            continue
        head = prelude(gate.runtime, ec2=False, arch=c.Arch.ARM64, go=gate.go)
        assert with_report[name] == [
            *head, *usage_start(), *without[name][len(head):], *usage_end()
        ]


def test_the_pipelines_own_steps_are_left_alone():
    on, off = build(usage_report=True), build()
    names = set(pr_commands(on))
    for logical_id, res in c.projects(off).items():
        if res["Properties"].get("Name") not in names:
            assert c.projects(on)[logical_id] == res


def test_the_contract_still_holds_with_the_report():
    c.assert_pr_checks(asm_build(usage_report=True), ASM_GATES, "demo")
    c.assert_pr_roles_least_privilege(asm_build(usage_report=True), "demo")


def test_usage_report_must_be_a_bool():
    with pytest.raises(TypeError, match="usage_report"):
        build(usage_report="yes")


# --- scripts/fit_memory.py -----------------------------------------------------------------------


def _build(peak, total=4404, cpu=50, wall=60):
    return {"peak_mb": peak, "total_mb": total, "cpu_s": cpu, "wall_s": wall, "cpus": 2}


def test_a_one_core_build_far_below_its_memory_can_halve():
    row = fit_memory.summarize("demo-pr-tests", [_build(600), _build(900), _build(700)])
    assert (row["now_gb"], row["fit_gb"], row["peak_mb"], row["note"]) == (4, 2, 900, "try 2 GB")
    # 2 GB less for 60 s, 100 times, at $0.00001 per GB-second
    assert row["usd_saved_per_100_builds"] == 0.12


def test_a_build_that_uses_its_cores_stays():
    row = fit_memory.summarize("demo-pr-tests", [_build(900, total=8700, cpu=200, wall=60)])
    assert (row["now_gb"], row["fit_gb"], row["usd_saved_per_100_builds"]) == (8, 8, 0)
    assert "smaller would be slower" in row["note"]


def test_a_build_near_its_limit_is_flagged_not_shrunk():
    row = fit_memory.summarize("demo-pr-synth", [_build(1800, total=2231)])
    assert (row["now_gb"], row["fit_gb"]) == (2, 4) and "safer" in row["note"]


def test_a_build_that_works_with_modest_room_is_left_alone():
    row = fit_memory.summarize("demo-pr-tests", [_build(1400, total=2231)])
    assert (row["now_gb"], row["fit_gb"], row["note"], row["usd_saved_per_100_builds"]) == (2, 2, "", 0)


def test_the_script_needs_nothing_installed():
    source = (Path(__file__).resolve().parent.parent / "scripts" / "fit_memory.py").read_text()
    assert "from specter_pipeline" not in source and "import specter_pipeline" not in source
    done = subprocess.run(["python3", "-I", "-S", str(Path(fit_memory.__file__)), "--help"],
                          capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr


# 2231 and 4404 were read from real builds on 2 GB and 4 GB, on 2027-01-02.
@pytest.mark.parametrize(("total", "size"), [(900, 1), (1100, 1), (2231, 2), (4404, 4), (8700, 8), (10900, 10)])
def test_the_size_is_read_from_the_memory_the_build_saw(total, size):
    assert fit_memory.size_of(total) == size
