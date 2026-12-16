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

from corecycler.systemd_files import MARKER, SystemdManaged

log = logging.getLogger(__name__)

# Tests point this at a temp dir (conftest).
ROOT = Path("/")
_CONF = "etc/corecycler/boot-profile.conf"
_UNIT_DIR = "etc/systemd/system"
_SVC = "corecycler-cpu-clock.service"
_RESUME = "corecycler-cpu-clock-resume.service"
MIN_MHZ, MAX_MHZ = 400, 10000
_SLEEP = "suspend.target hibernate.target hybrid-sleep.target suspend-then-hibernate.target"


class BootProfileStatus(NamedTuple):
    name: str | None = None  # None: no ZenWatt profile is set for boot
    source: str | None = None
    cpu_mhz: int | None = None
    igpu_mhz: int | None = None


def _word(text: str) -> str:
    from corecycler.service_install import _value

    return _value(text)


def _unit(desc: str, after: str, arg: str, wanted: str, python: str, pythonpath: str, owner: str) -> str:
    # Runs as the app's user in group zenwatt (cpufreq write access from the
    # hardware access setup), never as root: the app's Python and source are
    # user-writable.
    env = {"PYTHONPATH": pythonpath, "PYTHONUNBUFFERED": "1"}
    env_lines = "".join(f'Environment="{k}={_word(v)}"\n' for k, v in env.items())
    return (
        f"{MARKER}\n[Unit]\nDescription={desc}\nAfter={after} zenwatt-perms.service\n"
        "Wants=zenwatt-perms.service\nBefore=corecycler-tuner.service\n\n"
        f"[Service]\nType=oneshot\nUser={owner}\nSupplementaryGroups=zenwatt\n{env_lines}"
        f'ExecStart="{_word(python)}" -m corecycler.power.boot_profile {arg}\n\n'
        f"[Install]\nWantedBy={wanted}\n"
    )


def units(python: str, pythonpath: str, owner: str) -> dict[str, str]:
    from corecycler.service_install import _USER_RE

    if not _USER_RE.match(owner) or owner == "root":
        raise ValueError(f"invalid user name {owner!r}")
    for p in (python, pythonpath):
        if not Path(p).is_absolute():
            raise ValueError(f"not an absolute path: {p!r}")
    return {
        _SVC: _unit(
            "Apply the ZenWatt boot profile CPU clock limit",
            "systemd-modules-load.service",
            "apply",
            "multi-user.target",
            python,
            pythonpath,
            owner,
        ),
        _RESUME: _unit(
            "Re-apply the ZenWatt boot profile CPU clock limit after sleep",
            _SLEEP,
            "resume",
            _SLEEP,
            python,
            pythonpath,
            owner,
        ),
    }


def conf_text(name: str, source: Path | str, cpu_mhz: int | None, igpu_mhz: int | None) -> str:
    def n(v: int | None) -> str:
        return "" if v is None else str(v)

    return f"{MARKER}\nPROFILE={name}\nSOURCE={source}\nCPU_CLOCK_MAX_MHZ={n(cpu_mhz)}\nIGPU_MAX_MHZ={n(igpu_mhz)}\n"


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
    ) -> tuple[bool, str]:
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
            texts = units(python, pythonpath, owner) if cpu_mhz is not None else {}
        except ValueError as e:
            return False, str(e)
        try:
            self._write_file(self._p(_CONF), conf_text(name, source, cpu_mhz, igpu_mhz), 0o644)
            for unit, text in texts.items():
                self._write_file(self._unit_p(unit), text, 0o644)
        except OSError as e:
            return False, f"Could not write startup files: {e}"
        if cpu_mhz is None:
            self._systemctl("disable", _SVC, _RESUME)  # absent when no limit was set before
            for unit in (_SVC, _RESUME):
                self._remove_ours(self._unit_p(unit))
            ok, err = self._systemctl("daemon-reload")
            return (True, "No CPU clock limit at boot") if ok else (False, f"systemctl daemon-reload failed: {err}")
        for args in (("daemon-reload",), ("enable", _SVC, _RESUME)):
            ok, err = self._systemctl(*args)
            if not ok:
                return False, f"systemctl {args[0]} failed: {err}"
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


def run(argv: list[str], capper=None, boot: BootProfileStatus | None = None) -> int:
    """``apply`` (boot) or ``resume``: hold the boot profile's CPU clock limit."""
    from corecycler.engine import freq_cap

    if len(argv) != 1 or argv[0] not in ("apply", "resume"):
        print("usage: python -m corecycler.power.boot_profile apply|resume", file=sys.stderr)
        return 2
    boot = boot or BootProfile().status()
    if boot.name is None or boot.cpu_mhz is None:
        log.info("no CPU clock limit in the boot profile")
        return 0
    capper = capper or freq_cap.FreqCapper()
    if argv[0] == "apply" and freq_cap.recorded_earlier_boot(capper):
        # Caps recorded before this boot are not live any more: put the
        # originals back first, so the limit records true originals.
        note = freq_cap.restore_stale(capper)
        if note:
            log.info("%s", note)
    reason = capper.set_ceiling(boot.cpu_mhz * 1000)
    if reason:
        log.error("CPU clock limit %d MHz not applied: %s", boot.cpu_mhz, reason)
        return 1
    log.info("CPU clock limit %d MHz from boot profile %s", boot.cpu_mhz, boot.name)
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="corecycler-cpu-clock: %(message)s")
    sys.exit(run(sys.argv[1:]))
