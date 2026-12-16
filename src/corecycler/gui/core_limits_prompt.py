"""Before a tuning or stress run: per-core clock limits must not be in force.

A run that tests a core below its normal clock proves nothing about that core,
so the user is asked to lift the limits first. ``ask`` and ``warn`` are the
module-level dialogs (tests patch them).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from PySide6.QtWidgets import QMessageBox, QWidget

from corecycler.power import core_limits

if TYPE_CHECKING:
    from corecycler.engine.freq_cap import FreqCapper

log = logging.getLogger(__name__)

TITLE = "Per-core clock limits"


def ask(parent: QWidget | None, title: str, text: str) -> bool:
    buttons = QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
    reply = QMessageBox.question(parent, title, text, buttons, QMessageBox.StandardButton.No)
    return reply == QMessageBox.StandardButton.Yes


def warn(parent: QWidget | None, title: str, text: str) -> None:
    QMessageBox.warning(parent, title, text)


def text_for(cores: list[int]) -> str:
    names = ", ".join(f"C{c}" for c in cores) or "some cores"
    return (
        f"Per-core clock limits are active on {names}. A tuning run must run at full clock to prove anything. "
        "Lift them for this run?"
    )


def clear_for_run(parent: QWidget | None, capper: FreqCapper | None = None) -> bool:
    """True when the run may start: no per-core limits are in force, or the
    user agreed and they were lifted. No, or a lift that fails, means no run."""
    try:
        cores = sorted(core_limits.current(capper))
        lingering = bool(cores) or core_limits.lingering(capper)
    except Exception as e:  # an unreadable record: the run waits rather than proving nothing
        log.error("per-core clock limits unreadable: %s", e)
        warn(parent, TITLE, f"Cannot tell whether per-core clock limits are in force ({e}); not starting.")
        return False
    if not lingering:
        return True
    if not ask(parent, TITLE, text_for(cores) if cores else text_for([])):
        return False
    ok, msg = core_limits.apply({}, capper)
    if not ok:
        warn(parent, TITLE, f"{msg}. The run was not started.")
        return False
    log.info("%s for a tuning run", msg)
    return True
