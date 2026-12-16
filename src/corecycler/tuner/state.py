"""Tuner state dataclasses — per-core state and session metadata."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class TunerPhase(StrEnum):
    """Core phase in the auto-tuner state machine.

    Using StrEnum ensures:
    - Typos caught at import time (not runtime)
    - match/case works identically (StrEnum values ARE strings)
    - DB serialization is automatic (str(phase) returns the value)
    - JSON serialization needs no special handling
    """

    NOT_STARTED = "not_started"
    COARSE_SEARCH = "coarse_search"
    FINE_SEARCH = "fine_search"
    SETTLED = "settled"
    CONFIRMING = "confirming"
    CONFIRMED = "confirmed"
    FAILED_CONFIRM = "failed_confirm"
    BACKOFF_PRECONFIRM = "backoff_preconfirm"
    BACKOFF_CONFIRMING = "backoff_confirming"
    HARDENING_T1 = "hardening_t1"
    HARDENING_T2 = "hardening_t2"
    HARDENED = "hardened"


@dataclass(slots=True)
class CoreState:
    """Per-core state in the auto-tuner state machine."""

    core_id: int
    phase: TunerPhase = TunerPhase.NOT_STARTED
    current_offset: int = 0
    best_offset: int | None = None
    coarse_fail_offset: int | None = None
    confirm_attempts: int = 0
    baseline_offset: int = 0
    backoff_mode: bool = False
    consecutive_backoff_fails: int = 0
    backoff_fail_bound: int | None = None
    backoff_pass_bound: int | None = None
    in_test: bool = False
    crash_count: int = 0
    crash_cooldown: int = 0
    thermal_aborts: int = 0
    cumulative_test_time: float = 0.0
    hardening_tier_index: int = 0
    # The value the user typed as this core's resume point (None = no edit).
    user_offset: int | None = None
    # A stretch-only failure waiting for its stock (CO 0) reference run, as
    # JSON; "" = none. See TunerEngine._defer_for_stretch_reference.
    stretch_pending: str = ""


@dataclass(slots=True)
class TunerSession:
    """Metadata for a tuner session row."""

    id: int | None = None
    created_at: str = ""
    updated_at: str = ""
    status: str = "running"  # running, paused, completed, validating, aborted, quarantined
    bios_version: str = ""
    cpu_model: str = ""
    config_json: str = "{}"
    context_id: int | None = None
    resume_crash_streak: int = 0
    notes: str = ""
    # Crash-hunt bookkeeping: fruitless-hunt count toward the pause threshold,
    # and the core an isolated hunt slot was stressing (a crash mid-slot then
    # names its culprit on resume — every other core was at stock).
    unattributed_crashes: int = 0
    hunting_core: int | None = None
    # Multi-core validation cursor, persisted after every transition so a
    # reboot or restart continues in place. dirty = a back-off happened since
    # the last clean pass; DONE requires one full pass with dirty False.
    validation_stage: int = 0
    validation_index: int = 0
    validation_half: int = 0
    validation_dirty: bool = False
    validation_requeue: str = "[]"  # JSON list of cores owing a solo re-test
    # Re-test session: JSON of the planned tests (see tuner.retest); "" = a normal tune.
    retest_json: str = ""
    # Fmax/power limits at session start (JSON; "" = not recorded), and the
    # background service's automatic-resume count and last note.
    limits_json: str = ""
    service_resumes: int = 0
    service_note: str = ""
