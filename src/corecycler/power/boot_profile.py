"""The ZenWatt profile used at boot and after sleep.

"Use at boot" sets three things from one profile
(corecycler.power.zenwatt_profile.set_boot):

* the TOML becomes ZenSMU's active profile (``zensmu persist save --from``);
* its iGPU clock becomes the iGPU startup cap (corecycler.power.igpu_boot);
* its CPU clock limit comes back at boot and after sleep through the files
  here, which also record which profile is set:

  - ``/etc/corecycler/boot-profile.conf``: the profile's name and source, and a
    copy of its ZenWatt settings (so the boot never reads a home-folder file);
  - ``corecycler-cpu-clock.service`` and ``corecycler-cpu-clock-resume.service``:
    run ``python -m corecycler.power.boot_profile apply`` as the app's user
    (``User=``, group zenwatt from the hardware access setup; never as root),
    which holds the record, which holds CPU_CLOCK_MAX_MHZ through FreqCapper: the same record,
    lock and guards as the app (unreadable or unwritable cpufreq is refused,
    the limit is never below a CPU's minimum, and a limit the driver does not
    honour is lifted again, leaving the CPUs uncapped).

Every file carries the CoreCycler marker; foreign files are never touched.
"""

from __future__ import annotations

import logging
import re
import sys
from pathlib import Path
from typing import NamedTuple

from corecycler.access import zenwatt_helper as templates
from corecycler.systemd_files import MARKER as MARKER  # re-exported
from corecycler.systemd_files import SystemdManaged

log = logging.getLogger(__name__)

# Tests point this at a temp dir (conftest).
ROOT = Path("/")
_CONF = templates.BOOT_CONF
_UNIT_DIR = templates.UNIT_DIR
_SVC = templates.CPU_CLOCK_UNIT
_RESUME = templates.CPU_CLOCK_RESUME_UNIT
MIN_MHZ, MAX_MHZ = templates.CPU_MHZ_MIN, templates.CPU_MHZ_MAX


class BootProfileStatus(NamedTuple):
    name: str | None = None  # None: no ZenWatt profile is set for boot
    source: str | None = None
    cpu_mhz: int | None = None
    igpu_mhz: int | None = None


def units(python: str, pythonpath: str, owner: str) -> dict[str, str]:
    """The two CPU clock-limit units (the root helper's templates)."""
    return templates.cpu_clock_units(owner, python, pythonpath)


def conf_text(name: str, source: Path | str, cpu_mhz: int | None, igpu_mhz: int | None) -> str:
    return templates.boot_conf_text(name, str(source), cpu_mhz, igpu_mhz)


def _num(v: int | None) -> str:
    return "" if v is None else str(v)


def parse_conf(text: str) -> BootProfileStatus:
    def val(key: str) -> str | None:
        m = re.search(rf"^{key}=(.*)$", text, re.M)
        return m.group(1).strip() if m else None

    def num(key: str) -> int | None:
        v = val(key)
        n = int(v) if v and v.isdigit() else None
        return n if n is not None and MIN_MHZ <= n <= MAX_MHZ else None

    return BootProfileStatus(
        val("PROFILE") or None, val("SOURCE") or None, num("CPU_CLOCK_MAX_MHZ"), num("IGPU_MAX_MHZ")
    )


class BootProfile(SystemdManaged):
    def __init__(self, root: Path | None = None, *args, **kwargs) -> None:
        super().__init__(root if root is not None else ROOT, *args, **kwargs)

    def _p(self, rel: str) -> Path:
        return self._root / rel

    def _unit_p(self, name: str) -> Path:
        return self._p(f"{_UNIT_DIR}/{name}")

    def _all_paths(self) -> list[Path]:
        return [self._p(_CONF), self._unit_p(_SVC), self._unit_p(_RESUME)]

    def status(self) -> BootProfileStatus:
        conf = self._p(_CONF)
        if not self._ours(conf):
            return BootProfileStatus()
        try:
            return parse_conf(conf.read_text())
        except OSError:
            return BootProfileStatus()

    def enable(
        self,
        name: str,
        source: Path | str,
        cpu_mhz: int | None,
        igpu_mhz: int | None,
        *,
        python: str,
        pythonpath: str,
        owner: str,
        core_limits: bool = False,
    ) -> tuple[bool, str]:
        """``core_limits``: the source profile also holds per-core limits, which
        the same units apply (read from the profile's own sidecar at boot)."""
        if not name or "\n" in name or "\n" in str(source):
            return False, "Invalid profile name"
        if cpu_mhz is not None and (
            isinstance(cpu_mhz, bool) or not isinstance(cpu_mhz, int) or not MIN_MHZ <= cpu_mhz <= MAX_MHZ
        ):
            return False, f"CPU clock limit must be {MIN_MHZ}-{MAX_MHZ} MHz"
        for p in self._all_paths():
            if (p.exists() or p.is_symlink()) and not self._ours(p):
                return False, f"{p} exists and is not managed by ZenWatt; not overwriting"
        try:
            conf_text(name, source, cpu_mhz, igpu_mhz)
            if cpu_mhz is not None or core_limits:
                units(python, pythonpath, owner)
        except ValueError as e:
            return False, str(e)
        try:
            self._install("boot-conf", name, str(source), _num(cpu_mhz), _num(igpu_mhz))
            if cpu_mhz is not None or core_limits:
                self._install("cpu-clock", owner, python, pythonpath)
        except OSError as e:
            return False, f"Could not write startup files: {e}"
        if cpu_mhz is None and not core_limits:
            self._systemctl("disable", _SVC, _RESUME)  # absent when no limit was set before
            for unit in (_SVC, _RESUME):
                self._remove_ours(self._unit_p(unit))
            ok, err = self._systemctl("daemon-reload")
            return (True, "No CPU clock limit at boot") if ok else (False, f"systemctl daemon-reload failed: {err}")
        for args in (("daemon-reload",), ("enable", _SVC, _RESUME)):
            ok, err = self._systemctl(*args)
            if not ok:
                return False, f"systemctl {args[0]} failed: {err}"
        if cpu_mhz is None:
            return True, "Per-core CPU clock limits at boot and after sleep"
        return True, f"CPU clock limit {cpu_mhz} MHz at boot and after sleep"

    def disable(self) -> tuple[bool, str]:
        self._systemctl("disable", _SVC, _RESUME)  # absent when no limit was set
        try:
            for p in self._all_paths():
                self._remove_ours(p)
        except OSError as e:
            return False, f"Could not remove startup files: {e}"
        ok, err = self._systemctl("daemon-reload")
        return (True, "No ZenWatt boot profile") if ok else (False, f"systemctl daemon-reload failed: {err}")


