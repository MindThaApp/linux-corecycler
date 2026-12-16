"""Re-apply the iGPU clock cap at boot, after sleep and when it drifts (systemd, root only)."""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, NamedTuple

from corecycler.access import zenwatt_helper as templates
from corecycler.systemd_files import MARKER as MARKER  # re-exported
from corecycler.systemd_files import SystemdManaged

if TYPE_CHECKING:
    from pathlib import Path

log = logging.getLogger(__name__)

_SCRIPT = templates.IGPU_SCRIPT
_CONF = templates.IGPU_CONF
_UNIT_DIR = templates.UNIT_DIR
_SVC = templates.IGPU_UNIT
_RESUME = templates.IGPU_RESUME_UNIT
_CHECK_SVC = templates.IGPU_CHECK_UNIT
_TIMER = templates.IGPU_TIMER
MIN_MHZ, MAX_MHZ, MAX_CHECK_MIN = templates.IGPU_MHZ_MIN, templates.IGPU_MHZ_MAX, templates.MINUTES_MAX

# The root-run files are built by the root helper's templates (the app never
# sends file text); the same templates are used here when running as root.
APPLY_SCRIPT = templates.IGPU_APPLY_SCRIPT
SERVICE = templates.IGPU_SERVICE
RESUME_SERVICE = templates.IGPU_RESUME_SERVICE
CHECK_SERVICE = templates.IGPU_CHECK_SERVICE
timer_unit = templates.igpu_timer_text


class BootStatus(NamedTuple):
    enabled: bool
    mhz: int | None
    check_minutes: int = 5


class IgpuBoot(SystemdManaged):
    def _p(self, rel: str) -> Path:
        return self._root / rel

    def _unit_p(self, name: str) -> Path:
        return self._p(f"{_UNIT_DIR}/{name}")

    def _all_paths(self) -> list[Path]:
        return [
            self._p(_CONF),
            self._p(_SCRIPT),
            *(self._unit_p(n) for n in (_SVC, _RESUME, _CHECK_SVC, _TIMER)),
        ]

    def status(self) -> BootStatus:
        conf = self._p(_CONF)
        if not self._ours(conf):
            return BootStatus(False, None, 5)
        try:
            text = conf.read_text()
        except OSError:
            return BootStatus(False, None, 5)
        m = re.search(r"^MAX_MHZ=(\d+)$", text, re.M)
        c = re.search(r"^CHECK_MINUTES=(\d+)$", text, re.M)
        mhz = int(m.group(1)) if m else None
        mins = int(c.group(1)) if c else 0
        ok, _ = self._systemctl("is-enabled", _SVC)
        return BootStatus(ok and mhz is not None, mhz, mins)

    def enable(self, mhz: object, check_minutes: object = 5) -> tuple[bool, str]:
        if isinstance(mhz, bool) or not isinstance(mhz, int) or not (MIN_MHZ <= mhz <= MAX_MHZ):
            return False, f"Clock must be a whole number between {MIN_MHZ} and {MAX_MHZ} MHz"
        if (
            isinstance(check_minutes, bool)
            or not isinstance(check_minutes, int)
            or not (0 <= check_minutes <= MAX_CHECK_MIN)
        ):
            return False, f"Check interval must be 0 to {MAX_CHECK_MIN} minutes"
        for p in self._all_paths():
            if (p.exists() or p.is_symlink()) and not self._ours(p):
                return False, f"{p} exists and is not managed by ZenWatt; not overwriting"
        try:
            self._install("igpu", str(mhz), str(check_minutes))
        except OSError as e:
            return False, f"Could not write startup files: {e}"
        if check_minutes == 0:
            self._systemctl("disable", "--now", _TIMER)
            self._remove_ours(self._unit_p(_TIMER))
            self._remove_ours(self._unit_p(_CHECK_SVC))
        steps = [("daemon-reload",), ("enable", _SVC, _RESUME)]
        if check_minutes > 0:
            steps.append(("enable", "--now", _TIMER))
        for args in steps:
            ok, err = self._systemctl(*args)
            if not ok:
                return False, f"systemctl {args[0]} failed: {err}"
        return True, f"iGPU clock will be applied at startup: {mhz} MHz"

    def disable(self) -> tuple[bool, str]:
        problems = []
        self._systemctl("disable", "--now", _TIMER)  # absent when the check was off
        ok, err = self._systemctl("disable", _SVC, _RESUME)
        if not ok:
            problems.append(err)
        try:
            for p in self._all_paths():
                self._remove_ours(p)
        except OSError as e:
            return False, f"Could not remove startup files: {e}"
        ok, err = self._systemctl("daemon-reload")
        if not ok:
            problems.append(err)
        if problems:
            return False, "Startup apply removed, but systemctl reported: " + "; ".join(p for p in problems if p)
        return True, "iGPU clock startup apply turned off"


def enforced_text(boot: BootStatus | None, live_mhz: int | None = None) -> tuple[str, bool]:
    """(line for the UI, True when the live cap differs and will be put back).

    The startup cap is enforced by systemd, not by the app: at boot, after
    sleep and, with a check interval, by the check timer whenever the live
    cap differs from MAX_MHZ in the config.
    """
    if boot is None or not boot.enabled or boot.mhz is None:
        return "Off: an iGPU clock set here lasts until reboot.", False
    when = "at boot and after sleep"
    if boot.check_minutes:
        when = f"at boot, after sleep and every {boot.check_minutes} min"
    if live_mhz is not None and live_mhz != boot.mhz:
        back = f"within {boot.check_minutes} min" if boot.check_minutes else "at the next boot or sleep"
        return f"Enforced {when}: {boot.mhz} MHz. The live {live_mhz} MHz will be set back {back}.", True
    return f"Enforced {when}: {boot.mhz} MHz (any other iGPU max clock is set back).", False


def enforced_hint(boot: BootStatus | None, value: int) -> str | None:
    """Short red hint beside another iGPU clock box whose value the startup
    cap would undo, else None."""
    if boot is None or not boot.enabled or boot.mhz is None or not value or value == boot.mhz:
        return None
    every = f"every {boot.check_minutes} min" if boot.check_minutes else "at boot"
    return f"startup cap {boot.mhz} MHz re-applied {every}"
