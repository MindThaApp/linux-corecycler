"""Tuner configuration — all search parameters with best-practice defaults."""

from __future__ import annotations

import dataclasses
import json
import logging
from dataclasses import asdict, dataclass

from corecycler.engine.sequence import MIX_WORKLOAD_IDS


def _json_value_ok(default: object, value: object) -> bool:
    """True when a JSON-decoded value is type-compatible with a config field's
    default. ``from_json`` uses this to DROP a wrong-typed field and fall back to
    the safe default (fail closed), so a corrupted or hand-edited config_json can
    never smuggle a None/str/int into a field the engine treats as an int/list/bool
    -- which crashed both start() (via validate()) and resume() (which skips it)."""
    if isinstance(default, bool):
        return isinstance(value, bool)
    if isinstance(default, (int, float)):
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if isinstance(default, str):
        return isinstance(value, str)
    if isinstance(default, list):
        return isinstance(value, list)
    if isinstance(default, dict):
        return isinstance(value, dict)
    if default is None:  # the optional list field (cores_to_test)
        return value is None or isinstance(value, list)
    return True


# The clock steps the GUI's "Test at lower clock speeds" option turns on.
DEFAULT_FREQUENCY_STEPS: tuple[int, ...] = (100, 80, 60, 40)


@dataclass(slots=True)
class TunerConfig:
    """Configuration for the automated PBO Curve Optimizer tuner.

    All fields have sensible defaults for a typical Zen 4/5 CPU.
    ``max_offset`` is auto-clamped to the CPU generation's CO range
    by the engine before use.
    """

    # Search parameters
    start_offset: int = 0
    # Per-core start values {"core_id": offset}; cores not listed use
    # start_offset. Untested: a core starting here takes the normal search,
    # confirm and back-off path, with stock as its only proven floor.
    start_offsets: dict[str, int] = dataclasses.field(default_factory=dict)
    coarse_step: int = 5
    fine_step: int = 1
    direction: int = -1  # -1 = negative (undervolting), +1 = positive

    # Test durations (seconds)
    search_duration_seconds: int = 60
    confirm_duration_seconds: int = 300
    validate_duration_seconds: int = 300

    # Limits
    max_offset: int = -50
    max_confirm_retries: int = 2

    # Behavior
    cores_to_test: list[int] | None = None  # None = all physical cores
    test_order: str = "sequential"  # sequential, round_robin, weakest_first, ccd_alternating, ccd_round_robin
    backend: str = "mprime"
    stress_mode: str = "SSE"
    fft_preset: str = "SMALL"

    # Mixed workload: each search/confirm slot rotates through short segments
    # of different workloads on the same core (mprime SSE/AVX2 small FFT,
    # stress-ng methods, y-cruncher; tools that are not installed are skipped).
    workload_mix: bool = False
    mix_segment_seconds: int = 20
    # Which rotation members run (ids from engine.sequence.MIX_WORKLOAD_IDS).
    mix_workloads: list[str] = dataclasses.field(default_factory=lambda: list(MIX_WORKLOAD_IDS))

    # Clock-speed steps: the confirm slot is split across these percentages of
    # the core's maximum clock (scaling_max_freq cap, restored after each step).
    # Empty = off. Typical: [100, 80, 60, 40].
    frequency_steps: list[int] = dataclasses.field(default_factory=list)
    # Seconds each clock step runs; 0 = split confirm_duration_seconds across the steps.
    frequency_step_seconds: int = 0
    # Clock wobble: re-target the cap every 2-6 s to a random value within
    # +/- this many percent of each step's target (0 = off).
    clock_wobble_pct: int = 0
    # Clock sweep: instead of fixed steps, random-walk the cap across
    # [clock_sweep_min_pct, 100] % of the maximum clock for the whole confirm slot.
    clock_sweep: bool = False
    clock_sweep_min_pct: int = 40

    # Per-session limits applied before the session starts and recorded with
    # it (0 / empty = leave as they are): Fmax in MHz, [STAPM, Slow, Fast] in W,
    # and the iGPU maximum clock in MHz.
    session_fmax_mhz: int = 0
    session_power_w: list[int] = dataclasses.field(default_factory=list)
    session_igpu_mhz: int = 0

    # Clock stretch detection
    stretch_threshold_pct: float = 3.0  # treat as failure if stretch > this % during test

    # Backoff algorithm
    midpoint_jump_threshold: int = 3  # after this many consecutive backoff fails, jump to midpoint

    # Safety
    abort_on_consecutive_failures: int = 0  # 0 = disabled

    # Apparatus circuit breaker: this many consecutive FAILs on one core (each
    # backoff step ADDS voltage, so a healthy apparatus cannot do this) rolls
    # the core back to its most aggressive proven pass and pauses. 0 disables.
    apparatus_failure_streak: int = 12

    # Resume-crash circuit breaker. After this many consecutive crash-resumes with
    # no surviving test in between, force every core to CO=0 (stock) and quarantine
    # the session instead of re-applying a profile that keeps crashing the machine.
    resume_crash_quarantine_threshold: int = 3

    # Crash hunt (evidence-based attribution). When a hard crash cannot be
    # attributed — no kernel MCE trace and multiple cores held offsets — the
    # tuner never guesses a culprit: it runs isolated per-core hunt slots
    # (candidate at its tuned value, every other core at stock) under
    # variable/idle load. Slot length per core, and how many fruitless hunts
    # in a row pause the session for the user instead of continuing blind.
    hunt_slot_seconds: int = 60
    max_unattributed_crash_hunts: int = 2

    # Fail closed when no CPU temperature sensor is readable: refuse to drive a
    # stress test with zero thermal protection unless the user explicitly opts in.
    allow_missing_thermal_sensor: bool = False

    # Thermal safety (plumbed into the per-core scheduler). A thermal stop is
    # not a stability verdict: the tuner retries the same offset rather than
    # recording a failure, up to max_thermal_retries, then aborts.
    max_temperature_c: float = 95.0  # stop a test if CPU exceeds this
    over_temp_grace_seconds: float = 3.0  # sustained over-limit time before stopping
    over_temp_hard_margin_c: float = 8.0  # instant stop at max + this (runaway)
    max_thermal_retries: int = 3  # retry same offset this many times before aborting
    thermal_cooldown_seconds: float = 5.0  # real wall-clock cooldown before a thermal retry

    # An apparatus fault (stall, external kill, unattributable machine check)
    # is not a stability verdict either: retry the same step without recording
    # a verdict, up to this many consecutive faults, then stop honestly.
    max_apparatus_retries: int = 3

    # Inherit current CO offsets from SMU as starting point
    inherit_current: bool = False

    # Automatically run multi-core validation after all cores are individually confirmed
    auto_validate: bool = True

    # Backoff tuning
    backoff_preconfirm_multiplier: float = 2.0

    # Multi-mode hardening tiers (run after confirmation)
    # profile "spectrum" runs the tier as light-load coverage (bursts,
    # transitions, idle watch) instead of sustained stress.
    hardening_tiers: list[dict[str, str]] = dataclasses.field(
        default_factory=lambda: [
            {"backend": "mprime", "stress_mode": "AVX2", "fft_preset": "SMALL"},
            {"backend": "mprime", "stress_mode": "SSE", "fft_preset": "LARGE"},
            {"backend": "mprime", "stress_mode": "SSE", "fft_preset": "SMALL", "profile": "spectrum"},
        ]
    )

    # Per-core time budget for search phases (seconds)
    max_core_time_seconds: int = 7200

    # Backoff steps after system crash (multiplied by fine_step direction)
    crash_penalty_steps: int = 3

    # Enable S4 rapid transition validation
    validate_transitions: bool = True

    # S5 per-core light-load spectrum slots (all offsets live): max-boost
    # bursts, load transitions and idle watch — the load class that exposes
    # marginality sustained stress cannot reach.
    validate_spectrum: bool = True
    spectrum_slot_seconds: int = 60

    # S6 all-core memory-load stress (all offsets live): one memory stressor
    # per core at once, catching CO marginality that only appears under
    # memory-controller load. Skipped if no memory stress tool is installed.
    validate_memory: bool = True

    # S7 real-world soak: after a clean validation pass, watch the kernel
    # error stream for this long with NO synthetic load while the machine is
    # used normally. Zero events = DONE.
    validate_soak: bool = True
    soak_duration_seconds: int = 1800

    def start_for(self, core_id: int) -> int:
        """The start value of one core: its own entry, else start_offset."""
        v = self.start_offsets.get(str(core_id))
        return v if isinstance(v, int) and not isinstance(v, bool) else self.start_offset

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"))

    @classmethod
    def from_json(cls, data: str) -> TunerConfig:
        """Parse a config from JSON. Fails closed: malformed JSON, a non-object
        payload, or any wrong-typed field (e.g. a corrupted or hand-edited DB row)
        falls back to the safe default rather than raising, so start/resume/abort
        never break on a bad config_json -- a None hardening_tiers or a str step no
        longer crashes validate()/the engine; it reverts to the default."""
        try:
            d = json.loads(data)
        except (json.JSONDecodeError, TypeError):
            return cls()
        if not isinstance(d, dict):
            return cls()
        defaults = cls()
        clean = {k: v for k, v in d.items() if k in cls.__slots__ and _json_value_ok(getattr(defaults, k), v)}
        dropped = sorted(set(d) - set(clean))
        if dropped:
            # Falling back silently would hide a corrupt config — name it.
            logging.getLogger(__name__).warning(
                "TunerConfig.from_json dropped unknown/invalid fields (defaults used instead): %s",
                dropped,
            )
        return cls(**clean)

    def validate(self) -> list[str]:
        """Return list of validation errors, empty if config is valid."""
        errors = []
        if self.direction not in (-1, 1):
            errors.append(f"direction must be -1 or 1, got {self.direction}")
        if self.coarse_step < 1:
            errors.append(f"coarse_step must be >= 1, got {self.coarse_step}")
        if self.fine_step < 1:
            errors.append(f"fine_step must be >= 1, got {self.fine_step}")
        if self.fine_step > self.coarse_step:
            errors.append(f"fine_step ({self.fine_step}) must be <= coarse_step ({self.coarse_step})")
        if self.cores_to_test is not None and len(self.cores_to_test) == 0:
            errors.append("cores_to_test is empty — no cores to test")
        if self.search_duration_seconds < 1:
            errors.append("search_duration_seconds must be >= 1")
        if self.confirm_duration_seconds < 1:
            errors.append("confirm_duration_seconds must be >= 1")
        if not 1 <= self.crash_penalty_steps <= 10:
            errors.append("crash_penalty_steps must be 1-10")
        if not 1 <= self.resume_crash_quarantine_threshold <= 20:
            errors.append("resume_crash_quarantine_threshold must be 1-20")
        if not 30 <= self.hunt_slot_seconds <= 600:
            errors.append("hunt_slot_seconds must be 30-600")
        if not 30 <= self.spectrum_slot_seconds <= 600:
            errors.append("spectrum_slot_seconds must be 30-600")
        if not 60 <= self.soak_duration_seconds <= 14400:
            errors.append("soak_duration_seconds must be 60-14400")
        if not 1 <= self.max_unattributed_crash_hunts <= 10:
            errors.append("max_unattributed_crash_hunts must be 1-10")
        if not 0 <= self.apparatus_failure_streak <= 100:
            errors.append("apparatus_failure_streak must be 0-100 (0 disables)")
        if 0 < self.apparatus_failure_streak <= self.max_confirm_retries:
            errors.append(
                "apparatus_failure_streak must exceed max_confirm_retries (legitimate confirm retries would trip it)"
            )
        if not 1800 <= self.max_core_time_seconds <= 14400:
            errors.append("max_core_time_seconds must be 1800-14400")
        for i, tier in enumerate(self.hardening_tiers):
            if not isinstance(tier, dict):
                errors.append(f"hardening_tiers[{i}] must be a dict")
            elif not all(k in tier for k in ("backend", "stress_mode", "fft_preset")):
                errors.append(f"hardening_tiers[{i}] missing required keys: backend, stress_mode, fft_preset")
            elif tier.get("profile") not in (None, "sustained", "spectrum"):
                errors.append(f"hardening_tiers[{i}] profile must be sustained or spectrum")
        if not 10 <= self.mix_segment_seconds <= 300:
            errors.append("mix_segment_seconds must be 10-300")
        if not self.mix_workloads or not all(w in MIX_WORKLOAD_IDS for w in self.mix_workloads):
            errors.append("mix_workloads must name at least one known workload")
        if self.frequency_step_seconds != 0 and not 10 <= self.frequency_step_seconds <= 3600:
            errors.append("frequency_step_seconds must be 0 or 10-3600")
        steps = self.frequency_steps
        if not all(isinstance(p, int) and not isinstance(p, bool) and 10 <= p <= 100 for p in steps):
            errors.append("frequency_steps must be whole percentages 10-100")
        elif len(steps) > 8:
            errors.append("frequency_steps allows at most 8 steps")
        elif steps and not self.frequency_step_seconds and self.confirm_duration_seconds / len(steps) < 10:
            errors.append("confirm_duration_seconds is too short for frequency_steps (needs >= 10 s per step)")
        if not 0 <= self.clock_wobble_pct <= 50:
            errors.append("clock_wobble_pct must be 0-50 (0 = off)")
        if not 10 <= self.clock_sweep_min_pct <= 100:
            errors.append("clock_sweep_min_pct must be 10-100")
        for key, value in self.start_offsets.items():
            if not str(key).isdigit():
                errors.append(f"start_offsets: {key!r} is not a core number")
            elif isinstance(value, bool) or not isinstance(value, int) or not -60 <= value <= 30:
                errors.append(f"start_offsets: core {key} needs a whole number -60..30, got {value!r}")
        if self.session_fmax_mhz and not 1000 <= self.session_fmax_mhz <= 7000:
            errors.append("session_fmax_mhz must be 0 or 1000-7000")
        if self.session_power_w and (
            len(self.session_power_w) != 3
            or not all(isinstance(w, int) and not isinstance(w, bool) and 15 <= w <= 200 for w in self.session_power_w)
        ):
            errors.append("session_power_w must be empty or three whole watts 15-200 (STAPM, Slow, Fast)")
        if self.session_igpu_mhz and not 100 <= self.session_igpu_mhz <= 5000:
            errors.append("session_igpu_mhz must be 0 or 100-5000")
        if not 60 <= self.max_temperature_c <= 110:
            errors.append(f"max_temperature_c must be 60-110, got {self.max_temperature_c}")
        if self.over_temp_grace_seconds < 0:
            errors.append("over_temp_grace_seconds must be >= 0")
        if self.over_temp_hard_margin_c < 0:
            errors.append("over_temp_hard_margin_c must be >= 0")
        if self.max_thermal_retries < 0:
            errors.append("max_thermal_retries must be >= 0")
        if self.max_apparatus_retries < 0:
            errors.append("max_apparatus_retries must be >= 0")
        if self.thermal_cooldown_seconds < 0:
            errors.append("thermal_cooldown_seconds must be >= 0")
        if self.validate_duration_seconds < 1:
            errors.append("validate_duration_seconds must be >= 1")
        if self.max_confirm_retries < 0:
            errors.append("max_confirm_retries must be >= 0")
        if self.midpoint_jump_threshold < 1:
            errors.append("midpoint_jump_threshold must be >= 1")
        if self.abort_on_consecutive_failures < 0:
            errors.append("abort_on_consecutive_failures must be >= 0")
        if self.backoff_preconfirm_multiplier <= 0:
            errors.append("backoff_preconfirm_multiplier must be > 0")
        if self.stretch_threshold_pct < 0:
            errors.append("stretch_threshold_pct must be >= 0")
        return errors

    def clamp_max_offset(self, co_range: tuple[int, int]) -> None:
        """Clamp max_offset to the CPU generation's supported CO range."""
        if self.direction < 0:
            self.max_offset = max(self.max_offset, co_range[0])
        else:
            self.max_offset = min(self.max_offset, co_range[1])
