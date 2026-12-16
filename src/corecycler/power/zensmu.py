"""Thin wrapper around the separately installed ``zensmu`` CLI.

Only the documented CLI is used (list argv, no shell, always a timeout).
Telemetry never raises; limit writes report ``(ok, message)``.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

BIN_ENV = "CORECYCLER_ZENSMU_BIN"
MIN_WATTS = 15
MAX_WATTS = 200
TELEMETRY_TIMEOUT_S = 5
SET_TIMEOUT_S = 30
READ_TIMEOUT_S = 10
APU_MODES = ("max-performance", "power-saving")
CAP_NAMES = (
    "curve_optimizer_read",
    "curve_optimizer_write",
    "igpu_co",
    "curve_shaper",
    "pbo_limits",
    "pbo_scalar",
    "fmax_boost_limit",
    "fused_factory_limits",
    "apu_dptc",
)
SHAPER_TIERS = ("min", "low", "med", "high", "max")
SHAPER_BANDS = ("low", "med", "high")
# CO limits when ``zensmu info`` gives none (zensmu's own bounds on Zen 4/5).
DEFAULT_CO_BOUNDS = (-50, 50)
# The profile zensmu applies at boot once persistence is enabled.
ACTIVE_PROFILE = Path("/etc/zensmu/active.toml")
# ZenWatt's settings file beside a profile TOML (corecycler.power.zenwatt_profile).
SIDECAR_SUFFIX = ".zenwatt.json"


@dataclass(frozen=True)
class PowerReading:
    stapm_w: float | None = None
    stapm_limit_w: float | None = None
    fast_w: float | None = None
    fast_limit_w: float | None = None
    slow_w: float | None = None
    slow_limit_w: float | None = None
    tctl_c: float | None = None
    apu_slow_limit_w: float | None = None


def _num(data: dict, key: str) -> float | None:
    v = data.get(key)
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return float(v)


def parse_telemetry(text: str) -> PowerReading | None:
    """Parse ``zensmu telemetry --json`` output; None when unusable."""
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    return PowerReading(
        stapm_w=_num(data, "stapm_value_w"),
        stapm_limit_w=_num(data, "stapm_limit_w"),
        fast_w=_num(data, "ppt_value_w"),
        fast_limit_w=_num(data, "ppt_limit_w"),
        slow_w=_num(data, "slow_value_w"),
        slow_limit_w=_num(data, "slow_limit_w"),
        tctl_c=_num(data, "tctl_value_c"),
        apu_slow_limit_w=_num(data, "apu_slow_limit_w"),
    )


class ZenSmu:
    def __init__(self, binary: str | None = None, dry_run: bool = False) -> None:
        self._binary = binary
        self.dry_run = dry_run
        self._caps: frozenset[str] | None = None
        self._info: ZenInfo | None = None

    def binary(self) -> str | None:
        if self._binary:
            return self._binary
        env = os.environ.get(BIN_ENV)
        if env:
            return env if os.path.isfile(env) else shutil.which(env)
        return shutil.which("zensmu")

    def available(self) -> bool:
        return self.binary() is not None

    def telemetry(self) -> PowerReading | None:
        exe = self.binary()
        if exe is None:
            return None
        try:
            proc = subprocess.run(
                [exe, "telemetry", "--json"],
                capture_output=True,
                text=True,
                timeout=TELEMETRY_TIMEOUT_S,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            log.debug("zensmu telemetry failed: %s", exc)
            return None
        if proc.returncode != 0:
            log.debug("zensmu telemetry exit %s", proc.returncode)
            return None
        return parse_telemetry(proc.stdout)

    @staticmethod
    def validate_limits(stapm_w: int, slow_w: int, fast_w: int) -> str | None:
        for name, v in (("STAPM", stapm_w), ("Slow", slow_w), ("Fast", fast_w)):
            if isinstance(v, bool) or not isinstance(v, int):
                return f"{name} limit must be a whole number of watts"
            if not MIN_WATTS <= v <= MAX_WATTS:
                return f"{name} limit must be {MIN_WATTS}-{MAX_WATTS} W"
        return None

    def _run(self, args: list[str], timeout: int) -> tuple[int, str, str] | str:
        """Run ``zensmu <args>``; returns (code, stdout, stderr) or an error string."""
        exe = self.binary()
        if exe is None:
            return "zensmu is not installed"
        try:
            proc = subprocess.run([exe, *args], capture_output=True, text=True, timeout=timeout, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            return f"zensmu failed: {exc}"
        return proc.returncode, proc.stdout or "", proc.stderr or ""

    def run_write(
        self, args: list[str], allow_extreme: bool = False, preview: bool = False, timeout: int = SET_TIMEOUT_S
    ) -> tuple[bool, str]:
        """The one door for every zensmu write.

        Always ``-y`` (the GUI confirms itself), never a shell, never in
        app dry-run mode. ``preview`` swaps ``-q`` for zensmu's own
        ``--dry-run`` so it prints the planned operations without writing.
        """
        exe = self.binary()
        if exe is None:
            return False, "zensmu is not installed"
        argv = [exe, *args, "-y", "--dry-run" if preview else "-q"]
        if allow_extreme:
            argv.append("--allow-extreme")
        stdin = None
        if not preview:  # a dry run needs no root; a real write as a normal user goes through the helper
            routed = helper_write_argv(argv[1:])
            if routed is not None:
                argv, stdin = routed
        if self.dry_run:
            log.info("dry run: %s", " ".join(argv))
            return True, "dry run: nothing changed"
        try:
            kw = {"input": stdin} if stdin is not None else {}
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False, **kw)
        except (OSError, subprocess.SubprocessError) as exc:
            return False, f"zensmu failed: {exc}"
        msg = (proc.stderr or proc.stdout or "").strip()
        if not preview and "clamped" in msg:
            # The only way to learn this board's power ceilings: keep them.
            from corecycler.power import board_limits

            board_limits.record(msg)
        if proc.returncode != 0:
            return False, msg or f"zensmu exited with code {proc.returncode}"
        return True, msg or ("Planned operations shown" if preview else "Done")

    def set_limits(self, stapm_w: int, slow_w: int, fast_w: int, allow_extreme: bool = False) -> tuple[bool, str]:
        err = self.validate_limits(stapm_w, slow_w, fast_w)
        if err:
            return False, err
        args = apu_set_args({"stapm": stapm_w, "slow": slow_w, "fast": fast_w})
        ok, msg = self.run_write(args, allow_extreme=allow_extreme)
        return ok, ("Limits applied" if ok and msg == "Done" else msg)

    # --- reads (all unprivileged, JSON) ---------------------------------

    def read_json(self, args: list[str]) -> dict | None:
        res = self._run([*args, "--json"], READ_TIMEOUT_S)
        if isinstance(res, str) or res[0] != 0:
            return None
        return _load_dict(res[1])

    def capabilities(self) -> frozenset[str]:
        """Supported capability names (cached; empty when zensmu is unusable)."""
        if self._caps is None:
            info = parse_info(json.dumps(self.read_json(["info"]) or {}))
            self._caps = info.caps
            self._info = info
        return self._caps

    def info(self) -> ZenInfo:
        self.capabilities()
        return self._info or ZenInfo()

    def pbo_get(self) -> PboInfo | None:
        return parse_pbo(self.read_json(["pbo", "get"]))

    def version(self) -> str:
        """``zensmu --version`` (e.g. "zensmu 0.13.5"), or "" when unavailable."""
        res = self._run(["--version"], READ_TIMEOUT_S)
        if isinstance(res, str) or res[0] != 0:
            return ""
        return res[1].strip()

    def persist_status(self) -> dict | None:
        return self.read_json(["persist", "status"])

    def profile_list(self, directory: Path) -> list[dict]:
        data = self.read_json(["profile", "list", "--dir", str(directory)])
        rows = data.get("profiles") if data else None
        return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []

    def profile_check(self, action: str, path: Path, allow_extreme: bool = False) -> tuple[bool, str]:
        """``profile validate`` or ``profile diff`` (read-only). (ok, summary)."""
        if action not in ("validate", "diff"):
            return False, "unknown profile action"
        args = ["profile", action, str(path), "--json"] + (["--allow-extreme"] if allow_extreme else [])
        res = self._run(args, READ_TIMEOUT_S)
        if isinstance(res, str):
            return False, res
        data = _load_dict(res[1]) or _load_dict(res[2]) or {}
        if res[0] != 0 or data.get("ok") is False:
            return False, str(data.get("error") or res[2].strip() or f"exit code {res[0]}")
        if action == "validate":
            return bool(data.get("valid")), "Profile is valid" if data.get("valid") else "Profile is invalid"
        diffs = data.get("diffs") or []
        return True, "Profile matches live state" if not diffs else f"{len(diffs)} difference(s): {diffs}"

    # --- profiles -------------------------------------------------------

    def save_profile(
        self,
        directory: Path,
        name: str,
        per_core: dict[int, int] | None = None,
        *,
        fast_w: float | None = None,
        cores: int = 0,
        sidecar: str | None = None,
    ) -> tuple[bool, str, Path | None]:
        """Capture live state, merge what zensmu cannot read back, write a new profile.

        ``per_core`` CO offsets set by the app go in as ``all`` when one value
        covers all ``cores``, else as ``per_core``; ``fast_w`` fills a missing
        ``[apu] fast_w``; ``sidecar`` is written beside the TOML as
        ``<name>.zenwatt.json``. The capture goes to a private temp dir; both
        final files get a unique name in ``directory`` and are created
        exclusively, so an existing profile is never overwritten.
        """
        import tempfile

        if self.dry_run:
            log.info("dry run: profile save %s/%s", directory, name)
            return True, "dry run: nothing saved", None
        from corecycler import access

        if access.use_helper() is not None:
            # Root must not write into a user path: the helper captures into its
            # own private dir and prints the TOML.
            from corecycler.access.setup import run_helper

            code, out, err = run_helper(["zensmu-capture"])
            if code != 0:
                return False, (err or out).strip() or f"capture failed with code {code}", None
            try:
                data = tomllib.loads(out)
            except ValueError as exc:
                return False, f"could not read captured profile: {exc}", None
        else:
            with tempfile.TemporaryDirectory(prefix="corecycler-zensmu-") as tmp:
                tmp_file = Path(tmp) / "capture.toml"
                ok, msg = self.run_write(["profile", "save", str(tmp_file)])
                if not ok:
                    return False, msg, None
                try:
                    data = tomllib.loads(tmp_file.read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    return False, f"could not read captured profile: {exc}", None
        merge_live(data, per_core, fast_w, cores)
        from corecycler.config.paths import fix_sudo_ownership, mkdir_for_user

        try:
            mkdir_for_user(directory)
            dest = unique_path(directory, name)
            if sidecar is not None:
                # Sidecar first: a TOML never shows up without its settings.
                side = dest.with_name(dest.stem + SIDECAR_SUFFIX)
                with open(side, "x", encoding="utf-8") as f:
                    f.write(sidecar)
                fix_sudo_ownership(side)  # only the file just created
            with open(dest, "x", encoding="utf-8") as f:
                f.write(dump_toml(data))
            fix_sudo_ownership(dest)
        except OSError as exc:
            return False, f"could not write profile: {exc}", None
        return True, f"Saved {dest}", dest


def helper_write_argv(args: list[str]) -> tuple[list[str], str | None] | None:
    """``zensmu <args>`` as a root helper command and its stdin, or None when
    not needed (root, or the hardware access setup is not done: then zensmu
    runs directly and refuses a write by itself, as before).

    ``--allow-extreme`` goes to zenwatt-extreme (admin password), the zensmu
    boot service to zenwatt-admin, everything else to zenwatt-hw. A profile
    is read here, as the user, and handed over on stdin: root never opens a
    path the user names.
    """
    from corecycler import access
    from corecycler.access.setup import helper_argv

    if access.use_helper() is None:
        return None
    role = "extreme" if "--allow-extreme" in args else "hw"
    if args[:2] == ["profile", "apply"] and len(args) > 2:
        flags = [a for a in args[3:] if a in ("-y", "-q", "--allow-extreme")]
        try:
            text = Path(args[2]).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            text = ""  # the helper refuses an empty profile with a clear message
        return helper_argv(role, "zensmu-profile-apply", *flags), text
    if args[:1] == ["persist"] and len(args) > 1:
        return helper_argv("admin", "zensmu-persist", args[1]), None
    return helper_argv(role, "zensmu", *args), None


# --- parsing helpers ----------------------------------------------------


def _load_dict(text: str) -> dict | None:
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


@dataclass(frozen=True)
class ZenInfo:
    caps: frozenset[str] = frozenset()
    physical_cores: int = 0
    co_min: int = DEFAULT_CO_BOUNDS[0]
    co_max: int = DEFAULT_CO_BOUNDS[1]
    co_soft_min: int | None = None
    codename: str = ""  # the [target] codename a profile file needs, "" when unknown


def parse_info(text: str) -> ZenInfo:
    """Parse ``zensmu info --json`` into capabilities, core count and CO bounds."""
    data = _load_dict(text) or {}
    caps = frozenset(
        c["name"] for c in data.get("capabilities") or [] if isinstance(c, dict) and c.get("supported") is True
    )
    topo = data.get("topology") if isinstance(data.get("topology"), dict) else {}
    bounds = data.get("co_bounds") if isinstance(data.get("co_bounds"), dict) else {}
    cores = topo.get("physical_cores")
    return ZenInfo(
        caps=caps,
        physical_cores=cores if isinstance(cores, int) and not isinstance(cores, bool) else 0,
        co_min=bounds.get("min", DEFAULT_CO_BOUNDS[0]),
        co_max=bounds.get("max", DEFAULT_CO_BOUNDS[1]),
        co_soft_min=bounds.get("soft_min"),
        codename=data["codename"] if isinstance(data.get("codename"), str) else "",
    )


@dataclass(frozen=True)
class PboInfo:
    ppt_w: float | None = None
    tdc_a: float | None = None
    edc_a: float | None = None
    tctl_c: float | None = None
    scalar: float | None = None
    fmax_mhz: float | None = None
    fused: dict | None = None
    flags: dict | None = None
    core_scores: list | None = None


def parse_pbo(data: dict | None) -> PboInfo | None:
    """Parse ``zensmu pbo get --json``; None when unusable."""
    if not data or data.get("ok") is False:
        return None
    act = data.get("active_limits") if isinstance(data.get("active_limits"), dict) else {}
    st = data.get("status") if isinstance(data.get("status"), dict) else {}
    return PboInfo(
        ppt_w=_num(act, "ppt_w"),
        tdc_a=_num(act, "tdc_a"),
        edc_a=_num(act, "edc_a"),
        tctl_c=_num(act, "tctl_c"),
        scalar=_num(st, "scalar"),
        fmax_mhz=_num(st, "fmax_mhz"),
        fused=st.get("fused") if isinstance(st.get("fused"), dict) else None,
        flags=st.get("flags") if isinstance(st.get("flags"), dict) else None,
        core_scores=st.get("core_perf_scores") if isinstance(st.get("core_perf_scores"), list) else None,
    )


# --- argv builders (pure) ----------------------------------------------

_APU_FLAGS = (
    ("stapm", "--stapm"),
    ("stapm_time", "--stapm-time"),
    ("slow", "--slow"),
    ("slow_time", "--slow-time"),
    ("fast", "--fast"),
    ("apu_slow", "--apu-slow"),
    ("tdc_soc", "--tdc-soc"),
    ("edc_soc", "--edc-soc"),
    ("apu_skin", "--apu-skin"),
    ("dgpu_skin", "--dgpu-skin"),
    ("mode", "--mode"),
)
_PBO_FLAGS = (
    ("ppt", "--ppt"),
    ("tdc", "--tdc"),
    ("edc", "--edc"),
    ("tctl", "--tctl"),
    ("scalar", "--scalar"),
    ("fmax", "--fmax"),
)


def _fmt(v: float | int | str) -> str:
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def _flag_args(prefix: list[str], flags: tuple, values: dict) -> list[str]:
    """Only the flags present (not None) in ``values``, in a fixed order."""
    out = list(prefix)
    for key, flag in flags:
        if values.get(key) is not None:
            out += [flag, _fmt(values[key])]
    return out


def apu_set_args(values: dict) -> list[str]:
    mode = values.get("mode")
    if mode is not None and mode not in APU_MODES:
        raise ValueError(f"mode must be one of {', '.join(APU_MODES)}")
    return _flag_args(["apu", "set"], _APU_FLAGS, values)


def pbo_set_args(values: dict) -> list[str]:
    return _flag_args(["pbo", "set"], _PBO_FLAGS, values)


def co_set_args(
    all_core: int | None = None, per_core: dict[int, int] | None = None, igpu: int | None = None
) -> list[str]:
    out = ["co", "set"]
    if all_core is not None:
        out += ["--all", str(int(all_core))]
    if per_core:
        out += ["--core", ",".join(f"{c}={int(v)}" for c, v in sorted(per_core.items()))]
    if igpu is not None:
        out += ["--igpu", str(int(igpu))]
    return out


def shaper_set_args(
    all_margin: int | None = None, freq: str | None = None, temps: dict[str, int] | None = None
) -> list[str]:
    out = ["shaper", "set"]
    if all_margin is not None:
        out += ["--all", str(int(all_margin))]
    if freq is not None:
        if freq not in SHAPER_TIERS:
            raise ValueError(f"tier must be one of {', '.join(SHAPER_TIERS)}")
        out += ["--freq", freq]
        if temps:
            out += ["--temp", ",".join(f"{b}={int(temps[b])}" for b in SHAPER_BANDS if b in temps)]
    return out


PBO_RESET = ["pbo", "reset"]
CO_RESET = ["co", "reset"]
SHAPER_RESET = ["shaper", "reset"]
ROLLBACK = ["rollback"]
RESET_BASELINE = ["reset"]
RESET_STOCK = ["reset", "--stock"]
PERSIST_ACTIONS = {
    "save": ["persist", "save"],
    "enable": ["persist", "enable"],
    "disable": ["persist", "disable"],
    "enforce-enable": ["persist", "enforce-enable"],
    "enforce-disable": ["persist", "enforce-disable"],
}


def profile_fmax(path: Path) -> float | None:
    """The Fmax a zensmu profile file sets (any ``fmax``/``fmax_mhz`` number), or None."""
    try:
        data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None

    def find(node) -> float | None:
        if isinstance(node, dict):
            for key in ("fmax", "fmax_mhz"):
                v = node.get(key)
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    return float(v)
            for v in node.values():
                got = find(v)
                if got is not None:
                    return got
        return None

    return find(data)


def unique_path(directory: Path, name: str) -> Path:
    """``name.toml``, or ``name (2).toml`` ... when it or its sidecar exists."""
    stem = Path(name).stem or "profile"
    n = 1
    while True:
        cand_stem = stem if n == 1 else f"{stem} ({n})"
        cand = directory / f"{cand_stem}.toml"
        if not (cand.exists() or (directory / f"{cand_stem}{SIDECAR_SUFFIX}").exists()):
            return cand
        n += 1


def merge_live(data: dict, per_core: dict[int, int] | None, fast_w: float | None, cores: int = 0) -> None:
    """Add to a captured profile what zensmu could not read back itself."""
    if per_core:
        co = data.setdefault("curve_optimizer", {})
        values = set(per_core.values())
        if cores > 0 and len(values) == 1 and set(per_core) >= set(range(cores)):
            co["all"] = int(values.pop())
            co.pop("per_core", None)
        else:
            co["per_core"] = {str(k): int(v) for k, v in sorted(per_core.items())}
    apu = data.get("apu")
    pbo = data.get("pbo") if isinstance(data.get("pbo"), dict) else {}
    # On an APU, PPT is the Fast limit (one SMU command) and zensmu requires
    # pbo.ppt_w and apu.fast_w to agree, so PPT wins over the telemetry value.
    fast = pbo.get("ppt_w", fast_w)
    if fast is not None and isinstance(apu, dict) and "fast_w" not in apu:
        apu["fast_w"] = round(fast)


def _toml_val(v: object) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    return json.dumps(str(v))  # JSON strings are valid TOML basic strings


def dump_toml(data: dict, _prefix: str = "") -> str:
    """Minimal TOML writer for profile dicts (scalars and nested tables)."""
    scalars = [(k, v) for k, v in data.items() if not isinstance(v, dict)]
    tables = [(k, v) for k, v in data.items() if isinstance(v, dict)]
    lines = [f"{k} = {_toml_val(v)}" for k, v in scalars]
    out = "\n".join(lines) + ("\n" if lines else "")
    for k, v in tables:
        name = f"{_prefix}{k}"
        body = dump_toml(v, name + ".")
        out += f"\n[{name}]\n{body}"
    return out
