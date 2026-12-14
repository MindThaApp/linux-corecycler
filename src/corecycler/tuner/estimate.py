"""Rough wall-clock estimate for a tuner run (typical path, no failures)."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from corecycler.tuner.config import TunerConfig


def confirm_seconds(cfg: TunerConfig) -> int:
    """Length of one confirm slot: steps x per-step time when set, else the confirm duration."""
    if cfg.frequency_steps and cfg.frequency_step_seconds:
        return len(cfg.frequency_steps) * cfg.frequency_step_seconds
    return cfg.confirm_duration_seconds


def estimate_seconds(cfg: TunerConfig, n_cores: int) -> tuple[int, int]:
    """(seconds per core, total seconds) for a typical run.

    Per core: coarse search slots, fine search slots (each about half the span
    walked), one confirm slot and one confirm per hardening tier. Validation
    runs once for all cores. Failures and back-offs add time.
    """
    span = abs(cfg.max_offset - cfg.start_offset)
    coarse = max(1, math.ceil(math.ceil(span / max(cfg.coarse_step, 1)) / 2))
    fine = max(1, math.ceil(cfg.coarse_step / max(cfg.fine_step, 1) / 2))
    per_core = (coarse + fine) * cfg.search_duration_seconds
    per_core += confirm_seconds(cfg) + len(cfg.hardening_tiers) * cfg.confirm_duration_seconds
    total = per_core * n_cores
    if cfg.auto_validate:
        if cfg.validate_transitions:
            total += cfg.validate_duration_seconds
        if cfg.validate_spectrum:
            total += cfg.spectrum_slot_seconds * n_cores
        if cfg.validate_memory:
            total += cfg.validate_duration_seconds
        if cfg.validate_soak:
            total += cfg.soak_duration_seconds
    return per_core, total


def format_duration(seconds: int) -> str:
    h, m = divmod(round(seconds / 60), 60)
    return f"{h} h {m} min" if h else f"{m} min"


def format_estimate(per_core: int, total: int) -> str:
    return f"Estimated: ~{format_duration(total)} (about {round(per_core / 60)} min per core)"
