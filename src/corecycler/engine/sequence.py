"""Slot plans: one test slot split into ordered segments on the same lane.

A segment is one workload (backend + stress config) for a share of the slot,
optionally under a clock cap. The scheduler runs the segments back to back on
the same pinned CPUs; the first segment that fails fails the whole slot.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from corecycler.engine.backends.base import FFTPreset, StressConfig, StressMode

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from corecycler.engine.backends.base import StressBackend

# Shortest segment a mixed slot is cut into: below this, process start-up
# eats too much of each segment.
MIN_SEGMENT_SECONDS = 10.0

# stress-ng variants, used in turn each time stress-ng comes up in the
# rotation: three CPU methods plus the cache-heavy L1-cache stressor.
STRESS_NG_METHODS: tuple[str, ...] = ("matrixprod", "fft", "int64", "l1cache")

# Selectable rotation members, in rotation order (TunerConfig.mix_workloads).
MIX_WORKLOAD_IDS: tuple[str, ...] = (
    "mprime-sse",
    "mprime-avx2",
    *(f"stress-ng-{m}" for m in STRESS_NG_METHODS),
    "y-cruncher",
)

# The tool (backend registry name) each selectable id needs.
MIX_WORKLOAD_TOOL: dict[str, str] = {
    i: ("mprime" if i.startswith("mprime") else "stress-ng" if i.startswith("stress-ng") else i)
    for i in MIX_WORKLOAD_IDS
}

# The rotation, in order, for display.
MIX_ROTATION: tuple[str, ...] = (
    "mprime SSE small FFT",
    "mprime AVX2 small FFT",
    f"stress-ng ({', '.join(STRESS_NG_METHODS)} in turn)",
    "y-cruncher",
)


@dataclass(frozen=True, slots=True)
class Workload:
    label: str
    backend: StressBackend
    config: StressConfig


@dataclass(frozen=True, slots=True)
class Segment:
    workload: Workload
    seconds: float
    freq_pct: int = 100

    @property
    def label(self) -> str:
        if self.freq_pct < 100:
            return f"{self.workload.label} at {self.freq_pct}% clock"
        return self.workload.label


def mix_entries(
    resolve: Callable[[str], StressBackend | None], selected: Sequence[str] | None = None
) -> list[tuple[Workload, ...]]:
    """The mixed-workload rotation, restricted to installed tools.

    ``resolve`` returns a ready backend by registry name, or None when the
    tool is not available. Each entry holds the variants used in turn each
    time that entry comes up. ``selected`` limits the rotation to those
    MIX_WORKLOAD_IDS (None = all), keeping the rotation order.
    """
    chosen = set(MIX_WORKLOAD_IDS if selected is None else selected)
    entries: list[tuple[Workload, ...]] = []
    mprime = resolve("mprime")
    if mprime is not None:
        for mode in (StressMode.SSE, StressMode.AVX2):
            if f"mprime-{mode.name.lower()}" not in chosen:
                continue
            cfg = StressConfig(mode=mode, fft_preset=FFTPreset.SMALL)
            entries.append((Workload(f"mprime {mode.name} small FFT", mprime, cfg),))
    stress_ng = resolve("stress-ng")
    methods = [m for m in STRESS_NG_METHODS if f"stress-ng-{m}" in chosen]
    if stress_ng is not None and methods:
        entries.append(tuple(Workload(f"stress-ng {m}", stress_ng, StressConfig(method=m)) for m in methods))
    ycruncher = resolve("y-cruncher")
    if ycruncher is not None and "y-cruncher" in chosen:
        entries.append((Workload("y-cruncher", ycruncher, StressConfig(mode=StressMode.SSE)),))
    return entries


def build_plan(
    duration: float,
    entries: Sequence[tuple[Workload, ...]],
    *,
    segment_seconds: float,
    freq_steps: Sequence[int] = (100,),
) -> list[Segment]:
    """Split ``duration`` into segments that add up to exactly ``duration``.

    The slot is shared equally between the clock steps; inside each step the
    rotation is cut into equal segments of at most ``segment_seconds`` (shorter
    when that lets every entry run, never below MIN_SEGMENT_SECONDS). A single
    workload runs as one segment per step. The rotation continues across steps.
    """
    if not entries:
        raise ValueError("no workloads to plan")
    steps = list(freq_steps) or [100]
    step_seconds = duration / len(steps)
    single = len(entries) == 1 and len(entries[0]) == 1
    uses = [0] * len(entries)
    pos = 0
    plan: list[Segment] = []
    for pct in steps:
        if single:
            count = 1
        else:
            target = max(min(segment_seconds, step_seconds / len(entries)), MIN_SEGMENT_SECONDS)
            count = max(1, int(step_seconds / target + 1e-9))
        for _ in range(count):
            i = pos % len(entries)
            variants = entries[i]
            plan.append(Segment(variants[uses[i] % len(variants)], step_seconds / count, pct))
            uses[i] += 1
            pos += 1
    return plan
