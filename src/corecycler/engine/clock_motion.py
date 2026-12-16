"""Moving clock caps for confirm slots: wobble and sweep.

* wobble: every 2-6 s the cap of the core under test is re-targeted to a
  random value within +/- ``wobble_pct`` of the clock step's target;
* sweep: the cap random-walks across [``sweep_min_pct``, 100] % of the
  maximum clock for the whole slot (the fixed clock steps are not used).

Caps go through :class:`FreqCapper`, which records every original before the
first write, so a cap left by a crash is undone at the next start.
"""

from __future__ import annotations

import logging
import random
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .freq_cap import FreqCapper

log = logging.getLogger(__name__)

MIN_INTERVAL_S = 2.0
MAX_INTERVAL_S = 6.0
FLOOR_PCT = 10


@dataclass(frozen=True, slots=True)
class ClockMotion:
    wobble_pct: int = 0
    sweep: bool = False
    sweep_min_pct: int = 40
    seed: int | None = None

    @property
    def active(self) -> bool:
        return self.sweep or self.wobble_pct > 0

    def describe(self) -> str:
        if self.sweep:
            return f"clock sweep {self.sweep_min_pct}-100 %"
        return f"clock wobble +/-{self.wobble_pct} %"


class ClockMover:
    """Moves one lane's cap on a daemon thread while a segment runs."""

    def __init__(
        self,
        capper: FreqCapper,
        cpus: tuple[int, ...] | list[int],
        motion: ClockMotion,
        rng: random.Random | None = None,
    ) -> None:
        self._capper = capper
        self._cpus = tuple(cpus)
        self._motion = motion
        self._rng = rng or random.Random(motion.seed)
        self._stop = threading.Event()
        self._cancelled = False
        self._thread: threading.Thread | None = None
        self._base = 100
        # The sweep walks on across segments; it starts at the top.
        self._walk = 100
        self.current_pct: int | None = None

    def next_pct(self) -> int:
        m = self._motion
        if m.sweep:
            lo = max(FLOOR_PCT, min(m.sweep_min_pct, 100))
            span = max(1, (100 - lo) // 4)
            self._walk = min(100, max(lo, self._walk + self._rng.randint(-span, span)))
            return self._walk
        lo = max(FLOOR_PCT, self._base - m.wobble_pct)
        hi = min(100, self._base + m.wobble_pct)
        return self._rng.randint(lo, hi)

    def interval(self) -> float:
        return self._rng.uniform(MIN_INTERVAL_S, MAX_INTERVAL_S)

    def step(self, stop: threading.Event | None = None) -> str | None:
        """Re-target once; None when the cap is live, else the reason."""
        pct = self.next_pct()
        # The stop event goes with the write: once stop() is asked for, the
        # capper refuses under its lock, so nothing lands after the restore.
        reason = self._capper.retarget(self._cpus, pct, cancel=stop or self._stop)
        if reason is None:
            self.current_pct = pct
        return reason

    def start(self, base_pct: int) -> str | None:
        """First cap for a segment, then the mover thread. A refusal leaves
        the segment running at whatever the caller restores to."""
        if self._cancelled:
            return "stopped"
        self._base = base_pct
        # A fresh event per segment: a thread from an earlier segment that
        # outlived its join keeps its own (set) event and can never re-arm.
        self._stop = threading.Event()
        reason = self.step()
        if reason:
            return reason
        self._thread = threading.Thread(target=self._loop, args=(self._stop,), name="clock-motion", daemon=True)
        self._thread.start()
        return None

    def cancel(self) -> None:
        """Stop for good without waiting (any thread): the run is ending."""
        self._cancelled = True
        self._stop.set()

    def stop(self) -> None:
        """Stop moving; the caller restores the original limit afterwards."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            if self._thread.is_alive():
                log.warning("clock motion thread still busy after stop; its next write is refused")
            self._thread = None

    def _loop(self, stop: threading.Event) -> None:
        while not stop.wait(self.interval()):
            try:
                reason = self.step(stop)
            except Exception as e:  # never let the mover end the slot
                reason = f"unexpected error ({e})"
            if reason:
                log.warning("clock motion stopped on cpu %s: %s", ",".join(map(str, self._cpus)), reason)
                return
