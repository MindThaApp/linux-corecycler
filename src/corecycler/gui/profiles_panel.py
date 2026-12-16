"""Workload profiles: tuning results, profile editor, apply and auto-switch."""

from __future__ import annotations

import logging
import threading
from dataclasses import replace
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from corecycler.gui import access_dialog
from corecycler.gui.style import theme
from corecycler.gui.widgets import limit_hint
from corecycler.gui.zensmu_tab import ZenSmuTab
from corecycler.power import cpu_online, os_power_mode
from corecycler.power.igpu_clock import IgpuClock
from corecycler.power.limits_ranges import FMAX_MAX_MHZ, FMAX_MIN_MHZ, IGPU_MAX_MHZ, IGPU_MIN_MHZ, WATTS_MAX, WATTS_MIN
from corecycler.power.zensmu import APU_MODES, ZenSmu
from corecycler.profiles import results as res
from corecycler.profiles import workload as wl
from corecycler.profiles.autoswitch import POLL_SECONDS, AutoSwitcher

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

NOW_UNKNOWN = "now ?"
EDITOR_TITLE = "Saved in profile (applies when the profile is applied)"
log = logging.getLogger(__name__)

YES = QMessageBox.StandardButton.Yes
_btn = ZenSmuTab._button  # shared button helper


def _spin(lo: int, hi: int, suffix: str) -> QSpinBox:
    s = QSpinBox()
    s.setRange(lo, hi)
    s.setSuffix(suffix)
    return s


