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
from dataclasses import dataclass

log = logging.getLogger(__name__)

BIN_ENV = "CORECYCLER_ZENSMU_BIN"
MIN_WATTS = 15
MAX_WATTS = 200
TELEMETRY_TIMEOUT_S = 5
SET_TIMEOUT_S = 30


@dataclass(frozen=True)
class PowerReading:
    stapm_w: float | None = None
    stapm_limit_w: float | None = None
    fast_w: float | None = None
    fast_limit_w: float | None = None
    slow_w: float | None = None
    slow_limit_w: float | None = None
    tctl_c: float | None = None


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
    )


class ZenSmu:
    def __init__(self, binary: str | None = None, dry_run: bool = False) -> None:
        self._binary = binary
        self.dry_run = dry_run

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

    def set_limits(self, stapm_w: int, slow_w: int, fast_w: int, allow_extreme: bool = False) -> tuple[bool, str]:
        err = self.validate_limits(stapm_w, slow_w, fast_w)
        if err:
            return False, err
        exe = self.binary()
        if exe is None:
            return False, "zensmu is not installed"
        argv = [exe, "apu", "set", "--stapm", str(stapm_w), "--slow", str(slow_w), "--fast", str(fast_w), "-y", "-q"]
        if allow_extreme:
            argv.append("--allow-extreme")
        if self.dry_run:
            log.info("dry run: %s", " ".join(argv))
            return True, "dry run: no limits changed"
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=SET_TIMEOUT_S, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            return False, f"zensmu failed: {exc}"
        msg = (proc.stderr or proc.stdout or "").strip()
        if proc.returncode != 0:
            return False, msg or f"zensmu exited with code {proc.returncode}"
        return True, msg or "Limits applied"
