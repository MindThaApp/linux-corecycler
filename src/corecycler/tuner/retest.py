"""Tested-setup snapshots and re-test planning.

When a tuning session finishes (every core confirmed and validation passed),
it stores a snapshot of what it proved: each core's offset, the clock and
power limits it ran under, the test recipe and the system it ran on.

``plan_retest`` compares that snapshot with the current state and lists only
the tests the differences call for. When unsure it tests more. A re-test
session starts every core from its proven value and runs only the chosen
tests; a failure backs off toward stock exactly like a normal tune.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from corecycler.engine.sequence import MIX_WORKLOAD_IDS, MIX_WORKLOAD_TOOL

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from corecycler.tuner.config import TunerConfig

SNAPSHOT_VERSION = 1

# Validation stage groups, in run order: "core" = S1-S3 (per-core with all
# offsets live, all-core, half-core), then S4 transitions, S5 spectrum,
# S6 memory, S7 soak.
STAGES: tuple[str, ...] = ("core", "transitions", "spectrum", "memory", "soak")
STAGE_NUMBERS: dict[str, tuple[int, ...]] = {
    "core": (1, 2, 3),
    "transitions": (4,),
    "spectrum": (5,),
    "memory": (6,),
    "soak": (7,),
}
STAGE_LABELS = {
    "core": "per-core, all-core and half-core",
    "transitions": "load transitions",
    "spectrum": "light-load spectrum",
    "memory": "memory load",
    "soak": "real-world soak",
}

# Snapshot fields each facet covers. When a suggested test is left unticked,
# its facets keep the OLD snapshot values, so the change shows up again next time.
FACET_FIELDS: dict[str, tuple[tuple[str, ...], ...]] = {
    "env": (("env", "bios"), ("env", "kernel"), ("env", "cpu_model")),
    "fmax": (("fmax_mhz",),),
    "power": (("power",),),
    "workloads": (("recipe", "workloads"),),
    "primary": (("recipe", "primary"),),
    "steps": (("recipe", "frequency_steps"),),
    "confirm_seconds": (("recipe", "confirm_slot_seconds"),),
    "hardening_seconds": (("recipe", "confirm_duration_seconds"),),
    "tiers": (("recipe", "hardening_tiers"),),
    "validation": (("recipe", "validate"),),
}


@dataclass(frozen=True, slots=True)
class RetestItem:
    """One suggested test. ``workloads``/``steps`` restrict the confirm slot
    (None = the full recipe); ``tiers`` are hardening tier indices; ``stages``
    are validation stage groups; ``start_offsets`` are user-edited values the
    cores start from instead of the proven ones."""

    key: str
    label: str
    cores: tuple[int, ...] = ()
    confirm: bool = False
    workloads: tuple[str, ...] | None = None
    steps: tuple[int, ...] | None = None
    tiers: tuple[int, ...] = ()
    stages: tuple[str, ...] = ()
    start_offsets: tuple[tuple[int, int], ...] = ()
    facets: tuple[str, ...] = ()
    seconds: int = 0


@dataclass(slots=True)
class RetestPlan:
    changes: list[str] = field(default_factory=list)
    items: list[RetestItem] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    full_retune: bool = False

    @property
    def nothing_to_test(self) -> bool:
        return not self.items

    def seconds(self, keys: Iterable[str] | None = None) -> int:
        chosen = None if keys is None else set(keys)
        return sum(i.seconds for i in self.items if chosen is None or i.key in chosen)


# ---------------------------------------------------------------------------
# Snapshot building
# ---------------------------------------------------------------------------


def primary_workload_id(backend: str, stress_mode: str, fft_preset: str) -> str:
    """Id of the configured (non-mixed) workload; mprime small FFT maps to the
    matching mix id because it is the same load."""
    mode, fft = stress_mode.upper(), fft_preset.upper()
    if backend == "mprime" and fft == "SMALL" and mode in ("SSE", "AVX2"):
        return f"mprime-{mode.lower()}"
    return f"{backend}:{mode}:{fft}"


def tested_workloads(cfg: TunerConfig, available: Callable[[str], bool] | None = None) -> list[str]:
    """The workloads a confirm slot really runs: the selected rotation members
    whose tool is installed, else the configured workload (as the engine does)."""
    if cfg.workload_mix:
        ids = [
            w
            for w in MIX_WORKLOAD_IDS
            if w in cfg.mix_workloads and (available is None or available(MIX_WORKLOAD_TOOL[w]))
        ]
        if ids:
            return ids
    return [primary_workload_id(cfg.backend, cfg.stress_mode, cfg.fft_preset)]


def recipe_from_config(cfg: TunerConfig, available: Callable[[str], bool] | None = None) -> dict:
    from corecycler.tuner.estimate import confirm_seconds

    return {
        "backend": cfg.backend,
        "stress_mode": cfg.stress_mode,
        "fft_preset": cfg.fft_preset,
        "primary": primary_workload_id(cfg.backend, cfg.stress_mode, cfg.fft_preset),
        "workloads": tested_workloads(cfg, available),
        "workload_mix": cfg.workload_mix,
        "mix_workloads": list(cfg.mix_workloads),
        "frequency_steps": list(cfg.frequency_steps),
        "frequency_step_seconds": cfg.frequency_step_seconds,
        "confirm_slot_seconds": confirm_seconds(cfg),
        "confirm_duration_seconds": cfg.confirm_duration_seconds,
        "search_duration_seconds": cfg.search_duration_seconds,
        "hardening_tiers": [dict(t) for t in cfg.hardening_tiers],
        "validate": {
            "auto": cfg.auto_validate,
            "transitions": cfg.validate_transitions,
            "spectrum": cfg.validate_spectrum,
            "memory": cfg.validate_memory,
            "soak": cfg.validate_soak,
            "duration": cfg.validate_duration_seconds,
            "spectrum_slot": cfg.spectrum_slot_seconds,
            "soak_duration": cfg.soak_duration_seconds,
        },
    }


def build_snapshot(
    cfg: TunerConfig,
    offsets: dict[int, int | None],
    *,
    env: dict,
    fmax_mhz: float | None,
    power: dict,
    available: Callable[[str], bool] | None = None,
) -> dict:
    """Snapshot-shaped dict. Also used for the CURRENT state (offsets = what is
    applied now; unreadable cores as None)."""
    return {
        "version": SNAPSHOT_VERSION,
        "offsets": {str(c): v for c, v in sorted(offsets.items())},
        "fmax_mhz": fmax_mhz,
        "power": dict(power),
        "recipe": recipe_from_config(cfg, available),
        "env": dict(env),
        "unvalidated": [],
    }


def current_environment(cpu_model: str) -> dict:
    """BIOS, kernel, CPU model, zensmu and app versions (read-only)."""
    from importlib.metadata import PackageNotFoundError, version

    from corecycler.history.context import read_bios_version
    from corecycler.power.zensmu import ZenSmu

    try:
        app = version("corecycler")
    except PackageNotFoundError:
        app = ""
    return {
        "bios": read_bios_version(),
        "kernel": os.uname().release,
        "cpu_model": cpu_model,
        "zensmu_version": ZenSmu().version(),
        "app_version": app,
    }


def read_limits() -> tuple[float | None, dict]:
    """(Fmax MHz, {stapm_w, slow_w, fast_w}) from ``zensmu pbo get`` and
    ``zensmu telemetry --json``; None for anything unreadable."""
    from corecycler.power.zensmu import ZenSmu

    zen = ZenSmu()
    pbo = zen.pbo_get()
    tel = zen.telemetry()
    power = {
        "stapm_w": tel.stapm_limit_w if tel else None,
        "slow_w": tel.slow_limit_w if tel else None,
        "fast_w": tel.fast_limit_w if tel else None,
    }
    return (pbo.fmax_mhz if pbo else None), power


def capture_setup(cpu_model: str) -> tuple[dict, float | None, dict]:
    """(env, fmax, power) of this machine right now."""
    fmax, power = read_limits()
    return current_environment(cpu_model), fmax, power


def current_state(
    cfg: TunerConfig,
    smu,
    cores: Iterable[int],
    cpu_model: str,
    *,
    available: Callable[[str], bool] | None = None,
    capture: Callable[[str], tuple[dict, float | None, dict]] = capture_setup,
) -> dict:
    """Snapshot-shaped dict of the current setup, with the CO values applied now."""
    cores = list(cores)
    offsets: dict[int, int | None] = dict.fromkeys(cores)
    if smu is not None:
        offsets.update(smu.get_co_offsets(cores))
    env, fmax, power = capture(cpu_model)
    return build_snapshot(cfg, offsets, env=env, fmax_mhz=fmax, power=power, available=available)


def load_snapshot(text: str) -> dict | None:
    """Parse a stored snapshot; None when unusable (fail closed: no plan)."""
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("offsets"), dict):
        return None
    if not isinstance(data.get("recipe"), dict):
        return None
    return data


def _offsets(snap: dict) -> dict[int, int | None]:
    out: dict[int, int | None] = {}
    for k, v in (snap.get("offsets") or {}).items():
        try:
            core = int(k)
        except (TypeError, ValueError):
            continue
        out[core] = v if isinstance(v, int) and not isinstance(v, bool) else None
    return out


def proven_offsets(snap: dict) -> dict[int, int]:
    return {c: v for c, v in _offsets(snap).items() if v is not None}


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------


def _tier_key(tier: dict) -> str:
    return json.dumps(tier, sort_keys=True)


def _steps(recipe: dict) -> list[int]:
    # No steps = the confirm slot runs at full clock, i.e. the 100 % step.
    return list(recipe.get("frequency_steps") or []) or [100]


def _enabled_stages(recipe: dict) -> list[str]:
    v = recipe.get("validate") or {}
    return ["core", *(s for s in STAGES[1:] if v.get(s, True))]


def _fmt(v) -> str:
    return "unknown" if v is None else f"{v:g}"


def _validation_seconds(recipe: dict, n: int, stages: Iterable[str]) -> int:
    v = recipe.get("validate") or {}
    vd = int(v.get("duration", 300))
    total = 0
    for s in stages:
        if s == "core":
            total += n * vd + vd + 2 * vd
        elif s in ("transitions", "memory"):
            total += vd
        elif s == "spectrum":
            total += n * int(v.get("spectrum_slot", 60))
        elif s == "soak":
            total += int(v.get("soak_duration", 1800))
    return total


def _confirm_slot(recipe: dict, steps: tuple[int, ...] | None) -> int:
    if steps is not None:
        per = int(recipe.get("frequency_step_seconds") or 0)
        return len(steps) * per if per else int(recipe.get("confirm_duration_seconds", 300))
    return int(recipe.get("confirm_slot_seconds", 300))


def plan_retest(snapshot: dict, current: dict) -> RetestPlan:
    """What changed since the tested setup, and the tests that cover it.

    Pure: both arguments are snapshot-shaped dicts (see build_snapshot);
    ``current["offsets"]`` holds the CO values applied now (None = unreadable).
    """
    plan = RetestPlan()
    old_r, new_r = snapshot.get("recipe") or {}, current.get("recipe") or {}
    old_env, new_env = snapshot.get("env") or {}, current.get("env") or {}
    proven = proven_offsets(snapshot)
    cores = tuple(sorted(proven))
    n = len(cores)
    tiers_all = tuple(range(len(new_r.get("hardening_tiers") or [])))
    hard_s = int(new_r.get("confirm_duration_seconds", 300))
    full_confirm_s = _confirm_slot(new_r, None)
    all_stages = _enabled_stages(new_r)
    val_stages: set[str] = set()
    val_facets: set[str] = set()

    def need_validation(stages: Iterable[str], *facets: str) -> None:
        val_stages.update(stages)
        val_facets.update(facets)

    def full_item(key: str, label: str, facets: tuple[str, ...]) -> RetestItem:
        return RetestItem(
            key=key,
            label=label,
            cores=cores,
            confirm=True,
            tiers=tiers_all,
            facets=facets,
            seconds=n * (full_confirm_s + len(tiers_all) * hard_s),
        )

    # --- CO values applied now vs proven ---------------------------------
    applied = {c: v for c, v in _offsets(current).items() if c in proven and v is not None}
    edited: dict[int, int] = {}
    if applied and all(v == 0 for v in applied.values()) and any(proven[c] != 0 for c in applied):
        plan.changes.append(
            "Curve Optimizer values are at stock right now (not applied, e.g. after a reboot); "
            "the re-test applies the tested values."
        )
    else:
        edited = {c: v for c, v in applied.items() if v != proven[c]}
    edit_items = []
    for c, v in sorted(edited.items()):
        plan.changes.append(f"Core {c}: applied value {v} differs from the tested {proven[c]}")
        edit_items.append(
            RetestItem(
                key=f"edit:{c}",
                label=f"Core {c}: confirm + hardening at {v} (tested value {proven[c]})",
                cores=(c,),
                confirm=True,
                tiers=tiers_all,
                start_offsets=((c, v),),
                facets=(),
                seconds=full_confirm_s + len(tiers_all) * hard_s,
            )
        )
        need_validation(all_stages, f"offset:{c}")
    for c in snapshot.get("unvalidated") or []:
        if c in proven:
            plan.changes.append(f"Core {c}: its value was never validated together with the other cores")
            need_validation(all_stages, f"offset:{c}")

    # --- Environment ------------------------------------------------------
    env_changed = [
        (label, old_env.get(key, ""), new_env.get(key, ""))
        for key, label in (("bios", "BIOS version"), ("cpu_model", "CPU model"), ("kernel", "Kernel"))
        if old_env.get(key, "") != new_env.get(key, "")
    ]
    for label, a, b in env_changed:
        plan.changes.append(f"{label}: {a or 'unknown'} -> {b or 'unknown'}")
    for key, label in (("zensmu_version", "zensmu version"), ("app_version", "App version")):
        if old_env.get(key, "") != new_env.get(key, ""):
            plan.changes.append(
                f"{label}: {old_env.get(key) or 'unknown'} -> {new_env.get(key) or 'unknown'} (nothing to test)"
            )

    if env_changed:
        plan.full_retune = True
        plan.warnings.append(
            "The BIOS, CPU or kernel changed, so the tested values may not hold at all. "
            "A full new tune (Start tuning) is recommended. The re-test below re-proves every "
            "core from its tested value with the full recipe and backs off where it fails."
        )
        plan.items.append(
            full_item("full", "All cores: confirm + every hardening tier (full recipe)", tuple(FACET_FIELDS))
        )
        plan.items.extend(edit_items)
        need_validation(all_stages, *FACET_FIELDS)
        _add_validation(plan, new_r, n, val_stages, val_facets)
        return plan

    # --- Fmax -------------------------------------------------------------
    of, nf = snapshot.get("fmax_mhz"), current.get("fmax_mhz")
    if of != nf:
        if of is None or nf is None or nf > of:
            why = "raised" if of is not None and nf is not None else "could not be compared"
            plan.changes.append(f"Fmax {why}: {_fmt(of)} -> {_fmt(nf)} MHz")
            plan.items.append(full_item("fmax", f"All cores: confirm + hardening (Fmax {why})", ("fmax",)))
        else:
            plan.changes.append(f"Fmax lowered: {_fmt(of)} -> {_fmt(nf)} MHz")
        need_validation(all_stages, "fmax")

    # --- Power limits -------------------------------------------------------
    op, np_ = snapshot.get("power") or {}, current.get("power") or {}
    diffs = [
        f"{label} {_fmt(op.get(k))} -> {_fmt(np_.get(k))} W"
        for k, label in (("stapm_w", "STAPM"), ("slow_w", "Slow"), ("fast_w", "Fast"))
        if op.get(k) != np_.get(k)
    ]
    if diffs:
        plan.changes.append("Power limits changed: " + ", ".join(diffs))
        need_validation(all_stages, "power")

    plan.items.extend(edit_items)

    # --- Workloads ----------------------------------------------------------
    old_w, new_w = list(old_r.get("workloads") or []), list(new_r.get("workloads") or [])
    added = [w for w in new_w if w not in old_w]
    removed = [w for w in old_w if w not in new_w]
    if added:
        plan.changes.append("Workloads added: " + ", ".join(added))
        restrict = None if len(added) == len(new_w) else tuple(added)
        plan.items.append(
            RetestItem(
                key="workloads",
                label=("All cores: confirm with only " if restrict else "All cores: confirm with ") + ", ".join(added),
                cores=cores,
                confirm=True,
                workloads=restrict,
                facets=("workloads",),
                seconds=n * full_confirm_s,
            )
        )
    if removed:
        plan.changes.append("Workloads removed: " + ", ".join(removed) + " (nothing to test)")
    if old_r.get("primary") != new_r.get("primary"):
        plan.changes.append(f"Main workload: {old_r.get('primary')} -> {new_r.get('primary')}")
        need_validation(all_stages, "primary")

    # --- Clock steps ----------------------------------------------------------
    old_s, new_s = _steps(old_r), _steps(new_r)
    added_s = [p for p in new_s if p not in old_s]
    removed_s = [p for p in old_s if p not in new_s]
    if added_s:
        plan.changes.append("Clock steps added: " + ", ".join(f"{p} %" for p in added_s))
        restrict_s = None if len(added_s) == len(new_s) else tuple(added_s)
        plan.items.append(
            RetestItem(
                key="steps",
                label="All cores: confirm at only " + ", ".join(f"{p} %" for p in added_s) + " clock",
                cores=cores,
                confirm=True,
                steps=restrict_s,
                facets=("steps",),
                seconds=n * _confirm_slot(new_r, restrict_s),
            )
        )
    if removed_s:
        plan.changes.append("Clock steps removed: " + ", ".join(f"{p} %" for p in removed_s) + " (nothing to test)")

    # --- Durations ----------------------------------------------------------
    if int(new_r.get("confirm_slot_seconds", 0)) > int(old_r.get("confirm_slot_seconds", 0)):
        plan.changes.append(
            f"Confirm slot longer: {old_r.get('confirm_slot_seconds')} -> {new_r.get('confirm_slot_seconds')} s"
        )
        plan.items.append(
            RetestItem(
                key="confirm_seconds",
                label="All cores: confirm again (longer confirm)",
                cores=cores,
                confirm=True,
                facets=("confirm_seconds",),
                seconds=n * full_confirm_s,
            )
        )
    if tiers_all and int(new_r.get("confirm_duration_seconds", 0)) > int(old_r.get("confirm_duration_seconds", 0)):
        plan.changes.append(f"Hardening slot longer: {old_r.get('confirm_duration_seconds')} -> {hard_s} s")
        plan.items.append(
            RetestItem(
                key="hardening_seconds",
                label="All cores: every hardening tier again (longer slot)",
                cores=cores,
                tiers=tiers_all,
                facets=("hardening_seconds",),
                seconds=n * len(tiers_all) * hard_s,
            )
        )

    # --- Hardening tiers ------------------------------------------------------
    old_t = {_tier_key(t) for t in old_r.get("hardening_tiers") or []}
    new_tiers = new_r.get("hardening_tiers") or []
    added_t = tuple(i for i, t in enumerate(new_tiers) if _tier_key(t) not in old_t)
    if added_t:
        names = ", ".join(_tier_label(new_tiers[i]) for i in added_t)
        plan.changes.append("Hardening tiers added: " + names)
        plan.items.append(
            RetestItem(
                key="tiers",
                label="All cores: hardening with only " + names,
                cores=cores,
                tiers=added_t,
                facets=("tiers",),
                seconds=n * len(added_t) * hard_s,
            )
        )
    new_keys = {_tier_key(t) for t in new_tiers}
    removed_t = [t for t in old_r.get("hardening_tiers") or [] if _tier_key(t) not in new_keys]
    if removed_t:
        plan.changes.append(
            "Hardening tiers removed: " + ", ".join(_tier_label(t) for t in removed_t) + " (nothing to test)"
        )

    # --- Validation settings --------------------------------------------------
    ov, nv = old_r.get("validate") or {}, new_r.get("validate") or {}
    if nv.get("auto", True) and not ov.get("auto", True):
        plan.changes.append("Multi-core validation turned on")
        need_validation(all_stages, "validation")
    for s in STAGES[1:]:
        if nv.get(s) and not ov.get(s):
            plan.changes.append(f"Validation stage turned on: {STAGE_LABELS[s]}")
            need_validation([s], "validation")
    if int(nv.get("duration", 0)) > int(ov.get("duration", 0)):
        plan.changes.append(f"Validation slot longer: {ov.get('duration')} -> {nv.get('duration')} s")
        need_validation([s for s in ("core", "transitions", "memory") if s in all_stages], "validation")
    if "spectrum" in all_stages and int(nv.get("spectrum_slot", 0)) > int(ov.get("spectrum_slot", 0)):
        plan.changes.append(f"Spectrum slot longer: {ov.get('spectrum_slot')} -> {nv.get('spectrum_slot')} s")
        need_validation(["spectrum"], "validation")
    if "soak" in all_stages and int(nv.get("soak_duration", 0)) > int(ov.get("soak_duration", 0)):
        plan.changes.append(f"Soak longer: {ov.get('soak_duration')} -> {nv.get('soak_duration')} s")
        need_validation(["soak"], "validation")

    _add_validation(plan, new_r, n, val_stages, val_facets)
    return plan


def _tier_label(tier: dict) -> str:
    label = f"{tier.get('backend')} {tier.get('stress_mode')} {tier.get('fft_preset')}"
    return label + (" spectrum" if tier.get("profile") == "spectrum" else "")


def _add_validation(plan: RetestPlan, recipe: dict, n: int, stages: set[str], facets: set[str]) -> None:
    if not stages or n < 2:  # one core has nothing to cross-validate
        return
    ordered = tuple(s for s in STAGES if s in stages)
    plan.items.append(
        RetestItem(
            key="validation",
            label="Validation: " + ", ".join(STAGE_LABELS[s] for s in ordered),
            stages=ordered,
            facets=tuple(sorted(facets)),
            seconds=_validation_seconds(recipe, n, ordered),
        )
    )


# ---------------------------------------------------------------------------
# From a chosen plan to a re-test session, and back to a new snapshot
# ---------------------------------------------------------------------------


def build_spec(plan: RetestPlan, snapshot: dict, chosen: Iterable[str]) -> dict:
    """The re-test session's work list from the ticked items.

    Per core, a confirm restricted to new workloads and one restricted to new
    clock steps together become a full confirm (the new workloads were never
    run at any step); any full confirm wins over a restriction.
    """
    keys = set(chosen)
    picked = [i for i in plan.items if i.key in keys]
    confirm: dict[int, dict] = {}
    tiers: dict[int, set[int]] = {}
    stages: set[str] = set()
    starts: dict[int, int] = {}
    for item in picked:
        for c in item.cores:
            if item.confirm:
                confirm[c] = _merge_confirm(confirm.get(c), item.workloads, item.steps)
            if item.tiers:
                tiers.setdefault(c, set()).update(item.tiers)
        stages.update(item.stages)
        starts.update(dict(item.start_offsets))
    unticked = [i for i in plan.items if i.key not in keys]
    return {
        "carried": {str(c): v for c, v in proven_offsets(snapshot).items()},
        "starts": {str(c): v for c, v in starts.items()},
        "confirm": {str(c): v for c, v in sorted(confirm.items())},
        "tiers": {str(c): sorted(v) for c, v in sorted(tiers.items())},
        "stages": [s for s in STAGES if s in stages],
        "items": [i.key for i in picked],
        "unticked_facets": sorted({f for i in unticked for f in i.facets}),
        "previous": snapshot,
    }


def _merge_confirm(existing: dict | None, workloads, steps) -> dict:
    new = {
        "workloads": list(workloads) if workloads is not None else None,
        "steps": list(steps) if steps is not None else None,
    }
    if existing is None:
        return new
    full = {"workloads": None, "steps": None}
    if existing == full or new == full:
        return full
    if existing["workloads"] is not None and new["workloads"] is not None:
        ids = set(existing["workloads"]) | set(new["workloads"])
        return {"workloads": [w for w in MIX_WORKLOAD_IDS if w in ids], "steps": None}
    if existing["steps"] is not None and new["steps"] is not None:
        return {"workloads": None, "steps": sorted(set(existing["steps"]) | set(new["steps"]), reverse=True)}
    return full


def load_spec(text: str) -> dict | None:
    """Parse a session's retest_json; None for a normal session or an unusable value."""
    if not text:
        return None
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def spec_int_map(spec: dict, key: str) -> dict[int, object]:
    out: dict[int, object] = {}
    raw = spec.get(key)
    if not isinstance(raw, dict):
        return out
    for k, v in raw.items():
        try:
            out[int(k)] = v
        except (TypeError, ValueError):
            continue
    return out


def carry_forward(new: dict, spec: dict) -> dict:
    """The snapshot a finished re-test writes: the current setup, except that
    what an unticked test would have covered keeps its previous values, and
    cores whose changed value skipped validation are marked unvalidated."""
    old = spec.get("previous") or {}
    out = json.loads(json.dumps(new))
    unvalidated = set()
    for facet in spec.get("unticked_facets") or []:
        if facet.startswith("offset:"):
            try:
                unvalidated.add(int(facet.split(":", 1)[1]))
            except ValueError:
                continue
            continue
        for path in FACET_FIELDS.get(facet, ()):
            src, dst = old, out
            for part in path[:-1]:
                src = src.get(part) or {}
                dst = dst.setdefault(part, {})
            dst[path[-1]] = json.loads(json.dumps(src.get(path[-1])))
    out["unvalidated"] = sorted(unvalidated)
    return out
