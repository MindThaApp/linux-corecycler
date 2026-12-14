"""Re-apply the iGPU clock cap at boot, after sleep and when it drifts (systemd, root only)."""

from __future__ import annotations

import logging
import os
import re
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger(__name__)

MARKER = "# Managed by CoreCycler"
_LIB = "usr/local/lib/corecycler"
_SCRIPT = f"{_LIB}/igpu-clock-apply.sh"
_CONF = "etc/corecycler/igpu-clock.conf"
_UNIT_DIR = "etc/systemd/system"
_SVC = "corecycler-igpu-clock.service"
_RESUME = "corecycler-igpu-clock-resume.service"
_CHECK_SVC = "corecycler-igpu-clock-check.service"
_TIMER = "corecycler-igpu-clock-check.timer"
_EXEC = "/" + _SCRIPT
_TIMEOUT = 30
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


class IgpuBoot:
    def __init__(
        self,
        root: Path = Path("/"),
        run: Callable[..., Any] = subprocess.run,
        dry_run: bool = False,
    ) -> None:
        self._root = Path(root)
        self._run = run
        self._dry = dry_run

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

    @staticmethod
    def _ours(path: Path) -> bool:
        try:
            with open(path) as f:
                return any(line.strip() == MARKER for line in f)
        except OSError:
            return False

    def _systemctl(self, *args: str) -> tuple[bool, str]:
        argv = ["systemctl", *args]
        if self._dry:
            log.info("dry-run: %s", " ".join(argv))
            return True, ""
        try:
            r = self._run(argv, capture_output=True, text=True, timeout=_TIMEOUT)
        except (OSError, subprocess.SubprocessError) as e:
            return False, str(e)
        if r.returncode != 0:
            return False, (getattr(r, "stderr", "") or "").strip() or f"exit {r.returncode}"
        return True, ""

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
