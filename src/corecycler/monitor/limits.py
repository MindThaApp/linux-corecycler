"""Live power limits from ``zensmu telemetry --json``, and what is holding the chip back.

zensmu is unprivileged for telemetry. It is polled at most once a second from its own thread,
so a slow or hung binary never touches the GUI thread.
"""

from __future__ import annotations

import json
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

POLL_S = 1.0               # never more often than this
STALE_S = 4.0              # an older reading is not shown
RUN_TIMEOUT_S = 2.0
POWER_MARGIN = 0.03        # a value within 3% of its limit counts as "at the limit"
HEAT_C = 94.0              # Tctl from this temperature up counts as heat-limited

# zensmu key prefix -> label
LIMITS = (("stapm", "STAPM (sustained)"), ("slow", "Slow PPT"), ("ppt", "Fast PPT"),
          ("apu_slow", "APU slow PPT"))

POWER, HEAT, NONE = "power", "heat", "none"


@dataclass(frozen=True)
class LimitRow:
    key: str
    label: str
    value_w: float
    limit_w: float

    @property
    def used(self) -> float:
        """Fraction of the limit in use (1.0 = at the limit)."""
        return self.value_w / self.limit_w

    def at_limit(self, margin: float = POWER_MARGIN) -> bool:
        return self.used >= 1.0 - margin


@dataclass(frozen=True)
class LimitState:
    kind: str                       # POWER / HEAT / NONE
    text: str                       # badge text
    detail: str                     # tooltip
    rows: tuple[LimitRow, ...] = ()  # the limits that are at their ceiling


def _num(data: dict, key: str) -> float | None:
    v = data.get(key)
    return None if isinstance(v, bool) or not isinstance(v, (int, float)) else float(v)


def parse_limits(data: dict) -> list[LimitRow]:
    """Every power limit zensmu reports with both a value and a positive limit."""
    rows = []
    for key, label in LIMITS:
        value, limit = _num(data, f"{key}_value_w"), _num(data, f"{key}_limit_w")
        if value is not None and limit is not None and limit > 0:
            rows.append(LimitRow(key, label, value, limit))
    return rows


def limit_state(rows: list[LimitRow], tctl_c: float | None, heat_c: float = HEAT_C,
                margin: float = POWER_MARGIN) -> LimitState:
    """What limits the chip right now: heat first (it cannot be tuned away with a power limit), then power."""
    hit = tuple(r for r in rows if r.at_limit(margin))
    names = ", ".join(r.label for r in hit)
    if tctl_c is not None and tctl_c >= heat_c:
        extra = f" Also at a power limit: {names}." if hit else ""
        return LimitState(HEAT, "heat-limited", f"Tctl is {tctl_c:.0f} C (at or above {heat_c:.0f} C).{extra}", hit)
    if hit:
        return LimitState(POWER, "power-limited", f"At the limit (within {margin:.0%}): {names}.", hit)
    return LimitState(NONE, "within limits", "No power limit is reached and Tctl is below "
                                             f"{heat_c:.0f} C.")


def run_telemetry(binary: str) -> dict | None:
    try:
        proc = subprocess.run([binary, "telemetry", "--json"], capture_output=True, text=True,
                              timeout=RUN_TIMEOUT_S, check=False)
        data = json.loads(proc.stdout) if proc.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return data if isinstance(data, dict) else None


class TelemetryPoller:
    """Runs ``zensmu telemetry --json`` about once a second on a background thread."""

    def __init__(self, binary: str | None, runner: Callable[[str], dict | None] = run_telemetry,
                 interval_s: float = POLL_S, min_interval_s: float = POLL_S):
        self.binary = binary
        self._runner = runner
        self._interval = max(interval_s, min_interval_s)       # tests lower the floor, the app never does
        self._latest: tuple[float, dict] | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def available(self) -> bool:
        return self.binary is not None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def latest(self, now: float | None = None) -> dict | None:
        """The last reading, or None when there is none yet or it went stale."""
        got = self._latest
        now = time.monotonic() if now is None else now
        return got[1] if got and now - got[0] <= STALE_S else None

    def start(self) -> None:
        if not self.available or self.running:
            return
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, args=(self._stop,), name="zensmu-telemetry", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Ask the thread to end; it finishes its current call on its own (never joined from the GUI)."""
        self._stop.set()
        self._thread = None

    def _loop(self, stop: threading.Event) -> None:
        while not stop.is_set():
            began = time.monotonic()
            data = self._runner(self.binary)
            if data is not None and not stop.is_set():
                self._latest = (time.monotonic(), data)
            stop.wait(max(0.0, self._interval - (time.monotonic() - began)))
