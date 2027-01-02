"""What a Lambda build really used, so its size can be fitted instead of guessed.

Lambda compute is billed per second at a price that grows with its memory: 4 GB costs twice what
2 GB does. It also gets CPU in proportion: one full vCPU at about 1.8 GB, more above. So a step
that stays near one core and far below its memory pays for size it does not use. CodeBuild
publishes memory and CPU metrics for EC2 builds only, so nobody can see this for a Lambda build.

With ``usage_report=True`` a build measures itself and ends its log with one line::

    SPECTER_USAGE peak_mb=612 total_mb=3884 cpu_s=41 wall_s=63 cpus=2

Measured on real Lambda compute (weekend-planner, January 2027): a 2 GB build sees 2,231 MB and
two CPUs, a 4 GB build 4,404 MB and three, and a build that does nothing peaks near 230 MB.

``peak_mb`` is the most memory in use at once (``MemTotal - MemAvailable``, sampled every two
seconds, so file cache that the kernel would give back does not count), ``total_mb`` what the
build had, ``cpu_s`` the CPU seconds spent and ``wall_s`` the seconds it took. ``cpu_s / wall_s``
is the number of cores in use on average. ``scripts/fit_memory.py`` reads these lines from
CloudWatch Logs and says which steps can run smaller.

The commands never fail a build: every one ends in ``|| true``. The sampler writes to a file and
reads nothing, so CodeBuild does not wait for it. A failed build prints no line.
"""

from __future__ import annotations

import re

#: Starts the line ``usage_end`` prints.
USAGE_MARK = "SPECTER_USAGE"

_DIR = "/tmp/.specter-usage"

#: Lambda compute sizes, in GB.
LAMBDA_SIZES_GB = (1, 2, 4, 8, 10)
#: Below this a Lambda function gets less than one vCPU, so a smaller size runs slower for the same
#: price per unit of work (AWS Lambda: "at 1,769 MB, a function has the equivalent of one vCPU").
FULL_CORE_GB = 2
#: A suggested size leaves this much room above the measured peak.
HEADROOM = 0.6
#: A step is told to grow only when its peak passes this share of its size. Between the two a
#: size is left alone: it works, and the numbers give no reason to change it.
TIGHT = 0.85
#: Above this many cores in use on average, a step profits from the vCPUs of a larger size.
ONE_CORE = 1.3

_USED_KB = "awk '/^MemTotal:/{t=$2} /^MemAvailable:/{a=$2} END{print t-a}' /proc/meminfo"
_CPU_TICKS = "awk '/^cpu /{print $2+$3+$4}' /proc/stat"


def usage_start() -> list[str]:
    """Note the time and CPU counters, and start sampling memory in the background."""
    return [
        (
            f"( mkdir -p {_DIR} && date +%s > {_DIR}/t0 && {_CPU_TICKS} > {_DIR}/cpu0 && "
            f"( while :; do {_USED_KB}; sleep 2; done > {_DIR}/samples 2>/dev/null < /dev/null & "
            f"echo $! > {_DIR}/pid ) ) 2>/dev/null || true"
        )
    ]


def usage_end() -> list[str]:
    """Stop the sampler and print the ``SPECTER_USAGE`` line.

    In a subshell and without shell arithmetic: a missing file must not end the build's shell
    (in ``sh`` a failed ``$(( ))`` does)."""
    return [
        (
            f'( kill "$(cat {_DIR}/pid)"; {_USED_KB} >> {_DIR}/samples; '
            f'echo "{USAGE_MARK}'
            f" peak_mb=$(sort -n {_DIR}/samples | tail -n 1 | awk '{{print int($1/1024)}}')"
            " total_mb=$(awk '/^MemTotal:/{print int($2/1024)}' /proc/meminfo)"
            f' cpu_s=$(awk -v a="$({_CPU_TICKS})" -v b="$(cat {_DIR}/cpu0)" -v hz="$(getconf CLK_TCK)"'
            " 'BEGIN{print int((a-b)/(hz?hz:100))}')"
            f' wall_s=$(awk -v a="$(date +%s)" -v b="$(cat {_DIR}/t0)" \'BEGIN{{print a-b}}\')'
            ' cpus=$(nproc)" ) 2>/dev/null || true'
        )
    ]


_LINE = re.compile(
    rf"{USAGE_MARK} peak_mb=(\d+) total_mb=(\d+) cpu_s=(\d+) wall_s=(\d+) cpus=(\d+)"
)


def parse_usage(text: str) -> dict[str, int] | None:
    """The numbers of the last usage line in ``text``, or None when it has none."""
    found = _LINE.findall(text)
    if not found:
        return None
    peak, total, cpu, wall, cpus = map(int, found[-1])
    return {"peak_mb": peak, "total_mb": total, "cpu_s": cpu, "wall_s": wall, "cpus": cpus}


def fitted_size(peak_mb: int) -> int:
    """The smallest Lambda size, in GB, that holds ``peak_mb`` with headroom and still has a full
    core. The largest size when nothing holds it."""
    need = next((s for s in LAMBDA_SIZES_GB if peak_mb <= s * 1024 * HEADROOM), LAMBDA_SIZES_GB[-1])
    return max(need, FULL_CORE_GB)


def size_hint(peak_mb: int, cores: float, memory_gb: int | None) -> str:
    """What a measurement says about a step's Lambda size, in words. Empty when it says nothing:
    an EC2 step, or a size that already fits."""
    if memory_gb is None:
        return ""
    if peak_mb > memory_gb * 1024 * TIGHT:
        larger = next((x for x in LAMBDA_SIZES_GB if x > memory_gb), None)
        return f"peak is {peak_mb} MB of {memory_gb} GB: " + (
            f"{larger} GB is safer" if larger else "nothing larger on Lambda"
        )
    fit = fitted_size(peak_mb)
    if fit >= memory_gb:
        return ""
    if cores > ONE_CORE:
        return f"memory fits {fit} GB, but it uses {cores:.1f} cores: smaller would be slower"
    return f"try {fit} GB: about one core and {peak_mb} MB used of {memory_gb} GB"
