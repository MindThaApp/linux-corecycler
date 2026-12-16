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
        "Lift them for this run? They come back when the run ends."
    )


def clear_for_run(parent: QWidget | None, capper: FreqCapper | None = None) -> bool:
    """True when the run may start: no per-core limits are in force, or the
    user agreed and they were lifted (recorded, so :func:`put_back` restores
    them when the run ends). No, or a lift that fails, means no run."""
    try:
        cores = sorted(core_limits.current(capper))
        lingering = bool(cores) or core_limits.lingering(capper)
    except Exception as e:  # an unreadable record: the run waits rather than proving nothing
        log.error("per-core clock limits unreadable: %s", e)
        warn(parent, TITLE, f"Cannot tell whether per-core clock limits are in force ({e}); not starting.")
        return False
    if not lingering:
        return True
    if not ask(parent, TITLE, text_for(cores)):
        return False
    ok, msg = core_limits.suspend_for_run(capper)
    if not ok:
        warn(parent, TITLE, f"{msg}. The run was not started.")
        return False
    log.info("%s", msg)
    return True


def put_back(parent: QWidget | None, capper: FreqCapper | None = None) -> bool:
    """The run ended: put back the per-core limits lifted for it. Says so in
    a dialog and the log when they cannot come back. True when nothing is left to do."""
    try:
        ok, msg = core_limits.put_back(capper)
    except Exception as e:
        ok, msg = False, f"Per-core clock limits could not be put back after the run ({e})"
    if ok:
        if msg:
            log.info("%s", msg)
        return True
    log.error("%s", msg)
    warn(parent, TITLE, f"{msg}. They stay recorded and are tried again when ZenWatt exits or starts.")
    return False
