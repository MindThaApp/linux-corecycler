"""ZenSMU tab: live APU power plus every ZenSMU setting, via the zensmu CLI.

Each section is gated by the capabilities ``zensmu info`` reports. Every write
asks zensmu for its own ``--dry-run`` plan first, shows it in the confirmation
dialog, and only then runs the real command.
"""

from __future__ import annotations

import contextlib
import logging
import threading
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from corecycler.config.paths import mkdir_for_user, user_home
from corecycler.config.settings import load_settings
from corecycler.engine.freq_cap import FreqCapper
from corecycler.gui import access_dialog
from corecycler.gui.style import theme
from corecycler.gui.widgets import limit_hint
from corecycler.power import fmax_floor, os_power_mode, zenwatt_profile
from corecycler.power.boot_profile import BootProfile, BootProfileStatus, summary_text
from corecycler.power.igpu_boot import BootStatus, IgpuBoot
from corecycler.power.igpu_clock import IgpuClock, IgpuClockState
from corecycler.power.zensmu import (
    ACTIVE_PROFILE,
    PERSIST_ACTIONS,
    RESET_BASELINE,
    RESET_STOCK,
    ROLLBACK,
    SHAPER_BANDS,
    SHAPER_RESET,
    SHAPER_TIERS,
    PboInfo,
    PowerReading,
    ZenInfo,
    ZenSmu,
    profile_fmax,
    shaper_set_args,
)

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger(__name__)

_BOOT_NOTE = (
    "This applies at every boot. If the tune crashes during boot, zensmu's boot-loop crash guard "
    "blocks auto-apply on the next boot until you clear it (zensmu profile clear-guard)."
)
_NOT_SUPPORTED = " (not supported on this CPU)"
_CO_READONLY_TIP = "Read-only. Set per-core values in the Curve Optimizer tab so automatic re-apply keeps them."
_CO_READBACK_NOTE = "Current values: unknown (read-back unsupported)"


def _watts(v: float | None) -> str | None:
    return f"{round(v)} W" if v is not None else None


def _fmt_pair(now: float | None, limit: float | None) -> str:
    if now is None and limit is None:
        return "N/A"
    n = f"{now:.1f}" if now is not None else "?"
    lim = f"{limit:.0f}" if limit is not None else "?"
    return f"{n} / {lim} W"


_NOT_READABLE = "not readable"


def _boot_cap_warning(boot: BootStatus) -> str:
    when = f"within {boot.check_minutes} min" if boot.check_minutes else "at the next boot or sleep"
    return (
        f"Warning: the boot profile's iGPU startup cap of {boot.mhz} MHz is enforced by systemd and sets "
        f"this back {when}. To keep a new value, save a profile and use it at boot."
    )


def _extras_text(extras: zenwatt_profile.Extras) -> str:
    cpu = extras.cpu_clock_limit_mhz
    igpu = extras.igpu_max_mhz
    return (
        (f"CPU clock limit {cpu} MHz" if cpu else "no CPU clock limit")
        + (f", iGPU max clock {igpu} MHz" if igpu else ", iGPU clock automatic")
        + (f", OS power mode {os_power_mode.LABELS[extras.os_power_mode]}" if extras.os_power_mode else "")
    )


class _Spin(QDoubleSpinBox):
    """Spin box that only reports a value the user actually changed.

    With ``unset`` the minimum is an "unchanged" placeholder, so a field with
    no known current value is never sent.
    """

    def __init__(self, lo: float, hi: float, suffix: str = "", unset: bool = True) -> None:
        super().__init__()
        self.setDecimals(0)
        self._has_unset = unset
        self._dirty = False
        self._unset = lo
        self.setSuffix(suffix)
        self.set_bounds(lo, hi)
        self.valueChanged.connect(self._touch)

    def set_bounds(self, lo: float, hi: float) -> None:
        self._unset = lo - 1 if self._has_unset else lo
        self.blockSignals(True)
        self.setRange(self._unset, hi)
        if self._has_unset:
            self.setSpecialValueText(_NOT_READABLE)
            self.setValue(self._unset)
        self.blockSignals(False)
        self._dirty = False

    def _touch(self, _v: float) -> None:
        self._dirty = True

    def prefill(self, v: float) -> None:
        self.blockSignals(True)
        self.setValue(max(self._unset + (1 if self._has_unset else 0), min(self.maximum(), v)))
        self.blockSignals(False)
        self._dirty = False

    def sent(self) -> float | None:
        if not self._dirty or (self._has_unset and self.value() <= self._unset):
            return None
        return self.value()

    @property
    def editing(self) -> bool:
        """The user changed it and has not applied it yet."""
        return self._dirty

    def settle(self) -> None:
        """Applied: follow the live value again."""
        self._dirty = False


def _fill(btn: QPushButton, spin: QAbstractSpinBox) -> None:
    """Put the button's value in the box. Only the box changes; Apply still writes."""
    v = btn.property("fill_value")
    if v is not None:
        floor = spin.minimum() + 1 if getattr(spin, "_has_unset", False) else spin.minimum()
        spin.setValue(max(floor, min(spin.maximum(), v)))


