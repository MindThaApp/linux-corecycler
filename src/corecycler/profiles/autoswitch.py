"""Switch workload profiles when chosen programs start or stop."""

from __future__ import annotations

import fnmatch
import logging
import os
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger(__name__)

POLL_SECONDS = 3.0
HYSTERESIS_POLLS = 2


def default_process_lister(proc_root: Path = Path("/proc")) -> list[str]:
    """One lowercase string per process: its comm and its command line."""
    out: list[str] = []
    me = str(os.getpid())
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return out
    for p in entries:
        if not p.name.isdigit() or p.name == me:
            continue
        try:
            comm = (p / "comm").read_text(errors="replace").strip()
            cmd = (p / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace").strip()
        except OSError:
            continue
        out.append(f"{comm}\n{cmd}".lower())
    return out


def matches(pattern: str, procs: list[str]) -> bool:
    """Any ``|``-separated token: glob when it has wildcards, else a case-insensitive substring."""
    for tok in (t.strip().lower() for t in pattern.split("|")):
        if not tok:
            continue
        wild = any(c in tok for c in "*?[")
        for proc in procs:
            if (wild and any(fnmatch.fnmatchcase(part, tok) for part in (*proc.split("\n"), proc))) or (
                not wild and tok in proc
            ):
                return True
    return False


class AutoSwitcher:
    """Call :meth:`poll` every few seconds. A profile is applied only after the
    same choice held for ``HYSTERESIS_POLLS`` polls in a row; never while a
    tuning session runs and never for an unproven profile."""

    def __init__(
        self,
        rules: list[dict],
        default: str | None,
        apply_fn: Callable[[str], bool],
        is_proven: Callable[[str], bool],
        is_tuning: Callable[[], bool],
        lister: Callable[[], list[str]] = default_process_lister,
        clock: Callable[[], float] = time.monotonic,
        hysteresis: int = HYSTERESIS_POLLS,
        ready: Callable[[str], bool] | None = None,
    ) -> None:
        self.rules = rules
        self.default = default
        self._apply = apply_fn
        self._proven = is_proven
        self._tuning = is_tuning
        self._lister = lister
        self._clock = clock
        self._need = hysteresis
        self._waiting: str | None = None  # the profile whose not-ready warning was logged
        self._ready = ready  # False: skip this poll without giving up on the profile
        self.current: str | None = None
        self._cand: str | None = None
        self._count = 0
        self._tried: str | None = None
        self.last_poll = 0.0

    def desired(self, procs: list[str]) -> str | None:
        for r in self.rules:
            if isinstance(r, dict) and r.get("pattern") and r.get("profile") and matches(str(r["pattern"]), procs):
                return str(r["profile"])
        return self.default

    def poll(self) -> str | None:
        """One poll; returns the profile name when a switch was applied."""
        self.last_poll = self._clock()
        if self._tuning():
            self._cand, self._count = None, 0
            return None
        want = self.desired(self._lister())
        if want != self._cand:
            self._cand, self._count, self._tried = want, 1, None
        else:
            self._count += 1
        if want is None or want == self.current or self._count < self._need or want == self._tried:
            return None
        if self._ready is not None and not self._ready(want):
            if self._waiting != want:  # said once per wanted profile; retried at every poll
                log.warning("auto-switch: %r is not ready, trying again at the next poll", want)
                self._waiting = want
            return None
        self._waiting = None
        self._tried = want
        if not self._proven(want):
            log.warning("auto-switch: %r is unproven, not applying", want)
            return None
        if self._apply(want):
            log.info("auto-switch: applied profile %r", want)
            self.current = want
            return want
        log.warning("auto-switch: applying %r failed", want)
        return None
