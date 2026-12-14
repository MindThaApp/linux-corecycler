"""Temporary per-CPU clock caps through cpufreq ``scaling_max_freq``.

The only writer of cpufreq limits in the app. Every original value is recorded
in a small JSON file BEFORE the first write, so a cap can always be undone:
by :meth:`FreqCapper.restore` after the capped segment, by the stop/abort and
exit paths, and at the next start if the app died while a cap was live.

A cap that cannot be written, or that the driver does not honour, is refused:
the caller runs uncapped and nothing is left changed.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
from pathlib import Path

log = logging.getLogger(__name__)

SYSFS_CPU = Path("/sys/devices/system/cpu")

# Read-back slack for drivers that round the written limit to a supported step.
_HONOUR_SLACK_KHZ = 25_000

# One lock for every instance: they share the sysfs files and the state file.
_LOCK = threading.Lock()


def default_state_path() -> Path:
    """Where live caps are recorded: beside the other per-user state."""
    from corecycler.config.paths import user_home

    return user_home() / ".local" / "share" / "corecycler" / "freq_caps.json"


def target_khz(max_khz: int, min_khz: int, pct: int) -> int:
    """``pct`` of the hardware maximum, never below the allowed minimum."""
    return max(max_khz * pct // 100, min_khz)


class FreqCapper:
    """Caps and restores ``scaling_max_freq`` for a set of logical CPUs."""

    def __init__(self, sysfs_base: Path = SYSFS_CPU, state_file: Path | None = None) -> None:
        self._base = Path(sysfs_base)
        self._state_file = state_file

    @property
    def state_file(self) -> Path:
        return self._state_file or default_state_path()

    def _file(self, cpu: int, name: str) -> Path:
        return self._base / f"cpu{cpu}" / "cpufreq" / name

    def _read(self, cpu: int, name: str) -> int:
        return int(self._file(cpu, name).read_text().strip())

    def _write(self, cpu: int, value: int) -> None:
        with open(self._file(cpu, "scaling_max_freq"), "w") as f:
            f.write(str(value))

    def _load(self) -> dict[int, int]:
        try:
            raw = json.loads(self.state_file.read_text())
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:
            log.error("cannot read clock-cap record %s: %s", self.state_file, e)
            return {}
        caps = raw.get("scaling_max_freq", {}) if isinstance(raw, dict) else {}
        out: dict[int, int] = {}
        for cpu, khz in caps.items() if isinstance(caps, dict) else ():
            if str(cpu).isdigit() and isinstance(khz, int) and not isinstance(khz, bool) and khz > 0:
                out[int(cpu)] = khz
        return out

    def _save(self, caps: dict[int, int]) -> None:
        from corecycler.config.paths import atomic_write

        path = self.state_file
        if not caps:
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, json.dumps({"scaling_max_freq": {str(c): v for c, v in sorted(caps.items())}}))

    def has_recorded(self) -> bool:
        """True while a cap is recorded as live (not yet restored)."""
        with _LOCK:
            return bool(self._load())

    def refusal(self, cpus: tuple[int, ...] | list[int]) -> str | None:
        """Why these CPUs cannot be capped, or None when they can."""
        if not cpus:
            return "no CPUs to cap"
        for cpu in cpus:
            for name in ("cpuinfo_max_freq", "cpuinfo_min_freq", "scaling_max_freq"):
                try:
                    self._read(cpu, name)
                except (OSError, ValueError) as e:
                    return f"cpu{cpu} {name} unreadable ({e})"
            if not os.access(self._file(cpu, "scaling_max_freq"), os.W_OK):
                return f"cpu{cpu} scaling_max_freq is not writable"
        return None

    def apply(self, cpus: tuple[int, ...] | list[int], pct: int) -> str | None:
        """Cap ``cpus`` to ``pct`` % of their maximum clock.

        Returns None when the cap is live, or the reason it was refused. A
        refusal leaves every CPU at the value it had before the call.
        """
        reason = self.refusal(cpus)
        if reason:
            return reason
        with _LOCK:
            caps = self._load()
            plan: dict[int, int] = {}
            for cpu in cpus:
                current = self._read(cpu, "scaling_max_freq")
                floor = self._read(cpu, "cpuinfo_min_freq")
                with contextlib.suppress(OSError, ValueError):  # optional file
                    floor = max(floor, self._read(cpu, "scaling_min_freq"))
                target = target_khz(self._read(cpu, "cpuinfo_max_freq"), floor, pct)
                # A CPU already recorded keeps its true original, not a value
                # an unrestored earlier cap left behind.
                caps.setdefault(cpu, current)
                if target < current:
                    plan[cpu] = target
            try:
                self._save(caps)
            except OSError as e:
                return f"cannot record original clock limits ({e})"
            for cpu, target in plan.items():
                try:
                    self._write(cpu, target)
                    got = self._read(cpu, "scaling_max_freq")
                except (OSError, ValueError) as e:
                    reason = f"cpu{cpu} scaling_max_freq write failed ({e})"
                    break
                if got > target + _HONOUR_SLACK_KHZ:
                    reason = f"cpu{cpu} driver did not honour scaling_max_freq ({got} kHz after writing {target} kHz)"
                    break
        if reason:
            self.restore()
            return reason
        return None

    def retarget(self, cpus: tuple[int, ...] | list[int], pct: int) -> str | None:
        """Move the cap of ``cpus`` to ``pct`` % of their maximum, up or down,
        never above the recorded original. Records originals first like
        :meth:`apply`. None when the cap is live, else the reason it failed
        (the caller restores)."""
        reason = self.refusal(cpus)
        if reason:
            return reason
        with _LOCK:
            caps = self._load()
            for cpu in cpus:
                caps.setdefault(cpu, self._read(cpu, "scaling_max_freq"))
            try:
                self._save(caps)
            except OSError as e:
                return f"cannot record original clock limits ({e})"
            for cpu in cpus:
                floor = self._read(cpu, "cpuinfo_min_freq")
                with contextlib.suppress(OSError, ValueError):
                    floor = max(floor, self._read(cpu, "scaling_min_freq"))
                target = min(target_khz(self._read(cpu, "cpuinfo_max_freq"), floor, pct), caps[cpu])
                try:
                    self._write(cpu, target)
                    got = self._read(cpu, "scaling_max_freq")
                except (OSError, ValueError) as e:
                    return f"cpu{cpu} scaling_max_freq write failed ({e})"
                if got > target + _HONOUR_SLACK_KHZ:
                    return f"cpu{cpu} driver did not honour scaling_max_freq ({got} kHz after writing {target} kHz)"
        return None

    def restore(self) -> bool:
        """Write back every recorded original. True when nothing stays capped.

        Safe to call at any time and from any path (segment end, stop, abort,
        exit, start-up): with no record it does nothing.
        """
        with _LOCK:
            caps = self._load()
            if not caps:
                return True
            left: dict[int, int] = {}
            for cpu, original in caps.items():
                try:
                    self._write(cpu, original)
                except OSError as e:
                    log.error("cpu%d: restoring scaling_max_freq to %d kHz failed: %s", cpu, original, e)
                    left[cpu] = original
            try:
                self._save(left)
            except OSError as e:
                log.error("cannot update clock-cap record %s: %s", self.state_file, e)
            if left:
                return False
            log.info("restored scaling_max_freq on cpu %s", ",".join(str(c) for c in sorted(caps)))
            return True


def restore_stale(capper: FreqCapper | None = None) -> str | None:
    """Start-up guard: undo caps an earlier run left live (crash, kill).

    Call once the single-instance lock is held. Returns a line for the log
    when a stale cap was found, None when there was nothing to undo.
    """
    capper = capper or FreqCapper()
    if not capper.has_recorded():
        return None
    if capper.restore():
        return "Restored CPU clock limits (scaling_max_freq) left capped by an earlier run."
    return f"CPU clock limits left capped by an earlier run could not be restored; see {capper.state_file}."