class ZenSmuTab(QWidget):
    _sample = Signal(object)
    _slow = Signal(object)
    _caps_ready = Signal()

    def __init__(
        self,
        zen: ZenSmu | None = None,
        capabilities: frozenset[str] | None = None,
        shadow_provider: Callable[[], dict[int, int]] | None = None,
        igpu_clock: IgpuClock | None = None,
        igpu_boot: IgpuBoot | None = None,
        boot_profile: BootProfile | None = None,
        is_tuning: Callable[[], bool] | None = None,
        clock_guard: Callable[..., bool | None] | None = None,
        capper: FreqCapper | None = None,
    ) -> None:
        super().__init__()
        self._is_tuning = is_tuning
        # Holds an Fmax below the firmware floor as a Linux clock limit.
        self._capper = capper
        # Asked before a clock goes above the proven one (gui.clock_raise_dialog).
        self._clock_guard = clock_guard
        # The iGPU CO this tab last applied (None = unknown), for the panic record.
        self._igpu_clock = igpu_clock or IgpuClock()
        self._igpu_boot = igpu_boot or IgpuBoot()
        self._boot = BootStatus(False, None, 5)
        self._boot_profile = boot_profile or BootProfile()
        self._boot_prof = BootProfileStatus()
        self._zensmu_on: bool | None = None
        self._drift_off = False  # the user chose a value that differs from the startup one
        self._zen = zen or ZenSmu()
        self._shadow = shadow_provider
        self._polling = False
        self._slow_polling = False
        self._caps: frozenset[str] = frozenset()
        self._profiles: list[dict] = []
        self._setup_ui()
        self._sample.connect(self._on_sample)
        self._slow.connect(self._on_slow)
        self._caps_ready.connect(self._on_caps_ready)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._poll)
        available = self._zen.available()
        if capabilities is not None:
            self._apply_caps(capabilities, ZenInfo(caps=capabilities))
        else:
            self._apply_caps(frozenset(), ZenInfo())
            if available:
                threading.Thread(target=self._load_caps, daemon=True).start()
        if available:
            self._timer.start(int(load_settings().poll_interval * 1000) or 2000)
            self._poll()

    # --- UI -----------------------------------------------------------------

    def _group(self, title: str) -> tuple[QGroupBox, QVBoxLayout]:
        box = QGroupBox(title)
        box._base_title = title  # type: ignore[attr-defined]
        v = QVBoxLayout(box)
        self._body.addWidget(box)
        return box, v

    @staticmethod
    def _button(text: str, tip: str, slot: Callable[[], None], row: QHBoxLayout) -> QPushButton:
        b = QPushButton(text)
        b.setToolTip(tip)
        b.setAccessibleDescription(tip)
        b.clicked.connect(slot)
        row.addWidget(b)
        return b

    def _setup_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(4, 4, 4, 4)
        self._missing = QLabel("ZenSMU is not installed (zensmu not found). Its controls are disabled.")
        self._missing.setStyleSheet(f"color: {theme.COLOR_MUTED};")
        outer.addWidget(self._missing)
        summary = QHBoxLayout()
        self._boot_summary = QLabel("At boot: unknown")
        self._boot_summary.setWordWrap(True)
        self._boot_summary.setToolTip(
            "What ZenWatt applies at every boot and after sleep. It all comes from the profile used at boot "
            "(Boot profiles > Use at boot); the iGPU re-check is the corecycler-igpu-clock-check timer."
        )
        summary.addWidget(self._boot_summary, stretch=1)
        self._summary_change_btn = self._button(
            "Change",
            "Go to Boot profiles, where the boot profile and the iGPU re-check are set.",
            self._goto_boot,
            summary,
        )
        self._summary_stop_btn = self._button(
            "Stop re-applying",
            "Turn off the periodic iGPU clock check (corecycler-igpu-clock-check timer). The startup cap is "
            "still applied at boot and after sleep.",
            self._stop_igpu_recheck,
            summary,
        )
        self._summary_stop_btn.setEnabled(False)
        outer.addLayout(summary)

        scroll = QScrollArea()
        self._scroll = scroll
        scroll.setWidgetResizable(True)
        inner = QWidget()
        self._body = QVBoxLayout(inner)
        scroll.setWidget(inner)
        outer.addWidget(scroll, stretch=1)

        self._groups: dict[str, QGroupBox] = {}
        self._build_workload_profiles()
        self._build_live()
        self._build_co()
        self._build_shaper()
        self._build_profiles()
        self._build_persist()
        self._build_undo()
        self._build_panic_shortcut()
        self._body.addStretch()

        bottom = QHBoxLayout()
        self._extreme = QCheckBox("Allow extreme values")
        self._extreme.setToolTip("Passes --allow-extreme to zensmu, lifting its conservative soft limits.")
        bottom.addWidget(self._extreme)
        self._status = QLabel("")
        self._status.setWordWrap(True)
        bottom.addWidget(self._status, stretch=1)
        outer.addLayout(bottom)

    def _build_panic_shortcut(self) -> None:
        from corecycler.panic_shortcut import PanicSudoers

        box = QGroupBox("Panic shortcut")
        v = QVBoxLayout(box)
        self._panic_sudoers = PanicSudoers()
        self._panic_chk = QCheckBox("Allow the panic command without a password")
        self._panic_chk.setToolTip(
            "Adds /etc/sudoers.d/corecycler-panic so a keyboard shortcut can run the panic\n"
            "command (every undervolt and clock cap to stock) through sudo -n."
        )
        self._panic_chk.setChecked(self._panic_sudoers.installed())
        self._panic_chk.toggled.connect(self._toggle_panic_shortcut)
        v.addWidget(self._panic_chk)
        self._body.addWidget(box)

    def _toggle_panic_shortcut(self, checked: bool) -> None:
        from corecycler import panic_shortcut as ps
        from corecycler.config.paths import invoking_uid

        def revert() -> None:
            self._panic_chk.blockSignals(True)
            self._panic_chk.setChecked(not checked)
            self._panic_chk.blockSignals(False)

        if not checked:
            ok, msg = self._panic_sudoers.remove()
            self._say(msg)
            if not ok:
                revert()
            return
        user = ps.invoking_user()
        cmd = " ".join(ps.panic_command())
        risky = ps.writable_by_user(ps.panic_command()[0], invoking_uid())
        text = (
            f"This adds /etc/sudoers.d/corecycler-panic, which lets the user {user} run exactly this "
            f"command as root without a password:\n\n{cmd}\n\nNothing else is allowed. "
            "The file is checked with visudo before it is put in place."
        )
        if risky:
            text += (
                f"\n\nNote: {', '.join(risky)} can be changed by {user}, so code placed there would run as "
                "root through this rule."
            )
        if QMessageBox.question(self, "Panic shortcut", text + "\n\nAdd it?") != QMessageBox.StandardButton.Yes:
            revert()
            return
        ok, msg = self._panic_sudoers.install(user)
        if not ok:
            revert()
            self._say(msg)
            return
        self._say(msg)
        QMessageBox.information(self, "Panic shortcut", ps.shortcut_help())

    def _build_workload_profiles(self) -> None:
        from corecycler.gui.profiles_panel import ProfilesPanel

        self._workload_panel = ProfilesPanel(
            self._zen, self._igpu_clock, is_tuning=self._is_tuning, clock_guard=self._clock_guard
        )
        self._body.addWidget(self._workload_panel)

    def _build_live(self) -> None:
        live, v = self._group("Live power")
        self._groups["live"] = live
        form = QFormLayout()
        v.addLayout(form)
        self._lbl = {}
        for key, title in (("stapm", "STAPM"), ("fast", "Fast PPT"), ("slow", "Slow PPT"), ("tctl", "Tctl")):
            lab = QLabel("N/A")
            self._lbl[key] = lab
            form.addRow(title, lab)

    def _build_co(self) -> None:
        box, v = self._group("Curve Optimizer (via ZenSMU)")
        self._groups["co"] = box
        box.setToolTip(_CO_READONLY_TIP)
        self._co_note = QLabel(_CO_READBACK_NOTE)
        self._co_note.setStyleSheet(f"color: {theme.COLOR_MUTED};")
        v.addWidget(self._co_note)
        row = QHBoxLayout()
        self._co_check_btn = self._button(
            "Check undervolt is applied",
            "Briefly loads one core and compares power and clock at 0 and at the test value. "
            "Takes about a minute; refuses while tuning runs.",
            self._open_co_check,
            row,
        )
        row.addStretch()
        v.addLayout(row)

    def _open_co_check(self) -> None:
        from corecycler.gui.co_effect_dialog import CoEffectDialog

        CoEffectDialog(self).exec()

    def _show_igpu_clock(self, st: IgpuClockState | None, heal: bool = False) -> None:
        if st is None:
            self._workload_panel.set_now(igpu=None)
            limit_hint.set_igpu_boot(self._boot)
            return
        want = self._boot.mhz
        drifted = st.level != "manual" or st.od_max != want
        if (
            heal
            and self._boot.enabled
            and self._boot.check_minutes
            and want is not None
            and not self._drift_off
            and drifted
        ):
            was = st.od_max
            done, msg = self._igpu_clock.set_max(want)
            log.warning("iGPU clock drifted (mode %s, %s MHz): %s", st.level, was, msg)
            if done:
                st = self._igpu_clock.read() or st
        self._workload_panel.set_now(igpu="automatic" if st.level != "manual" else f"{st.od_max} MHz")
        limit_hint.set_igpu_boot(self._boot)

    def _show_igpu_boot(self, boot: BootStatus | None) -> None:
        if boot is not None:
            self._boot = boot
            if boot.enabled and not self._igpu_check.hasFocus():
                self._igpu_check.setValue(boot.check_minutes)
        self._show_boot_summary()

    def _show_boot_summary(self) -> None:
        self._boot_summary.setText(summary_text(self._boot_prof, self._boot, self._zensmu_on))
        self._summary_stop_btn.setEnabled(bool(self._boot.enabled and self._boot.check_minutes))

    def _goto_boot(self) -> None:
        box = self._groups["profiles"]
        self._scroll.ensureWidgetVisible(box)
        if self._boot_prof.source:
            idx = self._profile_combo.findData(self._boot_prof.source)
            if idx >= 0:
                self._profile_combo.setCurrentIndex(idx)
        self._igpu_check.setFocus()

    def _stop_igpu_recheck(self) -> None:
        if not access_dialog.ensure_access(self, "change a boot service"):
            return
        boot = self._boot
        if not boot.enabled or boot.mhz is None or not boot.check_minutes:
            return
        text = (
            f"Stop checking the iGPU clock every {boot.check_minutes} min?\n\n"
            f"The {boot.mhz} MHz startup cap is still applied at boot and after sleep. "
            "Writes /etc/corecycler/igpu-clock.conf and turns off the corecycler-igpu-clock-check timer."
        )
        if QMessageBox.question(self, "Stop re-applying", text) != QMessageBox.StandardButton.Yes:
            return
        ok, msg = self._igpu_boot.enable(boot.mhz, 0)
        self._say(msg)
        if ok:
            self._boot = BootStatus(True, boot.mhz, 0)
            self._igpu_check.setValue(0)
        self._show_boot_summary()
        self._show_igpu_clock(self._igpu_clock.read())

    def _guarded(self, apply: Callable[[], bool], **raised) -> bool:
        """Run ``apply``, first asking about a clock above the proven one."""
        if self._clock_guard is not None:
            handled = self._clock_guard(lambda _backed: apply(), **raised)
            if handled is not None:
                return handled
        return apply()

    def _build_shaper(self) -> None:
        box, v = self._group("Curve Shaper")
        self._groups["shaper"] = box
        row = QHBoxLayout()
        self._sh_all = _Spin(-50, 50)
        self._sh_all.setToolTip("Uniform margin across all 5 frequency tiers and 3 temperature bands.")
        row.addWidget(QLabel("All tiers"))
        row.addWidget(self._sh_all)
        self._sh_all_btn = self._button(
            "Apply all", "Apply the uniform margin to every tier.", self._apply_shaper_all, row
        )
        row.addStretch()
        v.addLayout(row)
        row2 = QHBoxLayout()
        self._sh_tier = QComboBox()
        self._sh_tier.addItems(SHAPER_TIERS)
        row2.addWidget(self._sh_tier)
        self._sh_band: dict[str, _Spin] = {}
        for band in SHAPER_BANDS:
            sp = _Spin(-50, 50)
            self._sh_band[band] = sp
            row2.addWidget(QLabel(band))
            row2.addWidget(sp)
        self._sh_tier_btn = self._button(
            "Apply tier", "Apply margins for one frequency tier.", self._apply_shaper_tier, row2
        )
        self._sh_reset_btn = self._button("Reset", "Reset every tier to 0 (shaper reset).", self._reset_shaper, row2)
        row2.addStretch()
        v.addLayout(row2)

    def _build_profiles(self) -> None:
        box, v = self._group("Boot profiles (ZenSMU)")
        self._groups["profiles"] = box
        self._profile_dir = user_home() / ".config" / "corecycler" / "zensmu-profiles"
        # CO read-back is unsupported on some CPUs, so ZenSMU only knows tuned
        # values once they are saved into a profile.
        box.setToolTip(
            f"Folder: {self._profile_dir}\n"
            "A profile is a ZenSMU TOML plus a ZenWatt settings file beside it (<name>.zenwatt.json) that "
            "holds the CPU clock limit and the iGPU clock. Save captures everything live, including the "
            "CO values set this session; Use at boot applies all of it at every boot and after sleep."
        )
        top = QHBoxLayout()
        self._profile_combo = QComboBox()
        self._profile_combo.setMinimumWidth(240)
        self._profile_combo.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._profile_combo.customContextMenuRequested.connect(self._profile_menu)
        top.addWidget(self._profile_combo, stretch=1)
        self._button("Refresh", "Rescan the profile folder.", self._refresh_slow, top)
        v.addLayout(top)
        row = QHBoxLayout()
        self._prof_apply_btn = self._button(
            "Apply",
            "Apply every part of the selected profile now: the ZenSMU limits (previewed first), then the CPU "
            "clock limit and the iGPU clock from its ZenWatt settings. Stops at the first part that fails.",
            self._apply_profile,
            row,
        )
        self._prof_boot_btn = self._button(
            "Use at boot",
            "Apply the selected profile at every boot and after sleep: makes it ZenSMU's active profile "
            "(/etc/zensmu/active.toml), sets the iGPU startup cap and the CPU clock limit from it. Replaces "
            "any startup cap or boot profile set before.",
            self._use_at_boot,
            row,
        )
        self._igpu_check = QSpinBox()
        self._igpu_check.setRange(0, 1440)
        self._igpu_check.setValue(5)
        self._igpu_check.setPrefix("iGPU re-check ")
        self._igpu_check.setSuffix(" min")
        self._igpu_check.setSpecialValueText("iGPU re-check off")
        self._igpu_check.setToolTip(
            "How often the iGPU startup cap is checked and put back if something reset it "
            "(corecycler-igpu-clock-check timer). 0 turns the check off. Saved by Use at boot."
        )
        self._igpu_check.setAccessibleName("iGPU re-check interval")
        row.addWidget(self._igpu_check)
        self._prof_noboot_btn = self._button(
            "Stop at boot",
            "Apply nothing at boot: disables zensmu-apply.service, the iGPU startup cap and the CPU clock limit "
            "service. The profile files stay.",
            self._stop_at_boot,
            row,
        )
        self._prof_validate_btn = self._button(
            "Validate", "Check schema, CPU and safety bounds.", self._validate_profile, row
        )
        self._prof_diff_btn = self._button("Diff", "Compare the profile with live state.", self._diff_profile, row)
        row.addStretch()
        v.addLayout(row)
        manage = QHBoxLayout()
        self._prof_rename_btn = self._button(
            "Rename",
            "Rename the profile and its settings file. An existing name is refused.",
            self._rename_profile,
            manage,
        )
        self._prof_dup_btn = self._button(
            "Duplicate", "Copy the profile and its settings file to a new name.", self._duplicate_profile, manage
        )
        self._prof_delete_btn = self._button(
            "Delete",
            "Move the profile and its settings file to the Trash (restorable). The boot profile cannot be deleted.",
            self._delete_profile,
            manage,
        )
        self._prof_export_btn = self._button(
            "Export",
            "Write the profile and its settings file to one .zenwatt-profile.zip.",
            self._export_profile,
            manage,
        )
        self._prof_import_btn = self._button(
            "Import",
            "Add a profile from a .zenwatt-profile.zip or a ZenSMU .toml. It is validated first, saved under a new "
            "name and never applied by itself.",
            self._import_profile,
            manage,
        )
        self._button("Open folder", f"Open {self._profile_dir} in the file manager.", self._open_profile_dir, manage)
        manage.addStretch()
        v.addLayout(manage)
        save = QHBoxLayout()
        self._profile_name = QLineEdit("corecycler")
        self._profile_name.setToolTip("Profile name. An existing file is never overwritten; a number is added.")
        save.addWidget(self._profile_name)
        self._prof_save_btn = self._button(
            "Save",
            "Capture everything live into a new profile: ZenSMU limits including Fast, the CO values set this "
            "session, the CPU clock limit and the iGPU clock. CO values are only proven at the Fmax you tuned at.",
            self._save_current,
            save,
        )
        v.addLayout(save)

    def _build_persist(self) -> None:
        box, v = self._group("Persistence")
        self._groups["persist"] = box
        box.setToolTip("ZenSMU's own boot service. Choose what applies at boot under Boot profiles > Use at boot.")
        self._persist_view = QLabel("Status: unknown")
        self._persist_view.setWordWrap(True)
        v.addWidget(self._persist_view)
        row = QHBoxLayout()
        self._persist_btns: dict[str, QPushButton] = {}
        tips = {
            "enable": "Enable zensmu-apply.service so the saved profile applies at boot.",
            "disable": "Disable zensmu-apply.service (and the enforce service).",
            "enforce-enable": "Enable the watchdog that restores limits overwritten by the firmware.",
            "enforce-disable": "Disable the enforce watchdog.",
        }
        labels = {
            "enable": "Enable",
            "disable": "Disable",
            "enforce-enable": "Enforce on",
            "enforce-disable": "Enforce off",
        }
        for action in labels:
            self._persist_btns[action] = self._button(
                labels[action], tips[action], lambda a=action: self._persist(a), row
            )
        row.addStretch()
        v.addLayout(row)

    def _build_undo(self) -> None:
        box, v = self._group("Undo")
        self._groups["undo"] = box
        row = QHBoxLayout()
        self._rollback_btn = self._button(
            "Rollback", "Restore the SMU state from before the last change.", self._rollback, row
        )
        self._reset_btn = self._button(
            "Reset to boot", "Restore the boot-time baseline snapshot.", self._reset_boot, row
        )
        self._stock_btn = self._button(
            "Reset to stock",
            "Revert CO/Shaper to 0, scalar to 1x and limits to fused factory defaults.",
            self._reset_stock,
            row,
        )
        row.addStretch()
        v.addLayout(row)

    # --- capability gating -----------------------------------------------------

    def _load_caps(self) -> None:
        self._zen.capabilities()
        with contextlib.suppress(RuntimeError):
            self._caps_ready.emit()

    def _on_caps_ready(self) -> None:
        self._apply_caps(self._zen.capabilities(), self._zen.info())

    def _apply_caps(self, caps: frozenset[str], info: ZenInfo) -> None:
        ok = self._zen.available()
        self._caps = caps
        self._missing.setVisible(not ok)

        def gate(key: str, supported: bool) -> None:
            box = self._groups[key]
            box.setEnabled(ok and supported)
            base = box._base_title  # type: ignore[attr-defined]
            box.setTitle(base if (supported or not ok) else base + _NOT_SUPPORTED)
            # A feature this CPU lacks is hidden rather than shown greyed out.
            box.setVisible(supported or not ok)

        gate("live", True)
        gate("co", "curve_optimizer_write" in caps)
        read_ok = "curve_optimizer_read" in caps
        self._co_note.setText("" if read_ok else _CO_READBACK_NOTE)
        self._co_note.setVisible(not read_ok)
        self._set_co_bounds(info)
        gate("shaper", "curve_shaper" in caps)
        # Profiles, persistence and undo work for whatever the CPU supports.
        any_cap = bool(caps)
        gate("profiles", any_cap)
        gate("persist", any_cap)
        gate("undo", any_cap)
        self._extreme.setEnabled(ok)
        if ok:
            self._refresh_slow()

    def _set_co_bounds(self, info: ZenInfo) -> None:
        lo, hi = info.co_min, info.co_max
        for sp in (self._sh_all, *self._sh_band.values()):
            sp.set_bounds(lo, hi)

    # --- async reads -----------------------------------------------------------

    def _poll(self) -> None:
        if self._polling:
            return
        self._polling = True

        def work() -> None:
            reading = self._zen.telemetry()
            with contextlib.suppress(RuntimeError):  # tab already deleted
                self._sample.emit(reading)

        threading.Thread(target=work, daemon=True).start()

    def _refresh_slow(self) -> None:
        if self._slow_polling or not self._zen.available():
            return
        self._slow_polling = True
        pbo_caps = bool(self._caps & {"pbo_limits", "pbo_scalar", "fmax_boost_limit"})

        def work() -> None:
            data = {
                "pbo": self._zen.pbo_get() if pbo_caps else None,
                "fmax_limit": fmax_floor.limit_mhz(self._clock_capper()),
                "persist": self._zen.persist_status(),
                "profiles": self._zen.profile_list(self._profile_dir),
                "igpu_clock": self._igpu_clock.read(),
                "igpu_boot": self._igpu_boot.status(),
                "os_power_mode": os_power_mode.get(),
                "boot_profile": self._boot_profile.status(),
            }
            with contextlib.suppress(RuntimeError):
                self._slow.emit(data)

        threading.Thread(target=work, daemon=True).start()

    def _on_sample(self, reading: PowerReading | None) -> None:
        self._polling = False
        if reading is None:
            for lab in self._lbl.values():
                lab.setText("N/A")
            self._workload_panel.set_now(stapm=None, slow=None, fast=None)
            return
        self._lbl["stapm"].setText(_fmt_pair(reading.stapm_w, reading.stapm_limit_w))
        self._lbl["fast"].setText(_fmt_pair(reading.fast_w, reading.fast_limit_w))
        self._lbl["slow"].setText(_fmt_pair(reading.slow_w, reading.slow_limit_w))
        self._lbl["tctl"].setText(f"{reading.tctl_c:.1f} C" if reading.tctl_c is not None else "N/A")
        self._workload_panel.set_now(
            stapm=_watts(reading.stapm_limit_w),
            slow=_watts(reading.slow_limit_w),
            fast=_watts(reading.fast_limit_w),
        )

    def _on_slow(self, data: dict) -> None:
        self._slow_polling = False
        self._show_igpu_boot(data.get("igpu_boot"))
        self._show_igpu_clock(data.get("igpu_clock"), heal=True)
        pbo: PboInfo | None = data.get("pbo")
        # The SMU sits at the floor when a Linux clock limit holds Fmax; that limit is the clock in force.
        limit = data.get("fmax_limit")
        fmax = limit if limit is not None else (pbo.fmax_mhz if pbo is not None else None)
        mode = data.get("os_power_mode")
        self._workload_panel.set_now(
            fmax=f"{round(fmax)} MHz" if fmax is not None else None,
            os_mode=os_power_mode.LABELS.get(mode) if mode else None,
        )
        self._persist_view.setText(_describe_persist(data.get("persist")))
        persist = data.get("persist")
        self._zensmu_on = persist.get("service_enabled") if isinstance(persist, dict) else None
        if isinstance(data.get("boot_profile"), BootProfileStatus):
            self._boot_prof = data["boot_profile"]
        self._show_boot_summary()
        self._profiles = data.get("profiles") or []
        current = self._profile_combo.currentData()
        self._profile_combo.clear()
        for row in self._profiles:
            tag = "" if row.get("valid") else " (invalid)"
            self._profile_combo.addItem(f"{row.get('name', '?')}{tag}", row.get("path"))
        idx = self._profile_combo.findData(current)
        if idx >= 0:
            self._profile_combo.setCurrentIndex(idx)

    # --- write flow ------------------------------------------------------------

    def _say(self, msg: str) -> None:
        self._status.setText(msg)

    def _run_confirmed(self, title: str, args: list[str], extra: str = "", refresh_telemetry: bool = True) -> bool:
        """Preview with zensmu --dry-run, confirm with the user, then write."""
        if not access_dialog.ensure_access(self, "change hardware settings"):
            return False
        extreme = self._extreme.isChecked()
        ok, plan = self._zen.run_write(args, allow_extreme=extreme, preview=True)
        if not ok:
            self._say(plan)
            return False
        text = (extra + "\n\n" if extra else "") + "Planned operations:\n" + plan
        answer = QMessageBox.question(self, title, text)
        if answer != QMessageBox.StandardButton.Yes:
            return False
        ok, msg = self._zen.run_write(args, allow_extreme=extreme)
        self._say(msg or ("Done" if ok else "Failed"))
        if ok:
            if refresh_telemetry:
                self._poll()
            self._refresh_slow()
        return ok

    def _clock_capper(self) -> FreqCapper:
        if self._capper is None:
            self._capper = FreqCapper()
        return self._capper

    def _lift_fmax_limit(self, reset: bool) -> None:
        """A reset lifts the Linux clock limit; a rollback or profile apply
        lifts it when the live Fmax no longer stands for it."""
        capper = self._clock_capper()
        ok = fmax_floor.lift(capper) if reset else fmax_floor.sync(self._zen, capper)
        if not ok:
            self._say("The Linux clock limit could not be lifted; it is retried at the next start")
        self._refresh_slow()

    def _apply_shaper_all(self) -> None:
        v = self._sh_all.sent()
        if v is None:
            self._say("Nothing changed")
            return
        self._run_confirmed("Apply Curve Shaper", shaper_set_args(all_margin=int(v)))

    def _apply_shaper_tier(self) -> None:
        temps = {b: int(v) for b, sp in self._sh_band.items() if (v := sp.sent()) is not None}
        if not temps:
            self._say("Nothing changed")
            return
        args = shaper_set_args(freq=self._sh_tier.currentText(), temps=temps)
        self._run_confirmed("Apply Curve Shaper", args)

    def _reset_shaper(self) -> None:
        self._run_confirmed("Reset Curve Shaper", SHAPER_RESET)

    # --- profiles --------------------------------------------------------------

    def _selected_profile(self) -> Path | None:
        path = self._profile_combo.currentData()
        if not path:
            self._say("No profile selected")
            return None
        return Path(path)

    def _validate_profile(self) -> bool:
        path = self._selected_profile()
        if path is None:
            return False
        ok, msg = self._zen.profile_check("validate", path, self._extreme.isChecked())
        self._say(msg)
        return ok

    def _diff_profile(self) -> None:
        path = self._selected_profile()
        if path is not None:
            self._say(self._zen.profile_check("diff", path, self._extreme.isChecked())[1])

    def _apply_profile(self) -> None:
        if not access_dialog.ensure_access(self, "apply a profile"):
            return
        path = self._selected_profile()
        if path is None or not self._validate_profile():
            return
        extras, err = zenwatt_profile.load_sidecar(path)
        if err:
            self._say(f"Not applied: {err}")
            return
        args = ["profile", "apply", str(path)]
        extra = f"Applies {path.name} to the hardware."
        new_fmax = profile_fmax(path)
        new_igpu = None
        if extras is not None:
            extra += f"\n\nThen, from its ZenWatt settings: {_extras_text(extras)}."
            if extras.cpu_clock_limit_mhz is not None:
                new_fmax = extras.cpu_clock_limit_mhz
            new_igpu = extras.igpu_max_mhz

        def write() -> bool:
            res = zenwatt_profile.apply_now(
                path,
                lambda: self._run_confirmed("Apply profile", args, extra),
                self._zen,
                self._clock_capper(),
                self._igpu_clock,
            )
            if res.applied:
                if res.failed:
                    res.notes.append("Undo > Rollback restores the ZenSMU state from before.")
                self._say(res.message())
            elif res.failed and res.failed[0] != "ZenSMU profile":
                self._say(res.message())
            limit_hint.refresh_all()
            self._show_igpu_clock(self._igpu_clock.read())
            self._refresh_slow()
            return res.ok

        self._guarded(write, new_fmax=new_fmax, new_igpu=new_igpu)

    def _save_profile(self, per_core: dict[int, int] | None) -> None:
        name = self._profile_name.text().strip() or "corecycler"
        reading = self._zen.telemetry()
        extras = zenwatt_profile.capture_extras(self._clock_capper(), self._igpu_clock)
        ok, msg, path = self._zen.save_profile(
            self._profile_dir,
            name,
            per_core,
            fast_w=reading.fast_limit_w if reading is not None else None,
            cores=self._zen.info().physical_cores,
            sidecar=zenwatt_profile.sidecar_text(extras),
        )
        self._say(msg)
        if ok and path is not None:
            valid, vmsg = self._zen.profile_check("validate", path, True)
            if not valid:
                self._say(f"{msg}; validation failed: {vmsg}")
            self._refresh_slow()

    def _save_current(self) -> None:
        offsets = self._shadow() if self._shadow else {}
        if offsets:
            pbo = self._zen.pbo_get()
            fmax = f"{pbo.fmax_mhz:g} MHz" if pbo is not None and pbo.fmax_mhz is not None else "unknown"
            values = ", ".join(f"core {c}: {v}" for c, v in sorted(offsets.items()))
            text = (
                f"The new profile will also contain the CO values set this session:\n\nCO {values}\n"
                f"Fmax {fmax} (the live value now)\n\n"
                "These CO values are only proven at the Fmax you tuned at. If that was different, "
                "set Fmax first and save again.\n\nSave the profile?"
            )
            if QMessageBox.question(self, "Save profile", text) != QMessageBox.StandardButton.Yes:
                return
        self._save_profile(offsets or None)

    # --- boot profile ----------------------------------------------------------

    def _use_at_boot(self) -> None:
        path = self._selected_profile()
        if path is None or not self._validate_profile():
            return
        extras, err = zenwatt_profile.load_sidecar(path)
        if err:
            self._say(f"Not set: {err}")
            return
        args = ["persist", "save", "--from", str(path), "--enable"]
        extreme = self._extreme.isChecked()
        ok, plan = self._zen.run_write(args, allow_extreme=extreme, preview=True)
        if not ok:
            self._say(plan)
            return
        text = f"Use {path.stem} at every boot and after sleep?\n\n"
        if extras is None:
            text += (
                "Warning: this profile has no ZenWatt settings file, so it sets no CPU clock limit and "
                "turns the iGPU startup cap off.\n\n"
            )
        else:
            text += f"From its ZenWatt settings: {_extras_text(extras)}, kept at boot and after sleep.\n\n"
        if self._boot_prof.name and self._boot_prof.name != path.stem:
            text += f"Replaces the boot profile {self._boot_prof.name}.\n\n"
        text += (
            "Writes /etc/zensmu/active.toml, /etc/corecycler/boot-profile.conf, /etc/corecycler/igpu-clock.conf "
            "and ZenWatt systemd services.\n\n" + _BOOT_NOTE + "\n\nPlanned operations:\n" + plan
        )
        new_fmax = profile_fmax(path)
        if extras is not None and extras.cpu_clock_limit_mhz is not None:
            new_fmax = extras.cpu_clock_limit_mhz

        def write() -> bool:
            if QMessageBox.question(self, "Use at boot", text) != QMessageBox.StandardButton.Yes:
                return False
            try:
                from corecycler.service_install import current_spec

                spec = current_spec()
            except Exception as e:
                self._say(f"Not set: cannot find this app's Python for the boot service ({e})")
                return False
            keep = self._igpu_check.value()
            res = zenwatt_profile.set_boot(
                path,
                lambda: self._zen.run_write(args, allow_extreme=extreme),
                self._igpu_boot,
                self._boot_profile,
                spec,
                keep,
            )
            self._say(res.message())
            self._boot = self._igpu_boot.status()
            self._drift_off = False
            self._refresh_slow()
            return res.ok

        self._guarded(write, new_fmax=new_fmax, new_igpu=extras.igpu_max_mhz if extras else None)

    def _stop_at_boot(self) -> None:
        if not access_dialog.ensure_access(self, "change boot services"):
            return
        text = (
            "Apply nothing at boot?\n\nDisables zensmu-apply.service and removes the iGPU startup cap and the "
            "CPU clock limit service. The profile files and the live settings stay."
        )
        if QMessageBox.question(self, "Stop at boot", text) != QMessageBox.StandardButton.Yes:
            return
        res = zenwatt_profile.run_steps(
            [
                ("ZenSMU boot service off", lambda: self._zen.run_write(list(PERSIST_ACTIONS["disable"]))),
                ("iGPU startup cap off", self._igpu_boot.disable),
                ("CPU clock limit at boot off", self._boot_profile.disable),
            ]
        )
        self._say(res.message())
        self._boot = self._igpu_boot.status()
        self._refresh_slow()

    # --- profile files -----------------------------------------------------------

    def _boot_source(self) -> str | None:
        return self._boot_prof.source

    def _profile_menu(self, pos) -> None:
        from PySide6.QtWidgets import QMenu

        menu = QMenu(self)
        for label, slot in (
            ("Apply", self._apply_profile),
            ("Use at boot", self._use_at_boot),
            ("Rename", self._rename_profile),
            ("Duplicate", self._duplicate_profile),
            ("Delete", self._delete_profile),
            ("Export", self._export_profile),
            ("Open folder", self._open_profile_dir),
        ):
            menu.addAction(label, slot)
        menu.exec(self._profile_combo.mapToGlobal(pos))

    def _rename_profile(self) -> None:
        path = self._selected_profile()
        if path is None:
            return
        from PySide6.QtWidgets import QInputDialog

        name, ok = QInputDialog.getText(self, "Rename profile", "New name:", text=path.stem)
        if not ok:
            return
        done, msg, _new = zenwatt_profile.rename(path, name, self._boot_source())
        self._say(msg)
        if done:
            self._refresh_slow()

    def _duplicate_profile(self) -> None:
        path = self._selected_profile()
        if path is None:
            return
        done, msg, _new = zenwatt_profile.duplicate(path)
        self._say(msg)
        if done:
            self._refresh_slow()

    def _delete_profile(self) -> None:
        path = self._selected_profile()
        if path is None:
            return
        if zenwatt_profile.same_file(self._boot_source(), path):
            self._say(f"{path.stem} is used at boot; set another boot profile first, then delete it")
            return
        names = ", ".join(p.name for p in zenwatt_profile.files(path))
        text = f"Move the profile {path.stem} to the Trash?\n\nFiles: {names}\n\nYou can restore them from the Trash."
        if QMessageBox.question(self, "Delete profile", text) != QMessageBox.StandardButton.Yes:
            return
        done, msg = zenwatt_profile.trash(path, self._boot_source())
        self._say(msg)
        if done:
            self._refresh_slow()

    def _export_profile(self) -> None:
        path = self._selected_profile()
        if path is None:
            return
        from PySide6.QtWidgets import QFileDialog

        suggested = str(user_home() / zenwatt_profile.bundle_name(path))
        # The dialog asks before replacing an existing file.
        dest, _ = QFileDialog.getSaveFileName(
            self, "Export profile", suggested, "ZenWatt profile (*.zenwatt-profile.zip)"
        )
        if not dest:
            return
        self._say(zenwatt_profile.export_bundle(path, Path(dest), overwrite=True)[1])

    def _import_profile(self) -> None:
        from PySide6.QtWidgets import QFileDialog

        src, _ = QFileDialog.getOpenFileName(
            self,
            "Import profile",
            str(user_home()),
            "ZenWatt or ZenSMU profile (*.zenwatt-profile.zip *.zip *.toml)",
        )
        if not src:
            return
        ok, msg, _dest = zenwatt_profile.import_profile(
            Path(src), self._profile_dir, self._zen, self._extreme.isChecked()
        )
        self._say(msg)
        if ok:
            self._refresh_slow()

    def _open_profile_dir(self) -> None:
        with contextlib.suppress(OSError):
            mkdir_for_user(self._profile_dir)
        self._say(zenwatt_profile.open_folder(self._profile_dir)[1])

    # --- persistence and undo --------------------------------------------------

    def _persist(self, action: str) -> None:
        args = list(PERSIST_ACTIONS[action])
        fmax = profile_fmax(ACTIVE_PROFILE) if action == "enable" else None
        self._guarded(
            lambda: self._run_confirmed(f"Persistence: {action}", args, _BOOT_NOTE, refresh_telemetry=False),
            new_fmax=fmax,
        )

    def _rollback(self) -> None:
        if self._run_confirmed("Rollback", ROLLBACK, "Restores the state saved before the last change."):
            self._lift_fmax_limit(reset=False)

    def _reset_boot(self) -> None:
        if self._run_confirmed("Reset to boot baseline", RESET_BASELINE, "Restores the boot-time snapshot."):
            self._lift_fmax_limit(reset=True)

    def _reset_stock(self) -> None:
        text = "Reverts CO, Shaper, scalar, PBO and APU limits to factory."
        if self._run_confirmed("Reset to stock", RESET_STOCK, text):
            self._lift_fmax_limit(reset=True)

    def closeEvent(self, event) -> None:
        self._timer.stop()
        super().closeEvent(event)


def _describe_persist(st: dict | None) -> str:
    if not st:
        return "Status: unknown"
    prof = "present" if st.get("active_profile_exists") else "none"
    return (
        f"Active profile: {prof}; apply service: {st.get('service_state', '?')}; "
        f"enforce service: {st.get('enforce_service_state', '?')}; "
        f"boot guard tripped: {'yes' if st.get('boot_guard_tripped') else 'no'}"
    )