def holds(ceiling_khz: int) -> bool:
    """True when ``ceiling_khz`` is the boot profile's CPU clock limit: that
    limit stands for the boot profile, not for a live Fmax."""
    try:
        mhz = BootProfile().status().cpu_mhz
    except Exception as e:
        log.info("boot profile unreadable: %s", e)
        return False
    return mhz is not None and ceiling_khz // 1000 == mhz


def summary_text(boot: BootProfileStatus, igpu=None, zensmu_on: bool | None = None) -> str:
    """One line: what is applied at boot and after sleep, and where it comes from.

    ``igpu`` is the iGPU startup cap status (igpu_boot.BootStatus) and
    ``zensmu_on`` whether zensmu-apply.service is enabled (None: unknown).
    """
    bits = [f"profile {boot.name}" if boot.name else "no ZenWatt profile"]
    if zensmu_on is not None:
        bits.append("ZenSMU limits on" if zensmu_on else "ZenSMU limits off")
    if igpu is not None and igpu.enabled and igpu.mhz is not None:
        every = f"re-checked every {igpu.check_minutes} min" if igpu.check_minutes else "no re-check"
        legacy = "" if boot.name else ", set before boot profiles"
        bits.append(f"iGPU max {igpu.mhz} MHz ({every}{legacy})")
    else:
        bits.append("iGPU automatic")
    bits.append(f"CPU clock limit {boot.cpu_mhz} MHz" if boot.cpu_mhz else "no CPU clock limit")
    return "At boot: " + " \u00b7 ".join(bits)


def _boot_core_limits(boot: BootProfileStatus) -> dict[int, int]:
    """The per-core limits in the boot profile's sidecar ({} when none or unreadable)."""
    if boot.name is None or not boot.source:
        return {}
    from corecycler.power import zenwatt_profile

    extras, err = zenwatt_profile.load_sidecar(Path(boot.source))
    if err:
        log.error("per-core clock limits not read: %s", err)
    return dict(extras.core_max_mhz) if extras else {}


def run(argv: list[str], capper=None, boot: BootProfileStatus | None = None) -> int:
    """``apply`` (boot) or ``resume``: hold the boot profile's CPU clock limit."""
    from corecycler.engine import freq_cap

    if len(argv) != 1 or argv[0] not in ("apply", "resume"):
        print("usage: python -m corecycler.power.boot_profile apply|resume", file=sys.stderr)
        return 2
    boot = boot or BootProfile().status()
    per_core = _boot_core_limits(boot)
    if boot.name is None:
        log.info("no CPU clock limit in the boot profile")
        return 0
    capper = capper or freq_cap.FreqCapper()
    if argv[0] == "apply" and freq_cap.recorded_earlier_boot(capper):
        # Caps recorded before this boot are not live any more: put the
        # originals back first, so the limit records true originals.
        note = freq_cap.restore_stale(capper)
        if note:
            log.info("%s", note)
    if boot.cpu_mhz is not None:
        reason = capper.set_ceiling(boot.cpu_mhz * 1000)
        if reason:
            log.error("CPU clock limit %d MHz not applied: %s", boot.cpu_mhz, reason)
            return 1
        log.info("CPU clock limit %d MHz from boot profile %s", boot.cpu_mhz, boot.name)
    from corecycler.power import core_limits

    if per_core or core_limits.lingering(capper):  # the set matches the profile exactly
        ok, msg = core_limits.apply(per_core, capper)
        if not ok:
            log.error("%s", msg)
            return 1
        log.info("%s from boot profile %s", msg, boot.name)
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="corecycler-cpu-clock: %(message)s")
    sys.exit(run(sys.argv[1:]))
