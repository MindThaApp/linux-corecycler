"""Warning before a clock goes above the one the tuned values were proven at."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from corecycler.tuner import clock_raise as cr

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger(__name__)

BACKOFF, ANYWAY = "backoff", "anyway"


class ClockRaiseDialog(QDialog):
    """Back off and re-test (recommended), apply anyway, or cancel."""

    def __init__(self, reasons: list[str], offsets: dict[int, int], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Clock above the proven clock")
        self.choice: str | None = None
        v = QVBoxLayout(self)
        text = QLabel(
            "\n".join(reasons) + "\n\nThe tuned Curve Optimizer values are untested at the higher clock "
            "and may crash or corrupt data there."
        )
        text.setWordWrap(True)
        v.addWidget(text)

        row = QHBoxLayout()
        row.addWidget(QLabel("Back off by"))
        self.steps = QSpinBox()
        self.steps.setRange(1, 50)
        self.steps.setValue(cr.DEFAULT_STEPS)
        self.steps.setSuffix(" steps")
        self.steps.setToolTip("How many CO steps each chosen core moves toward 0 (never past 0).")
        row.addWidget(self.steps)
        row.addStretch()
        v.addLayout(row)

        self.all_cores = QRadioButton("All cores")
        self.some_cores = QRadioButton("Selected cores")
        self.all_cores.setChecked(True)
        group = QButtonGroup(self)
        group.addButton(self.all_cores)
        group.addButton(self.some_cores)
        pick = QHBoxLayout()
        pick.addWidget(self.all_cores)
        pick.addWidget(self.some_cores)
        pick.addStretch()
        v.addLayout(pick)
        grid = QGridLayout()
        self.core_checks: dict[int, QCheckBox] = {}
        for i, (core, value) in enumerate(sorted(offsets.items())):
            box = QCheckBox(f"Core {core} ({value})")
            box.setChecked(True)
            box.setEnabled(False)
            grid.addWidget(box, i // 4, i % 4)
            self.core_checks[core] = box
        v.addLayout(grid)
        self.some_cores.toggled.connect(lambda on: [b.setEnabled(on) for b in self.core_checks.values()])

        self.deeper = QCheckBox("Search deeper again from there")
        self.deeper.setToolTip(
            "Instead of only re-testing the backed-off values, run a normal search\n"
            "that starts from them and goes as deep as the new clock allows."
        )
        v.addWidget(self.deeper)

        buttons = QDialogButtonBox()
        back = QPushButton("Back off and re-test (recommended)")
        back.setToolTip("Move the cores toward 0, apply the higher clock, then re-test at it.")
        anyway = QPushButton("Apply anyway")
        anyway.setToolTip("Apply the higher clock; the tuned values are marked unproven until re-tested.")
        buttons.addButton(back, QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton(anyway, QDialogButtonBox.ButtonRole.DestructiveRole)
        buttons.addButton(QDialogButtonBox.StandardButton.Cancel)
        back.clicked.connect(lambda: self._done(BACKOFF))
        anyway.clicked.connect(lambda: self._done(ANYWAY))
        buttons.rejected.connect(self.reject)
        v.addWidget(buttons)

    def _done(self, choice: str) -> None:
        self.choice = choice
        self.accept()

    def chosen_cores(self) -> list[int] | None:
        if self.all_cores.isChecked():
            return None
        return [c for c, b in self.core_checks.items() if b.isChecked()]


class ClockGuard:
    """Called before a clock is raised. ``apply(backed)`` performs the change
    (``backed`` = backed-off offsets on the back-off path, else None) and
    returns True when it was applied.

    Returns None when nothing is raised above a proven clock (the caller goes
    on as usual), else whether the change was applied.
    """

    def __init__(
        self,
        parent: QWidget,
        *,
        db_fn: Callable[[], object],
        smu_fn: Callable[[], object],
        tuner_fn: Callable[[], object],
        results_fn: Callable[[], list] | None = None,
        dialog_factory=ClockRaiseDialog,
    ) -> None:
        self._parent = parent
        self._db = db_fn
        self._smu = smu_fn
        self._tuner = tuner_fn
        self._results = results_fn or (lambda: [])
        self._dialog = dialog_factory

    def __call__(
        self,
        apply: Callable[[dict[int, int] | None], bool],
        *,
        new_fmax: float | None = None,
        new_igpu: int | None = None,
        cpu_result: str | None = None,
    ) -> bool | None:
        try:
            results = self._results()
            proven = cr.active_proven(self._db(), results)
        except Exception:
            log.exception("clock raise check failed")
            return None
        if cpu_result is not None and cpu_result != f"cpu-snap-{proven.snapshot_id}":
            return None  # not the active tuned values: the profile's own proof check covers it
        reasons = cr.raise_reasons(proven, new_fmax=new_fmax, new_igpu=new_igpu)
        if not reasons:
            return None
        dlg = self._dialog(reasons, proven.offsets, self._parent)
        if not dlg.exec() or dlg.choice is None:
            return False
        if dlg.choice == ANYWAY:
            ok = apply(None)
            if ok:
                cr.mark_unproven(proven, new_fmax=new_fmax, new_igpu=new_igpu, results=results, db=self._db())
            return ok
        return self._back_off(proven, dlg, apply, new_fmax)

    def _back_off(self, proven: cr.Proven, dlg, apply, new_fmax) -> bool:
        tuner = self._tuner()
        if tuner is not None and getattr(tuner, "is_running", False):
            QMessageBox.warning(self._parent, "Back off", "A tuning session is running; stop it first.")
            return False
        cores = dlg.chosen_cores()
        backed = cr.backed_off(proven, dlg.steps.value(), cores)
        smu = self._smu()
        if smu is None:
            QMessageBox.warning(
                self._parent, "Back off", "Curve Optimizer writes are unavailable; the clock was not raised."
            )
            return False
        failed = []
        # Lower the values before the clock goes up.
        for core, value in sorted(backed.items()):
            try:
                if not smu.set_co_offset(core, value):
                    failed.append(core)
            except Exception:
                log.exception("back-off write failed on core %d", core)
                failed.append(core)
        if failed:
            QMessageBox.warning(
                self._parent, "Back off", f"Cores {failed} could not be backed off; the clock was not raised."
            )
            return False
        if not apply(backed):
            return False
        if tuner is None:
            return True
        if dlg.deeper.isChecked():
            tuner.start_deeper(backed)
            return True
        spec = cr.retest_spec(proven, backed, cores, new_fmax=new_fmax)
        if spec is None:
            tuner.start_deeper(backed)
        else:
            tuner.start_clock_retest(spec)
        return True