class ProfilesPanel(QGroupBox):
    _call = Signal(object)

    def __init__(
        self,
        zen: ZenSmu | None = None,
        igpu: IgpuClock | None = None,
        base: Path | None = None,
        snapshot_rows: Callable[[], list[dict]] | None = None,
        is_tuning: Callable[[], bool] | None = None,
        async_io: bool = True,
        poll_seconds: float = POLL_SECONDS,
        clock_guard: Callable[..., bool | None] | None = None,
    ) -> None:
        super().__init__("Workload profiles")
        self._clock_guard = clock_guard
        self._zen = zen or ZenSmu()
        self._igpu = igpu or IgpuClock()
        self._base = base
        self._rows = snapshot_rows
        self._is_tuning = is_tuning or wl.default_is_tuning
        self._async = async_io
        self._results: list[res.TuningResult] = []
        self._card_max: int | None = None
        self._editing: str | None = None
        self._busy = False
        self._poll_busy = False
        self._switcher: AutoSwitcher | None = None
        self._call.connect(lambda fn: fn())
        self._build()
        self._timer = QTimer(self)
        self._timer.setInterval(int(poll_seconds * 1000))
        self._timer.timeout.connect(self._poll_switch)
        self.reload()

    def showEvent(self, event) -> None:
        """Re-read results and profiles whenever the panel comes into view,
        so ones saved elsewhere (another tab, the tuner, the command line) appear."""
        super().showEvent(event)
        self.reload(self._editing)

    # --- background helper ---------------------------------------------------

    def _bg(self, work: Callable[[], object], done: Callable[[object], None]) -> None:
        if not self._async:
            done(work())
            return

        def run() -> None:
            try:
                out = work()
            except Exception:
                log.exception("profiles background task failed")
                return
            self._call.emit(lambda: done(out))

        threading.Thread(target=run, daemon=True).start()

    # --- UI ----------------------------------------------------------------------

    def _build(self) -> None:
        v = QVBoxLayout(self)
        v.addWidget(QLabel("Tuning results"))
        self._res_table = QTableWidget(0, 4)
        self._res_table.setHorizontalHeaderLabels(["Name", "Type", "Proven clock", "Date"])
        self._res_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._res_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._res_table.horizontalHeader().setStretchLastSection(True)
        self._res_table.setMaximumHeight(160)
        v.addWidget(self._res_table)
        row = QHBoxLayout()
        _btn("Rename", "Give the selected tuning result a name of your own.", self._rename_result, row)
        _btn(
            "Hide",
            "Hide or show the selected result. Tested data is never removed.",
            self._toggle_hidden,
            row,
        )
        self._show_hidden = QCheckBox("Show hidden")
        self._show_hidden.toggled.connect(self._fill_results)
        row.addWidget(self._show_hidden)
        row.addStretch()
        v.addLayout(row)

        v.addWidget(QLabel("Profiles"))
        self._list = QListWidget()
        self._list.setMaximumHeight(150)
        self._list.currentItemChanged.connect(lambda *_: self._load_editor())
        v.addWidget(self._list)
        row = QHBoxLayout()
        self._apply_btn = _btn("Apply", "Show the planned steps, confirm, then apply the profile.", self._apply, row)
        _btn("New", "Create a new profile from the editor values.", self._new, row)
        _btn("Duplicate", "Copy the selected profile under a new name.", self._duplicate, row)
        _btn("Delete", "Delete the selected profile (asks first).", self._delete, row)
        row.addStretch()
        v.addLayout(row)

        form = QFormLayout()
        self._name = QLineEdit()
        self._cpu = QComboBox()
        self._gpu = QComboBox()
        self._fmax = _spin(FMAX_MIN_MHZ, FMAX_MAX_MHZ, " MHz")
        self._igpu_auto = QCheckBox("Automatic")
        self._igpu_auto.setToolTip("Let the driver choose; counts as the card maximum when checking proof.")
        self._igpu_mhz = _spin(IGPU_MIN_MHZ, IGPU_MAX_MHZ, " MHz")
        self._igpu_auto.toggled.connect(lambda on: self._igpu_mhz.setEnabled(not on))
        self._stapm = _spin(WATTS_MIN, WATTS_MAX, " W")
        self._slow = _spin(WATTS_MIN, WATTS_MAX, " W")
        self._fast = _spin(WATTS_MIN, WATTS_MAX, " W")
        self._flat = QCheckBox("Flat power")
        self._flat.setToolTip("Use the STAPM value for STAPM, slow and fast limits.")
        self._flat.toggled.connect(lambda on: (self._slow.setEnabled(not on), self._fast.setEnabled(not on)))
        self._mode = QComboBox()
        self._mode.addItems(["Not set by this profile", *APU_MODES])
        self._os_mode = QComboBox()
        self._os_mode.addItem(os_power_mode.NOT_SET, None)
        for m in os_power_mode.MODES:
            self._os_mode.addItem(os_power_mode.LABELS[m], m)
        self._os_mode.setToolTip(os_power_mode.TIP)
        self._os_mode.setAccessibleDescription(os_power_mode.TIP)
        self._cores = QComboBox()
        for mode in cpu_online.MODES:
            self._cores.addItem(cpu_online.MODE_LABELS[mode], mode)
        self._cores.setToolTip(
            "Switch CPU cores off while this profile is active. Helps some games; usually slower for AI. "
            "Undone by an all-cores profile or a reboot."
        )
        self._now: dict[str, QLabel] = {}
        ig = QHBoxLayout()
        ig.addWidget(self._igpu_auto)
        # Red while the persistent iGPU startup cap would set this value back.
        igpu_row = limit_hint.with_igpu_hint(self._igpu_mhz)
        self._igpu_auto.toggled.connect(igpu_row.update_hint)
        ig.addWidget(igpu_row)
        ig.addWidget(self._now_label("igpu"))
        for label, w in (
            ("Name", self._name),
            ("CPU result", self._cpu),
            ("GPU result", self._gpu),
            ("Fmax", self._with_now("fmax", limit_hint.with_fmax_hint(self._fmax))),
            ("iGPU cap", ig),
            ("STAPM", self._with_now("stapm", limit_hint.with_hint(self._stapm, "stapm"))),
            ("Slow PPT", self._with_now("slow", limit_hint.with_hint(self._slow, "slow"))),
            ("Fast PPT", self._with_now("fast", limit_hint.with_hint(self._fast, "fast"))),
            ("", self._flat),
            ("Mode", self._mode),
            ("OS power mode", self._with_now("os_mode", self._os_mode)),
            ("Cores", self._cores),
        ):
            form.addRow(label, w)
        # These values only reach the chip when the profile is applied or tried
        # (Try now); the "now" labels show what the chip is running. The live
        # boxes further down (Live on the chip) change other settings at once.
        self._editor_box = QGroupBox(EDITOR_TITLE)
        self._editor_box.setToolTip(
            "Editing these values only changes the saved profile. Press Save, then Apply above to send "
            'the profile to the chip, or Try now to send these values without saving. The grey "now" '
            "labels show what the chip runs right now. Settings this editor lacks (STAPM time, PBO limits, "
            "and so on) are in Live on the chip further down."
        )
        ev = QVBoxLayout(self._editor_box)
        ev.addLayout(form)
        row = QHBoxLayout()
        _btn("Save", "Save the editor values into the selected profile (nothing changes on the chip).", self._save, row)
        self._try_btn = _btn(
            "Try now",
            "Apply these values to the chip now without saving the profile",
            self._try_now,
            row,
        )
        row.addStretch()
        ev.addLayout(row)
        v.addWidget(self._editor_box)

        v.addWidget(QLabel("Auto-switch"))
        self._auto = QCheckBox("Switch profiles automatically")
        self._auto.setToolTip("Applies the matching proven profile when a listed program starts or stops.")
        self._auto.clicked.connect(self._toggle_auto)
        v.addWidget(self._auto)
        self._rules = QTableWidget(0, 2)
        self._rules.setHorizontalHeaderLabels(["Process pattern", "Profile"])
        self._rules.horizontalHeader().setStretchLastSection(True)
        self._rules.setMaximumHeight(130)
        v.addWidget(self._rules)
        drow = QHBoxLayout()
        drow.addWidget(QLabel("Default"))
        self._default = QComboBox()
        drow.addWidget(self._default, stretch=1)
        _btn("Add rule", "Add an empty rule row.", lambda: self._add_rule_row("", ""), drow)
        _btn("Remove rule", "Remove the selected rule row.", self._remove_rule, drow)
        _btn("Save rules", "Save the rules and default profile.", self._save_rules, drow)
        v.addLayout(drow)
        self._status = QLabel("")
        self._status.setWordWrap(True)
        self._status.setStyleSheet(f"color: {theme.COLOR_MUTED};")
        v.addWidget(self._status)

    def _now_label(self, key: str) -> QLabel:
        lab = QLabel(NOW_UNKNOWN)
        lab.setStyleSheet(f"color: {theme.COLOR_MUTED};")
        lab.setToolTip("What the chip is running right now (read-only).")
        self._now[key] = lab
        return lab

    def _with_now(self, key: str, widget: QWidget) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(widget)
        row.addWidget(self._now_label(key))
        row.addStretch()
        return row

    def set_now(self, **values: str | None) -> None:
        """Show what the chip runs now; None (unreadable) shows "now ?"."""
        for key, text in values.items():
            lab = self._now.get(key)
            if lab is not None:
                lab.setText(f"now {text}" if text else NOW_UNKNOWN)

    def _say(self, msg: str) -> None:
        self._status.setText(msg)

    # --- loading ---------------------------------------------------------------

    def reload(self, select: str | None = None) -> None:
        def work():
            rows = self._rows() if self._rows else None
            results = res.list_results(base=self._base, rows=rows)
            st = self._igpu.read()
            try:
                boot = limit_hint._read_igpu_boot()
            except Exception as e:  # a hint only
                log.info("iGPU startup cap status unreadable: %s", e)
                boot = None
            return results, (st.range_max if st else None), boot

        def done(out) -> None:
            self._results, self._card_max, boot = out
            if boot is not None:  # an unreadable status keeps the last one known
                limit_hint.set_igpu_boot(boot)
            self._fill_results()
            self._fill_profiles(select)
            self._fill_auto()

        self._bg(work, done)

    def _visible_results(self) -> list[res.TuningResult]:
        return [r for r in self._results if self._show_hidden.isChecked() or not r.hidden]

    def _fill_results(self, *_: object) -> None:
        shown = self._visible_results()
        self._res_table.setRowCount(len(shown))
        for i, r in enumerate(shown):
            clock = f"{r.proven_clock:g} MHz" if r.proven_clock else "-"
            name = r.name + (" (hidden)" if r.hidden else "") + (" (unproven)" if r.unproven else "")
            cells = [name, r.kind.upper(), clock, r.created[:10]]
            for c, text in enumerate(cells):
                it = QTableWidgetItem(text)
                it.setData(Qt.ItemDataRole.UserRole, r.id)
                it.setToolTip("\n".join([*r.history, r.unproven] if r.unproven else r.history) or r.tests)
                self._res_table.setItem(i, c, it)
        for combo, kind in ((self._cpu, "cpu"), (self._gpu, "gpu")):
            keep = combo.currentData()
            combo.clear()
            for r in self._results:
                if r.kind == kind and (not r.hidden or r.id == keep):
                    combo.addItem(r.name, r.id)
            i = combo.findData(keep)
            combo.setCurrentIndex(max(i, 0))

    def _fill_profiles(self, select: str | None = None) -> None:
        keep = select or self._current_name()
        self._list.blockSignals(True)
        self._list.clear()
        for p in wl.list_profiles(self._base):
            st = wl.check(p, self._results, self._card_max)
            it = QListWidgetItem(f"[{st.label}] {p.name}")
            it.setData(Qt.ItemDataRole.UserRole, p.name)
            it.setToolTip("Within proven limits" if st.proven else "\n".join(st.reasons))
            it.setForeground(Qt.GlobalColor.darkGreen if st.proven else Qt.GlobalColor.darkYellow)
            self._list.addItem(it)
            if p.name == keep:
                self._list.setCurrentItem(it)
        self._list.blockSignals(False)
        if self._list.currentItem() is None and self._list.count():
            self._list.setCurrentRow(0)
        self._load_editor()

    def _current_name(self) -> str | None:
        it = self._list.currentItem()
        return it.data(Qt.ItemDataRole.UserRole) if it else None

    def _selected_result(self) -> str | None:
        r = self._res_table.currentRow()
        it = self._res_table.item(r, 0) if r >= 0 else None
        return it.data(Qt.ItemDataRole.UserRole) if it else None

    # --- results ---------------------------------------------------------------

    def _rename_result(self) -> None:
        rid = self._selected_result()
        r = res.find_result(self._results, rid) if rid else None
        if r is None or r.stock:
            self._say("Select a tuned result to rename")
            return
        name, ok = QInputDialog.getText(self, "Rename result", "Name", text=r.name)
        if ok and res.rename_result(rid, name, self._base):
            self.reload()

    def _toggle_hidden(self) -> None:
        rid = self._selected_result()
        r = res.find_result(self._results, rid) if rid else None
        if r is None or r.stock:
            self._say("Select a tuned result to hide or show")
            return
        res.set_hidden(rid, not r.hidden, self._base)
        self.reload()

    # --- editor ----------------------------------------------------------------

    def _load_editor(self) -> None:
        name = self._current_name()
        p = wl.get_profile(name, self._base) if name else None
        self._editing = name if p else None
        if p is None:
            return
        self._name.setText(p.name)
        for combo, rid in ((self._cpu, p.cpu_result), (self._gpu, p.gpu_result)):
            i = combo.findData(rid)
            if i < 0:
                combo.addItem(f"(missing) {rid}", rid)
                i = combo.count() - 1
            combo.setCurrentIndex(i)
        self._fmax.setValue(int(p.fmax_mhz))
        self._igpu_auto.setChecked(p.igpu_max_mhz is None)
        self._igpu_mhz.setEnabled(p.igpu_max_mhz is not None)
        if p.igpu_max_mhz is not None:
            self._igpu_mhz.setValue(p.igpu_max_mhz)
        self._stapm.setValue(p.stapm_w)
        self._slow.setValue(p.slow_w)
        self._fast.setValue(p.fast_w)
        self._flat.setChecked(p.flat_power)
        self._slow.setEnabled(not p.flat_power)
        self._fast.setEnabled(not p.flat_power)
        self._mode.setCurrentIndex(max(self._mode.findText(p.mode or "Not set by this profile"), 0))
        self._cores.setCurrentIndex(max(self._cores.findData(p.cores), 0))
        self._os_mode.setCurrentIndex(max(self._os_mode.findData(p.os_power_mode), 0))

    def _from_editor(self) -> wl.WorkloadProfile:
        mode = self._mode.currentText()
        return wl.WorkloadProfile(
            name=self._name.text().strip(),
            cpu_result=self._cpu.currentData() or res.STOCK_CPU,
            gpu_result=self._gpu.currentData() or res.STOCK_GPU,
            fmax_mhz=self._fmax.value(),
            igpu_max_mhz=None if self._igpu_auto.isChecked() else self._igpu_mhz.value(),
            stapm_w=self._stapm.value(),
            slow_w=self._slow.value(),
            fast_w=self._fast.value(),
            mode=None if mode == "Not set by this profile" else mode,
            flat_power=self._flat.isChecked(),
            cores=self._cores.currentData() or "all",
            os_power_mode=self._os_mode.currentData(),
        )

    def _save(self) -> None:
        try:
            if self._editing is None:
                wl.add_profile(self._from_editor(), self._base)
            else:
                wl.update_profile(self._editing, self._from_editor(), self._base)
        except (ValueError, KeyError) as e:
            self._say(str(e))
            return
        self._editing = self._name.text().strip()
        self._say("Saved")
        self.reload(self._editing)

    def _new(self) -> None:
        taken = {p.name for p in wl.list_profiles(self._base)}
        n = 1
        while f"New profile {n}" in taken:
            n += 1
        p = self._from_editor()
        p.name = f"New profile {n}"
        try:
            wl.add_profile(p, self._base)
        except ValueError as e:
            self._say(str(e))
            return
        self.reload(p.name)

    def _duplicate(self) -> None:
        name = self._current_name()
        if not name:
            return
        try:
            copy = wl.duplicate_profile(name, self._base)
        except (KeyError, ValueError) as e:
            self._say(str(e))
            return
        self.reload(copy.name)

    def _delete(self) -> None:
        name = self._current_name()
        if not name:
            return
        ask = QMessageBox.question(self, "Delete profile", f"Delete profile {name!r}? This cannot be undone.")
        if ask == YES and wl.delete_profile(name, self._base):
            self._say(f"Deleted {name}")
            self.reload()

    # --- apply -----------------------------------------------------------------

    def _apply(self) -> None:
        name = self._current_name()
        self._apply_profile(wl.get_profile(name, self._base) if name else None)

    def _try_now(self) -> None:
        """Apply the editor values as they are, saved or not; nothing is written to the profile file."""
        prof = self._from_editor()
        prof.name = prof.name or "These values"
        self._apply_profile(prof, "try these values")

    def _apply_profile(self, prof: wl.WorkloadProfile | None, what: str = "apply a profile") -> None:
        if not access_dialog.ensure_access(self, what):
            return
        if prof is None or self._busy:
            return
        self._busy = True

        def work():
            if self._is_tuning():
                return None, None, None
            cur, card = wl.current_state(self._zen, self._igpu)
            return cur, card, wl.plan_apply(prof, self._results, cur, True, card)

        self._bg(work, lambda out: self._confirm_apply(prof, *out))

    def _confirm_apply(self, prof: wl.WorkloadProfile, cur, card, plan: wl.Plan | None) -> None:
        if plan is None:
            self._busy = False
            self._say("A tuning session is running; profiles cannot be applied now")
            return
        if self._clock_guard is not None:
            handled = self._clock_guard(
                lambda backed: self._apply_now(prof, cur, card, backed),
                new_fmax=prof.fmax_mhz,
                new_igpu=prof.igpu_max_mhz,
                cpu_result=prof.cpu_result,
            )
            if handled is not None:
                self._busy = False
                return
        steps = "\n".join(f"{i}. {s.label}" for i, s in enumerate(plan.steps, 1))
        unproven = not plan.proof.proven
        if unproven:
            text = (
                f"{prof.name} is UNPROVEN:\n- "
                + "\n- ".join(plan.proof.reasons)
                + "\n\nThese settings went beyond what was tested and can crash or corrupt data."
                + f"\n\nApply anyway?\n\nPlanned steps:\n{steps}"
            )
            title = "Apply unproven profile"
        else:
            text, title = f"Planned steps:\n{steps}\n\nApply {prof.name}?", "Apply profile"
        if QMessageBox.question(self, title, text) != YES:
            self._busy = False
            return

        def work():
            return wl.apply(
                prof,
                self._zen,
                self._igpu,
                self._results,
                allow_unproven=unproven,
                is_tuning=self._is_tuning,
                current=cur,
                card_max_mhz=card,
            )

        def done(rep) -> None:
            self._busy = False
            self._say(rep.message)

        self._bg(work, done)

    def _apply_now(self, prof: wl.WorkloadProfile, cur, card, backed: dict[int, int] | None) -> bool:
        """Apply in this thread (the clock-raise path), with backed-off CPU
        offsets in place of the result's own when given."""
        results = self._results
        if backed is not None:
            offsets = {str(c): v for c, v in sorted(backed.items())}
            results = [replace(r, offsets=offsets) if r.id == prof.cpu_result else r for r in results]
        rep = wl.apply(
            prof,
            self._zen,
            self._igpu,
            results,
            allow_unproven=True,
            is_tuning=self._is_tuning,
            current=cur,
            card_max_mhz=card,
        )
        self._say(rep.message)
        return rep.ok

    # --- auto-switch -------------------------------------------------------------

    def _fill_auto(self) -> None:
        auto = wl.load_store(self._base)["autoswitch"]
        self._auto.setChecked(bool(auto.get("enabled")))
        names = [p.name for p in wl.list_profiles(self._base)]
        self._default.clear()
        self._default.addItems(["", *names])
        self._default.setCurrentText(str(auto.get("default") or ""))
        self._rules.setRowCount(0)
        for r in auto.get("rules", []):
            if isinstance(r, dict):
                self._add_rule_row(str(r.get("pattern", "")), str(r.get("profile", "")))
        self._sync_timer()

    def _add_rule_row(self, pattern: str, profile: str) -> None:
        i = self._rules.rowCount()
        self._rules.insertRow(i)
        self._rules.setItem(i, 0, QTableWidgetItem(pattern))
        combo = QComboBox()
        combo.addItems([p.name for p in wl.list_profiles(self._base)])
        combo.setCurrentText(profile)
        self._rules.setCellWidget(i, 1, combo)

    def _remove_rule(self) -> None:
        r = self._rules.currentRow()
        if r >= 0:
            self._rules.removeRow(r)

    def _rules_from_table(self) -> list[dict]:
        out = []
        for i in range(self._rules.rowCount()):
            pat = self._rules.item(i, 0)
            combo = self._rules.cellWidget(i, 1)
            if pat and pat.text().strip() and combo and combo.currentText():
                out.append({"pattern": pat.text().strip(), "profile": combo.currentText()})
        return out

    def _save_rules(self) -> None:
        data = wl.load_store(self._base)
        data["autoswitch"]["rules"] = self._rules_from_table()
        data["autoswitch"]["default"] = self._default.currentText() or None
        wl.save_store(data, self._base)
        self._switcher = None
        self._say("Rules saved")

    def _toggle_auto(self, on: bool) -> None:
        if on:
            ask = QMessageBox.question(
                self,
                "Auto-switch",
                "Hardware settings will be changed automatically when a listed program starts or stops.\n"
                "Only proven profiles are applied, and never while tuning.\n\nTurn auto-switch on?",
            )
            if ask != YES:
                self._auto.setChecked(False)
                return
        data = wl.load_store(self._base)
        data["autoswitch"]["enabled"] = on
        wl.save_store(data, self._base)
        self._sync_timer()

    def _sync_timer(self) -> None:
        if self._auto.isChecked():
            self._timer.start()
        else:
            self._timer.stop()
            self._switcher = None

    def _make_switcher(self) -> AutoSwitcher:
        auto = wl.load_store(self._base)["autoswitch"]

        def is_proven(name: str) -> bool:
            p = wl.get_profile(name, self._base)
            return p is not None and wl.check(p, self._results, self._card_max).proven

        def apply_fn(name: str) -> bool:
            p = wl.get_profile(name, self._base)
            if p is None:
                return False
            cur, card = wl.current_state(self._zen, self._igpu)
            rep = wl.apply(
                p, self._zen, self._igpu, self._results, is_tuning=self._is_tuning, current=cur, card_max_mhz=card
            )
            self._call.emit(lambda: self._say(f"Auto-switch: {rep.message}"))
            return rep.ok

        return AutoSwitcher(auto.get("rules", []), auto.get("default"), apply_fn, is_proven, self._is_tuning)

    def _poll_switch(self) -> None:
        if self._poll_busy or self._busy:
            return
        if self._switcher is None:
            self._switcher = self._make_switcher()
        self._poll_busy = True
        sw = self._switcher
        self._bg(sw.poll, lambda _out: setattr(self, "_poll_busy", False))
