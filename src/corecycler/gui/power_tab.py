"""Power tab — APU power limits and live power telemetry via ZenSMU."""

from __future__ import annotations

import contextlib
import threading

from PySide6.QtCore import QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from corecycler.config.settings import load_settings
from corecycler.gui.style import theme
from corecycler.power.zensmu import MAX_WATTS, MIN_WATTS, PowerReading, ZenSmu

_RESET_NOTE = "Limits reset on reboot."
_TIPS = {
    "stapm": "STAPM: long-term sustained APU power limit, averaged over the STAPM window. " + _RESET_NOTE,
    "slow": "Slow PPT: medium-duration power limit between the Fast burst and STAPM. " + _RESET_NOTE,
    "fast": "Fast PPT: short-burst power ceiling for transient CPU and iGPU boost. " + _RESET_NOTE,
}


def _fmt_pair(now: float | None, limit: float | None) -> str:
    if now is None and limit is None:
        return "N/A"
    n = f"{now:.1f}" if now is not None else "?"
    lim = f"{limit:.0f}" if limit is not None else "?"
    return f"{n} / {lim} W"


class PowerTab(QWidget):
    _sample = Signal(object)

    def __init__(self, zen: ZenSmu | None = None) -> None:
        super().__init__()
        self._zen = zen or ZenSmu()
        self._polling = False
        self._sample.connect(self._on_sample)
        self._prefilled = False
        self._setup_ui()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._poll)
        if self._zen.available():
            self._timer.start(int(load_settings().poll_interval * 1000) or 2000)
            self._poll()

    def _setup_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)

        self._missing = QLabel("ZenSMU is not installed (zensmu not found). Power controls are disabled.")
        self._missing.setStyleSheet(f"color: {theme.COLOR_MUTED};")
        layout.addWidget(self._missing)

        live = QGroupBox("Live power")
        form = QFormLayout(live)
        self._lbl = {}
        for key, title in (("stapm", "STAPM"), ("fast", "Fast PPT"), ("slow", "Slow PPT"), ("tctl", "Tctl")):
            lab = QLabel("N/A")
            self._lbl[key] = lab
            form.addRow(title, lab)
        layout.addWidget(live)

        box = QGroupBox("Power limits")
        v = QVBoxLayout(box)
        f2 = QFormLayout()
        self._spin = {}
        for key, title in (("stapm", "STAPM (W)"), ("slow", "Slow (W)"), ("fast", "Fast (W)")):
            sp = QSpinBox()
            sp.setRange(MIN_WATTS, MAX_WATTS)
            sp.setValue(MIN_WATTS)
            sp.setToolTip(_TIPS[key])
            self._spin[key] = sp
            f2.addRow(title, sp)
        v.addLayout(f2)
        self._extreme = QCheckBox("Allow above 100 W")
        self._extreme.setToolTip("Passes --allow-extreme to zensmu, lifting its conservative soft limits.")
        v.addWidget(self._extreme)
        row = QHBoxLayout()
        self._apply_btn = QPushButton("Apply")
        self._apply_btn.setToolTip("Write the three limits to the APU. " + _RESET_NOTE)
        self._apply_btn.clicked.connect(self._apply)
        row.addWidget(self._apply_btn)
        row.addStretch()
        v.addLayout(row)
        self._status = QLabel("")
        v.addWidget(self._status)
        layout.addWidget(box)
        layout.addStretch()

        ok = self._zen.available()
        self._missing.setVisible(not ok)
        for w in (*self._spin.values(), self._extreme, self._apply_btn):
            w.setEnabled(ok)

    def _poll(self) -> None:
        if self._polling:
            return
        self._polling = True

        def work() -> None:
            reading = self._zen.telemetry()
            with contextlib.suppress(RuntimeError):  # tab already deleted
                self._sample.emit(reading)

        threading.Thread(target=work, daemon=True).start()

    def _on_sample(self, reading: PowerReading | None) -> None:
        self._polling = False
        if reading is None:
            for lab in self._lbl.values():
                lab.setText("N/A")
            return
        self._lbl["stapm"].setText(_fmt_pair(reading.stapm_w, reading.stapm_limit_w))
        self._lbl["fast"].setText(_fmt_pair(reading.fast_w, reading.fast_limit_w))
        self._lbl["slow"].setText(_fmt_pair(reading.slow_w, reading.slow_limit_w))
        self._lbl["tctl"].setText(f"{reading.tctl_c:.1f} C" if reading.tctl_c is not None else "N/A")
        if not self._prefilled:
            self._prefilled = True
            for key, lim in (
                ("stapm", reading.stapm_limit_w),
                ("slow", reading.slow_limit_w),
                ("fast", reading.fast_limit_w),
            ):
                if lim is not None:
                    self._spin[key].setValue(max(MIN_WATTS, min(MAX_WATTS, round(lim))))

    def _apply(self) -> None:
        s, sl, f = (self._spin[k].value() for k in ("stapm", "slow", "fast"))
        extreme = self._extreme.isChecked()
        err = self._zen.validate_limits(s, sl, f)
        if err:
            self._status.setText(err)
            return
        answer = QMessageBox.question(
            self,
            "Apply power limits",
            f"Set STAPM {s} W, Slow {sl} W, Fast {f} W?\nLimits reset on reboot.",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        ok, msg = self._zen.set_limits(s, sl, f, allow_extreme=extreme)
        self._status.setText(msg if msg else ("Applied" if ok else "Failed"))
        if ok:
            self._poll()

    def closeEvent(self, event) -> None:
        self._timer.stop()
        super().closeEvent(event)
