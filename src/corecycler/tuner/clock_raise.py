"""Raising a clock above the one the active tuned values were proven at.

Curve Optimizer values are proven at a given Fmax (and iGPU clock cap). Above
it they are untested. Three answers:

* back off and re-test (recommended): move chosen cores some steps toward 0,
  apply the higher clock, then re-test at it (a re-test session from the
  tested setup with the backed-off values as starts), or search deeper again
  from the backed-off values (a normal tune with per-core start values);
* apply anyway: the values are flagged unproven until a re-test;
* cancel.
"""

from __future__ import annotations

import copy
import json
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from . import manual
from . import persistence as tp
from . import retest as rt

if TYPE_CHECKING:
    from pathlib import Path

    from .config import TunerConfig

FMAX_SLACK_MHZ = 25
DEFAULT_STEPS = 5


@dataclass
class Proven:
    """The tuned values in use and the clocks they were proven at."""

    offsets: dict[int, int] = field(default_factory=dict)
    fmax_mhz: float | None = None
    igpu_mhz: int | None = None
    snapshot: dict | None = None
    snapshot_id: int | None = None
    source: str = ""

    @property
    def tuned(self) -> bool:
        return any(v != 0 for v in self.offsets.values())


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def active_proven(db, results=None) -> Proven:
    """From the newest tested-setup snapshot (else the newest session's
    confirmed values and recorded limits). The iGPU clock comes from the
    snapshot, else the newest iGPU result."""
    out = Proven()
    if db is not None:
        row = tp.get_latest_snapshot(db)
        snap = rt.load_snapshot(row["snapshot_json"]) if row else None
        if snap is not None:
            out.offsets = rt.proven_offsets(snap)
            out.fmax_mhz = _num(snap.get("fmax_mhz"))
            ig = snap.get("igpu_clock_mhz")
            out.igpu_mhz = ig if isinstance(ig, int) and not isinstance(ig, bool) else None
            out.snapshot, out.snapshot_id = snap, row["id"]
            out.source = f"tested setup of session {row['session_id']}"
        else:
            session = tp.get_latest_session(db)
            if session is not None:
                for core, cs in tp.load_core_states(db, session.id).items():
                    v = manual.confirmed_value(cs)
                    if v is not None:
                        out.offsets[core] = v
                try:
                    lim = json.loads(session.limits_json) if session.limits_json else {}
                except ValueError:
                    lim = {}
                if isinstance(lim, dict):
                    out.fmax_mhz = _num(lim.get("fmax_mhz"))
                    ig = lim.get("igpu_clock_mhz")
                    out.igpu_mhz = ig if isinstance(ig, int) and not isinstance(ig, bool) else None
                out.source = f"session {session.id}"
    if out.igpu_mhz is None and results:
        gpus = [r for r in results if r.kind == "gpu" and not r.stock and r.proven_igpu_mhz]
        if gpus:
            out.igpu_mhz = max(gpus, key=lambda r: (r.created, r.id)).proven_igpu_mhz
    return out


def raise_reasons(proven: Proven, *, new_fmax: float | None = None, new_igpu: int | None = None) -> list[str]:
    """Why the new clock needs a decision; [] when it does not raise anything."""
    if not proven.tuned:
        return []
    out = []
    if new_fmax is not None and proven.fmax_mhz is not None and new_fmax > proven.fmax_mhz + FMAX_SLACK_MHZ:
        out.append(f"Fmax {new_fmax:g} MHz is above the {proven.fmax_mhz:g} MHz the tuned values were proven at")
    if new_igpu is not None and proven.igpu_mhz is not None and new_igpu > proven.igpu_mhz:
        out.append(f"iGPU clock {new_igpu} MHz is above the {proven.igpu_mhz} MHz the tuned values were proven at")
    return out


def backed_off(proven: Proven, steps: int, cores=None) -> dict[int, int]:
    return manual.back_off(proven.offsets, steps, cores)


def retest_spec(proven: Proven, backed: dict[int, int], cores, new_fmax: float | None = None) -> dict | None:
    """Re-test at the new clock from the backed-off values (None without a
    tested setup). Chosen cores start from their backed-off value and are
    confirmed; a raised Fmax re-tests every core (tuner.retest)."""
    if proven.snapshot is None:
        return None
    snap = proven.snapshot
    current = copy.deepcopy(snap)
    current["offsets"] = {str(c): v for c, v in sorted(backed.items())}
    if new_fmax is not None:
        current["fmax_mhz"] = float(new_fmax)
    plan = rt.plan_retest(snap, current)
    spec = rt.build_spec(plan, snap, [i.key for i in plan.items])
    # A core backed off to stock looks "not applied" to the planner; the
    # backed-off start must win for every chosen core regardless.
    chosen = set(backed) if cores is None else set(cores)
    for core in sorted(chosen & set(backed)):
        spec["starts"][str(core)] = backed[core]
        spec["confirm"].setdefault(str(core), {"workloads": None, "steps": None})
    if "backoff" not in spec["items"]:
        spec["items"].append("backoff")
    return spec


def deeper_config(cfg: TunerConfig, backed: dict[int, int]) -> TunerConfig:
    """A normal tune that searches deeper again from the backed-off values."""
    from .config import TunerConfig

    out = TunerConfig.from_json(cfg.to_json())
    out.start_offsets = {str(c): v for c, v in sorted(backed.items())}
    out.inherit_current = False
    return out


def mark_unproven(
    proven: Proven,
    *,
    new_fmax: float | None = None,
    new_igpu: int | None = None,
    results=None,
    db=None,
    base: Path | None = None,
) -> list[str]:
    """'Apply anyway': flag the tuned results as unproven at the new clock.
    Returns the result ids flagged."""
    from corecycler.profiles import results as res

    when = time.strftime("%Y-%m-%d %H:%M")
    flagged = []
    if new_fmax is not None and proven.snapshot_id is not None:
        rid = f"cpu-snap-{proven.snapshot_id}"
        note = f"Run at Fmax {new_fmax:g} MHz, above the proven {proven.fmax_mhz:g} MHz, without a re-test ({when})"
        if res.set_unproven(rid, note, base):
            flagged.append(rid)
    if new_igpu is not None:
        for r in results or []:
            if r.kind == "gpu" and not r.stock and r.proven_igpu_mhz and new_igpu > r.proven_igpu_mhz:
                note = f"Run at iGPU {new_igpu} MHz, above the proven {r.proven_igpu_mhz} MHz ({when})"
                if res.set_unproven(r.id, note, base):
                    flagged.append(r.id)
    if db is not None:
        session = tp.get_latest_session(db)
        if session is not None:
            what = f"Fmax {new_fmax:g} MHz" if new_fmax is not None else f"iGPU clock {new_igpu} MHz"
            tp.log_event(
                db, session.id, f"Clock raised to {what} without a re-test: values unproven", severity="warning"
            )
    return flagged
