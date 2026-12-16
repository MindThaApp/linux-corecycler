"""Re-apply the iGPU clock cap at boot, after sleep and when it drifts (systemd, root only)."""

from __future__ import annotations

import logging
import os
import re
from typing import TYPE_CHECKING, NamedTuple

from corecycler.systemd_files import MARKER, SystemdManaged

if TYPE_CHECKING:
    from pathlib import Path

log = logging.getLogger(__name__)

_LIB = "usr/local/lib/corecycler"
_SCRIPT = f"{_LIB}/igpu-clock-apply.sh"
_CONF = "etc/corecycler/igpu-clock.conf"
_UNIT_DIR = "etc/systemd/system"
_SVC = "corecycler-igpu-clock.service"
_RESUME = "corecycler-igpu-clock-resume.service"
_CHECK_SVC = "corecycler-igpu-clock-check.service"
_TIMER = "corecycler-igpu-clock-check.timer"
_EXEC = "/" + _SCRIPT
MIN_MHZ, MAX_MHZ, MAX_CHECK_MIN = 100, 10000, 1440

APPLY_SCRIPT = (
    """#!/bin/sh
"""
    + MARKER
    + r"""
# Usage: igpu-clock-apply.sh [--check]
# Reads MAX_MHZ from the config and caps the amdgpu iGPU clock. With --check it
# only writes when the live setting has drifted from the config.
SYS="${CORECYCLER_SYSFS_ROOT:-}/sys/class/drm"
CONF="${CORECYCLER_ETC_ROOT:-}/etc/corecycler/igpu-clock.conf"
WAIT="${CORECYCLER_WAIT:-30}"
log() { echo "corecycler-igpu-clock: $*" >&2; }
wr() {
    [ -n "$CORECYCLER_TRACE" ] && echo "$(basename "$1") $2" >> "$CORECYCLER_TRACE"
    echo "$2" > "$1"
}
fail() {
    log "$*; resetting to automatic"
    if [ -n "$DEV" ]; then
        wr "$DEV/pp_od_clk_voltage" r 2>/dev/null
        wr "$DEV/pp_od_clk_voltage" c 2>/dev/null
        wr "$DEV/power_dpm_force_performance_level" auto 2>/dev/null
    fi
    exit 1
}
DEV=
[ -r "$CONF" ] || { log "missing $CONF"; exit 1; }
MAX=$(sed -n 's/^MAX_MHZ=\([0-9][0-9]*\)$/\1/p' "$CONF" | head -n 1)
[ -n "$MAX" ] || { log "MAX_MHZ in $CONF is not a whole number"; exit 1; }
find_dev() {
    for d in "$SYS"/card[0-9]*/device; do
        [ -f "$d/pp_od_clk_voltage" ] || continue
        [ "$(basename "$(readlink -f "$d/driver")")" = amdgpu ] || continue
        echo "$d"
        return 0
    done
    return 1
}
i=0
while ! D=$(find_dev); do
    [ "$i" -ge "$WAIT" ] && { log "no amdgpu card with overdrive found"; exit 1; }
    sleep 1
    i=$((i + 1))
done
OD=$(cat "$D/pp_od_clk_voltage")
if [ "$1" = "--check" ]; then
    LEVEL=$(cat "$D/power_dpm_force_performance_level")
    CUR=$(echo "$OD" | sed -n '/OD_SCLK/,/OD_RANGE/s/^1:[ \t]*\([0-9]*\)[Mm][Hh][Zz].*/\1/p')
    if [ "$LEVEL" = manual ] && [ "$CUR" = "$MAX" ]; then
        exit 0
    fi
    log "re-applied after drift (was $LEVEL, ${CUR:-unknown} MHz)"
fi
DEV=$D
RANGE=$(echo "$OD" | sed -n '/OD_RANGE/,$s/^SCLK:[ \t]*\([0-9]*\)[Mm][Hh][Zz][ \t]*\([0-9]*\)[Mm][Hh][Zz].*/\1 \2/p')
LO=${RANGE% *}
HI=${RANGE#* }
[ -n "$LO" ] && [ -n "$HI" ] || fail "could not read the overdrive range"
{ [ "$MAX" -ge "$LO" ] && [ "$MAX" -le "$HI" ]; } || fail "$MAX MHz is outside $LO-$HI MHz"
wr "$D/power_dpm_force_performance_level" manual || fail "could not set manual mode"
wr "$D/pp_od_clk_voltage" "s 1 $MAX" || fail "could not set $MAX MHz"
wr "$D/pp_od_clk_voltage" c || fail "could not commit"
log "iGPU max clock set to $MAX MHz"
"""
)


def _unit(desc: str, body: str) -> str:
    return f"{MARKER}\n[Unit]\nDescription={desc}\n{body}"


SERVICE = _unit(
    "Apply the CoreCycler iGPU clock cap",
    f"After=systemd-modules-load.service\n\n[Service]\nType=oneshot\nExecStart={_EXEC}\n\n"
    "[Install]\nWantedBy=multi-user.target\n",
)
_SLEEP = "suspend.target hibernate.target hybrid-sleep.target suspend-then-hibernate.target"
RESUME_SERVICE = _unit(
    "Re-apply the CoreCycler iGPU clock cap after sleep",
    f"After={_SLEEP}\n\n[Service]\nType=oneshot\nExecStart={_EXEC}\n\n[Install]\nWantedBy={_SLEEP}\n",
)
CHECK_SERVICE = _unit(
    "Re-apply the CoreCycler iGPU clock cap if it drifted",
    f"\n[Service]\nType=oneshot\nExecStart={_EXEC} --check\n",
)


def timer_unit(minutes: int) -> str:
    return _unit(
        "Periodic CoreCycler iGPU clock check",
        f"\n[Timer]\nOnBootSec=2min\nOnUnitActiveSec={minutes}min\nAccuracySec=30s\n"
        f"Unit={_CHECK_SVC}\n\n[Install]\nWantedBy=timers.target\n",
    )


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

    def _write(self, path: Path, text: str, mode: int) -> None:
        if self._dry:
            log.info("dry-run: write %s", path)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp")
        try:
            with open(tmp, "w") as f:
                f.write(text)
            os.chmod(tmp, mode)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)

    def _remove_ours(self, path: Path) -> None:
        if self._ours(path):
            if self._dry:
                log.info("dry-run: remove %s", path)
            else:
                path.unlink(missing_ok=True)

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
                return False, f"{p} exists and is not managed by CoreCycler; not overwriting"
        conf = f"{MARKER}\nMAX_MHZ={mhz}\nCHECK_MINUTES={check_minutes}\n"
        try:
            self._write(self._p(_CONF), conf, 0o644)
            self._write(self._p(_SCRIPT), APPLY_SCRIPT, 0o755)
            self._write(self._unit_p(_SVC), SERVICE, 0o644)
            self._write(self._unit_p(_RESUME), RESUME_SERVICE, 0o644)
            if check_minutes > 0:
                self._write(self._unit_p(_CHECK_SVC), CHECK_SERVICE, 0o644)
                self._write(self._unit_p(_TIMER), timer_unit(check_minutes), 0o644)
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
