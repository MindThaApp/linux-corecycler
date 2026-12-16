"""Workload profiles: a CPU result + iGPU result + clocks + power limits.

``check`` says whether a profile stays inside what was proven stable,
``plan_apply`` orders the hardware writes safely, ``apply`` runs them through
the ZenSMU write door (and the iGPU clock helper) with rollback on failure.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from corecycler.config.paths import atomic_write
from corecycler.power import cpu_online, fmax_floor, os_power_mode
from corecycler.power.zensmu import (
    APU_MODES,
    CO_RESET,
    ROLLBACK,
    ZenSmu,
    apu_set_args,
    co_set_args,
    pbo_set_args,
)
from corecycler.profiles.results import STOCK_CPU, STOCK_GPU, TuningResult, find_result, list_results, profiles_dir

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from corecycler.engine.freq_cap import FreqCapper
    from corecycler.power.igpu_clock import IgpuClock

log = logging.getLogger(__name__)

WORKLOADS_NAME = "workloads.json"
MAX_LIMITS = (140, 140, 160)

DEFAULT_RULES = [
    {"pattern": "Cities2.exe", "profile": "Game CPU-heavy"},
    {"pattern": "lm-studio|llama-server", "profile": "AI GPU"},
]


@dataclass
class WorkloadProfile:
    name: str
    cpu_result: str = STOCK_CPU
    gpu_result: str = STOCK_GPU
    fmax_mhz: int = 4800
    igpu_max_mhz: int | None = None  # None = automatic (card maximum)
    stapm_w: int = 45
    slow_w: int = 45
    fast_w: int = 55
    mode: str | None = None
    flat_power: bool = False
    cores: str = "all"  # one of cpu_online.MODES
    os_power_mode: str | None = None  # power-profiles-daemon mode; None = leave as is

    def limits(self) -> tuple[int, int, int]:
        """(stapm, slow, fast); a flat profile uses the STAPM value for all three."""
        if self.flat_power:
            return self.stapm_w, self.stapm_w, self.stapm_w
        return self.stapm_w, self.slow_w, self.fast_w


def _preset(name: str, fmax: int, igpu: int | None, limits: tuple[int, int, int], flat: bool = False, **kw):
    return WorkloadProfile(
        name,
        fmax_mhz=fmax,
        igpu_max_mhz=igpu,
        stapm_w=limits[0],
        slow_w=limits[1],
        fast_w=limits[2],
        flat_power=flat,
        **kw,
    )


def seed_profiles() -> list[WorkloadProfile]:
    return [
        _preset("Game GPU-heavy", 4200, 2900, (120, 120, 120), True),
        _preset("Game CPU-heavy", 4800, 2400, (120, 120, 120), True),
        _preset("AI GPU", 3500, None, (120, 120, 120), True),
        _preset("AI CPU", 4800, 1500, (120, 120, 140)),
        _preset("Quiet", 3800, 1800, (45, 45, 55), mode="power-saving"),
        _preset("Max", 4800, None, MAX_LIMITS),
    ]


# --- store ----------------------------------------------------------------


def _path(base: Path | None) -> Path:
    return (base or profiles_dir()) / WORKLOADS_NAME


def _clean_profile(raw: object) -> WorkloadProfile | None:
    if not isinstance(raw, dict) or not isinstance(raw.get("name"), str) or not raw["name"].strip():
        return None
    known = WorkloadProfile.__dataclass_fields__
    try:
        prof = WorkloadProfile(**{k: v for k, v in raw.items() if k in known})
    except TypeError:
        return None
    if prof.cores not in cpu_online.MODES:
        log.warning("profile %r has unknown cores %r; using all", prof.name, prof.cores)
        prof.cores = "all"
    if prof.os_power_mode not in (None, *os_power_mode.MODES):
        log.warning("profile %r has unknown OS power mode %r; ignoring", prof.name, prof.os_power_mode)
        prof.os_power_mode = None
    return prof


def default_autoswitch() -> dict:
    return {"enabled": False, "rules": [dict(r) for r in DEFAULT_RULES], "default": "Quiet"}


def load_store(base: Path | None = None) -> dict:
    """Profiles + auto-switch config; seeds the presets on first run only."""
    path = _path(base)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        data = None
    except ValueError:
        # Unreadable file: keep it untouched and work from a blank in-memory store.
        log.warning("%s is not valid JSON; leaving it as is", path)
        return {"seeded": True, "profiles": [], "autoswitch": default_autoswitch(), "broken": True}
    if not isinstance(data, dict):
        data = {"seeded": False}
    if not isinstance(data.get("autoswitch"), dict):
        data["autoswitch"] = default_autoswitch()
    if not isinstance(data.get("profiles"), list):
        data["profiles"] = []
    if not data.get("seeded"):
        data["profiles"] = [asdict(p) for p in seed_profiles()]
        data["seeded"] = True
        save_store(data, base)
    return data


def save_store(data: dict, base: Path | None = None) -> None:
    if data.get("broken"):
        raise OSError("workloads file is unreadable; not overwriting it")
    path = _path(base)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, json.dumps({k: v for k, v in data.items() if k != "broken"}, indent=2))


def list_profiles(base: Path | None = None) -> list[WorkloadProfile]:
    return [p for p in (_clean_profile(r) for r in load_store(base)["profiles"]) if p]


def get_profile(name: str, base: Path | None = None) -> WorkloadProfile | None:
    return next((p for p in list_profiles(base) if p.name == name), None)


def add_profile(profile: WorkloadProfile, base: Path | None = None) -> None:
    """Add a profile; a name already in use is an error (never overwrites)."""
    data = load_store(base)
    name = profile.name.strip()
    if not name:
        raise ValueError("A profile needs a name")
    if any(isinstance(r, dict) and r.get("name") == name for r in data["profiles"]):
        raise ValueError(f"A profile named {name!r} already exists")
    profile.name = name
    data["profiles"].append(asdict(profile))
    save_store(data, base)


def update_profile(old_name: str, profile: WorkloadProfile, base: Path | None = None) -> None:
    """Replace exactly the profile called ``old_name`` (a rename must stay unique)."""
    data = load_store(base)
    new = profile.name.strip()
    names = [r.get("name") if isinstance(r, dict) else None for r in data["profiles"]]
    if old_name not in names:
        raise KeyError(old_name)
    if new != old_name and new in names:
        raise ValueError(f"A profile named {new!r} already exists")
    profile.name = new
    data["profiles"][names.index(old_name)] = asdict(profile)
    if new != old_name:
        auto = data["autoswitch"]
        for r in auto.get("rules", []):
            if isinstance(r, dict) and r.get("profile") == old_name:
                r["profile"] = new
        if auto.get("default") == old_name:
            auto["default"] = new
    save_store(data, base)


def delete_profile(name: str, base: Path | None = None) -> bool:
    """Remove one profile. Only called from an explicit, confirmed user action."""
    data = load_store(base)
    keep = [r for r in data["profiles"] if not (isinstance(r, dict) and r.get("name") == name)]
    if len(keep) == len(data["profiles"]):
        return False
    data["profiles"] = keep
    save_store(data, base)
    return True


def duplicate_profile(name: str, base: Path | None = None) -> WorkloadProfile:
    src = get_profile(name, base)
    if src is None:
        raise KeyError(name)
    taken = {p.name for p in list_profiles(base)}
    n = 2
    while f"{name} ({n})" in taken:
        n += 1
    copy = WorkloadProfile(**{**asdict(src), "name": f"{name} ({n})"})
    add_profile(copy, base)
    return copy


# --- proof ----------------------------------------------------------------


@dataclass(frozen=True)
class ProofStatus:
    proven: bool
    reasons: tuple[str, ...] = ()

    @property
    def label(self) -> str:
        return "Proven" if self.proven else "Unproven"


def check(profile: WorkloadProfile, results: Iterable[TuningResult], card_max_mhz: int | None = None) -> ProofStatus:
    """Proven iff the clocks stay within what the chosen results proved.

    Stock results are always fine. An automatic iGPU cap counts as the card
    maximum, so it needs ``card_max_mhz`` to be judged against a tuned result.
    """
    results = list(results)
    reasons: list[str] = []
    cpu = find_result(results, profile.cpu_result)
    if cpu is None:
        reasons.append(f"CPU result {profile.cpu_result!r} not found")
    elif not cpu.stock:
        if cpu.proven_fmax_mhz is None:
            reasons.append(f"CPU result {cpu.name!r} has no proven clock")
        elif profile.fmax_mhz > cpu.proven_fmax_mhz:
            reasons.append(f"Fmax {profile.fmax_mhz} MHz is above the proven {cpu.proven_fmax_mhz:g} MHz")
    gpu = find_result(results, profile.gpu_result)
    if gpu is None:
        reasons.append(f"GPU result {profile.gpu_result!r} not found")
    elif not gpu.stock:
        cap = profile.igpu_max_mhz if profile.igpu_max_mhz is not None else card_max_mhz
        if gpu.proven_igpu_mhz is None:
            reasons.append(f"GPU result {gpu.name!r} has no proven clock")
        elif cap is None:
            reasons.append("Automatic iGPU clock cannot be checked: card maximum unknown")
        elif cap > gpu.proven_igpu_mhz:
            what = "iGPU cap" if profile.igpu_max_mhz is not None else "Automatic iGPU maximum"
            reasons.append(f"{what} {cap} MHz is above the proven {gpu.proven_igpu_mhz} MHz")
    return ProofStatus(not reasons, tuple(reasons))


# --- plan -----------------------------------------------------------------


@dataclass(frozen=True)
class CurrentState:
    """What the hardware runs now; None = unknown (treated as 'might be lower')."""

    fmax_mhz: float | None = None
    igpu_max_mhz: int | None = None  # the cap in force (card maximum when automatic)
    limits: tuple[int, int, int] | None = None


@dataclass(frozen=True)
class Step:
    label: str
    argv: tuple[str, ...] | None = None  # a zensmu write
    igpu: tuple | None = None  # ("set_max", mhz) | ("reset",)
    cores: str | None = None  # a cpu_online mode
    os_mode: str | None = None  # a power-profiles-daemon mode
    fmax: int | None = None  # the requested Fmax (written through fmax_floor)


@dataclass(frozen=True)
class Plan:
    steps: tuple[Step, ...] = ()
    refused: str | None = None
    proof: ProofStatus = field(default_factory=lambda: ProofStatus(True))


def _rising(new: float | None, cur: float | None) -> bool:
    """True when the clock may go up (unknown current counts as 'may go up')."""
    return new is None or cur is None or new > cur


def plan_apply(
    profile: WorkloadProfile,
    results: Iterable[TuningResult],
    current: CurrentState | None = None,
    allow_unproven: bool = False,
    card_max_mhz: int | None = None,
    cpu_base: Path | None = None,
) -> Plan:
    """Ordered writes. Lowering a clock: clock first, then its CO. Raising: CO
    first, then the clock, so deep CO never meets a higher clock. Limits are
    lowered before everything, raised after everything."""
    results = list(results)
    cur = current or CurrentState()
    proof = check(profile, results, card_max_mhz)
    if not proof.proven and not allow_unproven:
        return Plan(refused="Unproven: " + "; ".join(proof.reasons), proof=proof)
    if profile.mode is not None and profile.mode not in APU_MODES:
        return Plan(refused=f"Mode must be one of {', '.join(APU_MODES)}", proof=proof)
    limits = profile.limits()
    err = ZenSmu.validate_limits(*limits)
    if err:
        return Plan(refused=err, proof=proof)
    if profile.cores not in cpu_online.MODES:
        return Plan(refused=f"Cores must be one of {', '.join(cpu_online.MODES)}", proof=proof)
    cpu = find_result(results, profile.cpu_result)
    gpu = find_result(results, profile.gpu_result)
    if cpu is None or gpu is None:
        return Plan(refused="A chosen tuning result no longer exists", proof=proof)

    # CPU domain
    fmax_step = None
    if cur.fmax_mhz is None or cur.fmax_mhz != profile.fmax_mhz:
        # Below the firmware floor: the SMU takes the floor and a Linux clock
        # limit holds the requested value (corecycler.power.fmax_floor).
        smu, limit = fmax_floor.split(profile.fmax_mhz, fmax_floor.floor_mhz())
        label = f"Set Fmax to {profile.fmax_mhz} MHz" + (
            f" (firmware floor {smu} MHz plus Linux clock limit {limit} MHz)" if limit else ""
        )
        fmax_step = Step(label, tuple(pbo_set_args({"fmax": smu})), fmax=profile.fmax_mhz)
    cpu_offsets = {int(k): v for k, v in cpu.offsets.items() if k.lstrip("-").isdigit()}
    if cpu.stock or not cpu_offsets:
        co_cpu = Step("Reset core offsets to stock", tuple(CO_RESET))
    else:
        co_cpu = Step(f"Set {len(cpu_offsets)} core offsets", tuple(co_set_args(per_core=cpu_offsets)))
    cpu_raise = _rising(profile.fmax_mhz, cur.fmax_mhz)
    cpu_steps = [co_cpu, fmax_step] if cpu_raise else [fmax_step, co_cpu]

    # GPU domain
    target = profile.igpu_max_mhz
    if target is None:
        clock_step = Step("iGPU clock back to automatic", igpu=("reset",))
        gpu_raise = _rising(card_max_mhz, cur.igpu_max_mhz)
    else:
        clock_step = Step(f"Set iGPU max clock to {target} MHz", igpu=("set_max", target))
        gpu_raise = _rising(target, cur.igpu_max_mhz)
    igpu_co = gpu.offsets.get("igpu", 0) if not gpu.stock else 0
    co_gpu = Step(f"Set iGPU offset to {igpu_co}", tuple(co_set_args(igpu=igpu_co)))
    gpu_steps = [co_gpu, clock_step] if gpu_raise else [clock_step, co_gpu]

    limit_step = Step(
        f"Set power limits {limits[0]}/{limits[1]}/{limits[2]} W" + (f", mode {profile.mode}" if profile.mode else ""),
        tuple(apu_set_args({"stapm": limits[0], "slow": limits[1], "fast": limits[2], "mode": profile.mode})),
    )
    limits_raise = cur.limits is None or any(n > o for n, o in zip(limits, cur.limits, strict=True))
    body = [s for s in (*cpu_steps, *gpu_steps) if s is not None]
    steps = [*body, limit_step] if limits_raise else [limit_step, *body]
    cbase = cpu_base or cpu_online.SYS_CPU
    if profile.cores != "all" or not cpu_online.current_state(cbase).all_online:
        steps.append(Step(cpu_online.describe(profile.cores, cbase), cores=profile.cores))
    if profile.os_power_mode is not None:
        label = f"Set OS power mode to {os_power_mode.LABELS[profile.os_power_mode]}"
        steps.append(Step(label, os_mode=profile.os_power_mode))
    return Plan(tuple(steps), None, proof)


# --- apply ----------------------------------------------------------------


@dataclass
class ApplyReport:
    ok: bool
    message: str
    done: list[str] = field(default_factory=list)
    previews: list[str] = field(default_factory=list)
    rolled_back: bool = False


def default_is_tuning() -> bool:
    """True when a live process holds the tuner lock (read-only probe)."""
    from corecycler.service import LOCK_NAME, state_dir

    try:
        first = (state_dir() / LOCK_NAME).read_text().split("\n", 1)[0].strip()
    except OSError:
        return False
    return first.isdigit() and Path("/proc", first).exists()


def _extreme(argv, allow_extreme: bool) -> bool:
    """Power limits pass zensmu's generic 100 W guard: the app bounds watts
    itself (MIN_WATTS-MAX_WATTS) and the firmware clamps to the board."""
    return allow_extreme or (len(argv) > 0 and argv[0] == "apu")


def apply(
    profile: WorkloadProfile,
    zensmu: ZenSmu,
    igpu: IgpuClock,
    results: Iterable[TuningResult] | None = None,
    *,
    preview: bool = True,
    allow_unproven: bool = False,
    allow_extreme: bool = False,
    is_tuning: Callable[[], bool] | None = None,
    current: CurrentState | None = None,
    card_max_mhz: int | None = None,
    cpu_base: Path | None = None,
    capper: FreqCapper | None = None,
) -> ApplyReport:
    """Preview (optional) then write each step; on the first failure roll back."""
    if (is_tuning or default_is_tuning)():
        return ApplyReport(False, "A tuning session is running; profiles cannot be applied now")
    results = list_results() if results is None else list(results)
    plan = plan_apply(profile, results, current, allow_unproven, card_max_mhz, cpu_base)
    if plan.refused:
        return ApplyReport(False, plan.refused)
    report = ApplyReport(True, "")
    if preview:
        for s in plan.steps:
            if s.argv is None:
                continue
            ok, text = zensmu.run_write(list(s.argv), allow_extreme=_extreme(s.argv, allow_extreme), preview=True)
            report.previews.append(f"{s.label}: {text}")
            if not ok:
                report.ok = False
                report.message = f"Preview failed ({s.label}): {text}; nothing was changed"
                return report
    for s in plan.steps:
        if s.os_mode is not None:  # last step; no firmware rollback for a failed OS mode
            ok, text = os_power_mode.set_mode(s.os_mode)
            if not ok:
                report.ok = False
                report.message = f"{s.label} failed: {text}"
                return report
            report.done.append(s.label)
            continue
        if s.cores is not None:
            cr = cpu_online.apply_mode(s.cores, cpu_base or cpu_online.SYS_CPU)
            if not cr.ok:
                report.ok = False
                report.message = f"{s.label} failed: {cr.message}"
                return report
            report.done.append(s.label)
            continue
        if s.fmax is not None:
            r = fmax_floor.apply_fmax(zensmu, s.fmax, capper, allow_extreme=allow_extreme)
            ok, text = r.ok, r.message
        elif s.argv is not None:
            ok, text = zensmu.run_write(list(s.argv), allow_extreme=_extreme(s.argv, allow_extreme))
        elif s.igpu and s.igpu[0] == "set_max":
            ok, text = igpu.set_max(s.igpu[1])
        else:
            ok, text = igpu.reset()
        if not ok:
            rb_ok, _ = zensmu.run_write(list(ROLLBACK), allow_extreme=allow_extreme)
            ig_ok, _ = igpu.reset()
            # A Linux clock limit set by this apply must not outlive its Fmax.
            rb_ok = fmax_floor.sync(zensmu, capper) and rb_ok
            report.ok = False
            report.rolled_back = rb_ok and ig_ok
            report.message = f"{s.label} failed: {text}. " + (
                "Rolled back." if report.rolled_back else "Rollback was incomplete; check the Power & Clocks tab."
            )
            return report
        report.done.append(s.label)
    report.message = f"Applied {profile.name}"
    return report


# --- CLI helpers ----------------------------------------------------------


def current_state(zensmu: ZenSmu, igpu: IgpuClock) -> tuple[CurrentState, int | None]:
    """(current clocks/limits, iGPU card maximum), unreadable parts as None."""
    pbo = zensmu.pbo_get()
    tel = zensmu.telemetry()
    st = igpu.read()
    limits = None
    if tel and None not in (tel.stapm_limit_w, tel.slow_limit_w, tel.fast_limit_w):
        limits = (round(tel.stapm_limit_w), round(tel.slow_limit_w), round(tel.fast_limit_w))
    cap = st.od_max if st else None
    return CurrentState(pbo.fmax_mhz if pbo else None, cap, limits), (st.range_max if st else None)


def cli_list() -> int:
    from corecycler.power.igpu_clock import IgpuClock

    results = list_results()
    st = IgpuClock().read()
    card = st.range_max if st else None
    for p in list_profiles():
        st = check(p, results, card)
        print(f"{p.name}: {st.label}" + ("" if st.proven else " (" + "; ".join(st.reasons) + ")"))
    return 0


def cli_apply(name: str, allow_unproven: bool = False) -> int:
    """Apply a stored profile by name; exit code 0 on success."""
    prof = get_profile(name)
    if prof is None:
        print(f"No profile named {name!r}")
        return 2
    from corecycler.power.igpu_clock import IgpuClock

    zen, ig = ZenSmu(), IgpuClock()
    cur, card = current_state(zen, ig)
    rep = apply(prof, zen, ig, list_results(), allow_unproven=allow_unproven, current=cur, card_max_mhz=card)
    print(rep.message)
    return 0 if rep.ok else 1
