"""User-chosen offsets: resume-from edits, proven values and clock-raise back-off.

Rules for a resume-from edit (direction -1, undervolting):

* closer to 0 than the core's proven value: accepted as the core's new
  known-good value; the core searches deeper again from there;
* more negative than the proven value: untested, so the core enters
  CONFIRMING at that value and only counts once the confirm passes (a failure
  takes the normal back-off path; a confirmed proven value stays the floor);
* equal to the proven value: nothing changes.

Every edit is stored on the core (``user_offset``) and logged as a session event.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from . import persistence as tp
from .state import CoreState, TunerPhase

if TYPE_CHECKING:
    from corecycler.history.db import HistoryDB

log = logging.getLogger(__name__)

DEFAULT_LIMITS = (-50, 0)

_CONFIRMED = (TunerPhase.CONFIRMED, TunerPhase.HARDENED, TunerPhase.HARDENING_T1, TunerPhase.HARDENING_T2)
_SEARCH = (TunerPhase.COARSE_SEARCH, TunerPhase.FINE_SEARCH, TunerPhase.SETTLED, TunerPhase.CONFIRMING)
_BACKOFF = (TunerPhase.BACKOFF_PRECONFIRM, TunerPhase.BACKOFF_CONFIRMING)


def is_confirmed(cs: CoreState) -> bool:
    return cs.phase in _CONFIRMED


def proven_value(cs: CoreState) -> int:
    """The most aggressive value this core has earned, never an in-test one.

    Confirmed or hardening cores: their best value. Searching cores: the last
    value that passed a search test. Backing-off cores: their confirmed pass
    bound. Anything else (not started, a failed confirm): the baseline.
    """
    if cs.phase in _CONFIRMED and cs.best_offset is not None:
        return cs.best_offset
    if cs.phase in _BACKOFF and cs.backoff_pass_bound is not None:
        return cs.backoff_pass_bound
    if cs.phase in _SEARCH and cs.best_offset is not None:
        if cs.phase == TunerPhase.CONFIRMING and cs.user_offset is not None and cs.best_offset == cs.user_offset:
            # A typed value waiting for its confirm has not passed anything yet.
            return cs.backoff_pass_bound if cs.backoff_pass_bound is not None else cs.baseline_offset
        return cs.best_offset
    return cs.baseline_offset


def confirmed_value(cs: CoreState) -> int | None:
    """The value a passed confirm backs (confirmed, hardening or a confirmed
    back-off bound), else None: search passes and typed values do not count."""
    if cs.phase in _CONFIRMED and cs.best_offset is not None:
        return cs.best_offset
    if cs.backoff_pass_bound is not None and cs.phase in (*_BACKOFF, TunerPhase.CONFIRMING):
        return cs.backoff_pass_bound
    return None


def co_limits(smu=None) -> tuple[int, int]:
    """Allowed range for a typed value: the driver's lower limit (else -50) to 0."""
    lo = DEFAULT_LIMITS[0]
    commands = getattr(smu, "commands", None)
    rng = getattr(commands, "co_range", None)
    if isinstance(rng, tuple) and len(rng) == 2 and isinstance(rng[0], int):
        lo = rng[0]
    return lo, 0


def classify(cs: CoreState, value: int, direction: int = -1) -> str:
    """'same', 'search' (closer to 0 than proven) or 'confirm' (beyond proven)."""
    proven = proven_value(cs)
    if value == proven:
        return "same"
    beyond = value < proven if direction < 0 else value > proven
    return "confirm" if beyond else "search"


def check_edits(edits: dict[int, int], limits: tuple[int, int]) -> list[str]:
    lo, hi = limits
    errors = []
    for core, v in sorted(edits.items()):
        if isinstance(v, bool) or not isinstance(v, int):
            errors.append(f"core {core}: {v!r} is not a whole number")
        elif not lo <= v <= hi:
            errors.append(f"core {core}: {v} is outside {lo}..{hi}")
    return errors


def _reset_search_fields(cs: CoreState) -> None:
    cs.coarse_fail_offset = None
    cs.confirm_attempts = 0
    cs.backoff_mode = False
    cs.consecutive_backoff_fails = 0
    cs.backoff_fail_bound = None
    cs.backoff_pass_bound = None
    cs.hardening_tier_index = 0


def edit_core(cs: CoreState, value: int, *, coarse_step: int, max_offset: int, direction: int = -1) -> str:
    """Apply one edit to ``cs`` in place; returns the event text ('' when unchanged)."""
    proven = proven_value(cs)
    kind = classify(cs, value, direction)
    if kind == "same":
        return ""
    was = f"phase {cs.phase}, at {cs.current_offset}, proven {proven}"
    confirmed = is_confirmed(cs)
    _reset_search_fields(cs)
    cs.user_offset = value
    if kind == "search":
        # Less aggressive than a value that passed: safe to take as known good.
        cs.best_offset = value
        less = value > cs.baseline_offset if direction < 0 else value < cs.baseline_offset
        if less:
            cs.baseline_offset = value
        nxt = value + direction * coarse_step
        past_max = nxt < max_offset if direction < 0 else nxt > max_offset
        if past_max and value == max_offset:
            cs.phase = TunerPhase.SETTLED
            cs.current_offset = value
        else:
            cs.phase = TunerPhase.COARSE_SEARCH
            cs.current_offset = max_offset if past_max else nxt
        return f"User edit: core {cs.core_id} resumes from {value} ({was}); searching further from there"
    # Beyond the proven value: untested until a confirm passes. A confirmed
    # proven value stays the back-off floor.
    cs.phase = TunerPhase.CONFIRMING
    cs.current_offset = value
    cs.best_offset = value
    if confirmed:
        cs.backoff_pass_bound = proven
    return f"User edit: core {cs.core_id} resumes from {value} ({was}); untested, confirming it first"


def apply_resume_edits(
    db: HistoryDB,
    session_id: int,
    edits: dict[int, int],
    *,
    limits: tuple[int, int] = DEFAULT_LIMITS,
) -> list[str]:
    """Apply typed resume values to a stopped session; returns the event lines.

    Raises ValueError (and writes nothing) for an unknown core or a value out
    of range. Only for a session that is not running in any process.
    """
    from .config import TunerConfig

    session = tp.get_session(db, session_id)
    if session is None:
        raise ValueError(f"session {session_id} not found")
    states = tp.load_core_states(db, session_id)
    unknown = sorted(set(edits) - set(states))
    errors = [f"core {c} is not part of session {session_id}" for c in unknown]
    errors += check_edits(edits, limits)
    if errors:
        raise ValueError("; ".join(errors))
    cfg = TunerConfig.from_json(session.config_json)
    lines = []
    for core, value in sorted(edits.items()):
        cs = states[core]
        line = edit_core(
            cs, value, coarse_step=cfg.coarse_step, max_offset=max(cfg.max_offset, limits[0]), direction=cfg.direction
        )
        if not line:
            continue
        tp.save_core_state(db, session_id, cs)
        tp.log_event(db, session_id, line, severity="warning")
        log.warning(line)
        lines.append(line)
    return lines


def back_off(offsets: dict[int, int], steps: int, cores=None) -> dict[int, int]:
    """Move each chosen core ``steps`` toward 0, never past it; others unchanged."""
    chosen = set(offsets) if cores is None else set(cores)
    out = {}
    for core, v in offsets.items():
        if core in chosen and steps > 0:
            v = min(v + steps, 0) if v < 0 else max(v - steps, 0)
        out[core] = v
    return out
