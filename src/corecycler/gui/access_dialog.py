"""The one-time hardware access setup, offered only when it is needed.

ZenWatt opens without asking for anything, in read-only mode when it is not
root and the setup is not done. The first privileged action (or the status-bar
button) shows this dialog: what will be granted, to which files and why, then
Set up (pkexec, admin password once), Not now (stay read-only) or Details.
"""

from __future__ import annotations

import logging
import os
import subprocess
import threading
from typing import TYPE_CHECKING

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from corecycler import access
from corecycler.access import setup as access_setup
from corecycler.access import zenwatt_helper as helper

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger(__name__)

SECURITY_NOTE = (
    "Security note: any program running as you can then change CPU power/voltage settings, like other tuning tools."
)

INTRO = (
    "ZenWatt is in read-only mode. Monitoring, sensors and live values work; changing power, "
    "voltage and clock settings needs hardware access.\n\n"
    "A one-time setup, confirmed with your administrator password, will:\n"
    "  • create the group “zenwatt” and add you ({user}) to it\n"
    "  • let that group write the CPU tuning files (ryzen_smu), the CPU clock limit and core "
    "switches (cpufreq), the AMD GPU clock files, and read the CPU energy counter (RAPL)\n"
    "  • install a small root helper in /usr/local/lib/zenwatt that the group may run without a "
    "password, only for zensmu writes and the OS power mode\n\n"
    "After that ZenWatt runs as a normal app, with no password at startup. Installing boot "
    "services still asks for the administrator password each time."
)
UPDATE_INTRO = (
    "The hardware access helper installed on this computer is from another ZenWatt version. "
    "Update it to keep changing settings. This asks for your administrator password once."
)
RESTART_INTRO = (
    "Hardware access is set up, but this login session started before you joined the group "
    "“zenwatt”. Restart ZenWatt to use it now (or log out and back in)."
)
DONE_INTRO = "Hardware access is set up. ZenWatt can change hardware settings without a password."
RELOGIN_NOTE = "Group membership takes effect at your next login. ZenWatt can restart itself now to use it right away."


def details_text(state: access.AccessState) -> str:
    """Every file, rule and command the setup installs, and what works now."""
    files = "\n".join(f"  /{p}  group mode {g:o}" for p, g, _ in helper.PERM_FILES)
    gpu = "\n".join(
        f"  /sys/class/drm/card*/device/{n}  group mode {g:o} (amdgpu only)" for n, g, _ in helper.GPU_FILES
    )
    return (
        "Files that group zenwatt gets (owner stays root):\n"
        f"{files}\n{gpu}\n\n"
        "Installed:\n"
        f"  /{helper.LIB_DIR}/zenwatt-helper (root-owned copy; the app's own folder is never run as root)\n"
        f"  /{helper.UDEV_RULE} (re-applies the permissions when ryzen_smu, the GPU or RAPL appear)\n"
        f"  /{helper.PERMS_UNIT} (applies them at boot)\n"
        f"  /{helper.POLKIT_POLICY} and /{helper.POLKIT_RULES}\n"
        "    (group zenwatt runs the helper's zensmu and power-mode commands without a password,\n"
        "     and may switch power-profiles-daemon modes; everything else asks for the admin)\n\n"
        "Not covered: MSR registers (/dev/cpu/*/msr) need the CAP_SYS_RAWIO capability, not file\n"
        "permissions, so clock-stretch and per-core MSR power stay root-only. DIMM details from\n"
        "dmidecode stay root-only. Hardware errors are read from the kernel journal.\n\n"
        "The CPU energy counter is root-only by default because its fine-grained readings can leak\n"
        "information about other programs (a power side channel); the group can read it after setup.\n\n"
        "Undo: open this dialog from the status bar and choose Remove setup.\n\n"
        "What works now:\n  " + "\n  ".join([state.summary, *state.capability_lines()])
    )


class AccessSetupDialog(QDialog):
    """Set up / Not now / Details. ``run_setup`` etc. are injectable for tests."""

    def __init__(
        self,
        state: access.AccessState,
        reason: str = "",
        parent: QWidget | None = None,
        *,
        run_setup: Callable[[], tuple[bool, str]] = access_setup.run_setup,
        run_uninstall: Callable[[], tuple[bool, str]] = access_setup.run_uninstall,
        restart: Callable[[], None] | None = None,
        background: bool = True,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Hardware access")
        self.setMinimumWidth(560)
        self._state = state
        self._run_setup = run_setup
        self._run_uninstall = run_uninstall
        self._restart = restart or restart_app
        self._background = background
        self.result_ok = False
        self.message = ""

        lay = QVBoxLayout(self)
        if reason:
            r = QLabel(f"To {reason}, ZenWatt needs hardware access.")
            r.setWordWrap(True)
            r.setStyleSheet("font-weight: bold;")
            lay.addWidget(r)
        self._intro = QLabel(self._intro_text())
        self._intro.setWordWrap(True)
        lay.addWidget(self._intro)
        self._note = QLabel(SECURITY_NOTE)
        self._note.setWordWrap(True)
        self._note.setVisible(not state.ready and not state.needs_restart)
        lay.addWidget(self._note)
        self._status = QLabel("")
        self._status.setWordWrap(True)
        lay.addWidget(self._status)
        self._details = QPlainTextEdit(details_text(state))
        self._details.setReadOnly(True)
        self._details.setVisible(False)
        self._details.setMinimumHeight(260)
        lay.addWidget(self._details)

        row = QHBoxLayout()
        self.details_btn = QPushButton("Details")
        self.details_btn.setToolTip("Show every file and rule the setup touches")
        self.details_btn.clicked.connect(self._toggle_details)
        row.addWidget(self.details_btn)
        self.remove_btn = QPushButton("Remove setup")
        self.remove_btn.setToolTip("Remove the rules, the helper and your group membership (admin password)")
        self.remove_btn.clicked.connect(self._remove)
        self.remove_btn.setVisible(state.helper_installed and not state.is_root)
        row.addWidget(self.remove_btn)
        row.addStretch(1)
        self.later_btn = QPushButton("Not now")
        self.later_btn.setToolTip("Stay in read-only mode")
        self.later_btn.clicked.connect(self.reject)
        row.addWidget(self.later_btn)
        self.setup_btn = QPushButton(self._primary_label())
        self.setup_btn.setDefault(True)
        self.setup_btn.clicked.connect(self._primary)
        self.setup_btn.setVisible(not state.is_root and not state.ready)
        row.addWidget(self.setup_btn)
        lay.addLayout(row)
        if state.ready:
            self.later_btn.setText("Close")
            self.later_btn.setToolTip("")

    def _intro_text(self) -> str:
        s = self._state
        if s.is_root:
            return "ZenWatt is running as root, so it has full hardware access and needs no setup."
        if s.ready:
            return DONE_INTRO
        if s.needs_update:
            return UPDATE_INTRO
        if s.needs_restart:
            return RESTART_INTRO
        return INTRO.format(user=access.current_user() or "you")

    def _primary_label(self) -> str:
        s = self._state
        if s.needs_update:
            return "Update"
        if s.needs_restart:
            return "Restart ZenWatt"
        return "Set up"

    def _toggle_details(self) -> None:
        self._details.setVisible(not self._details.isVisible())
        self.details_btn.setText("Hide details" if self._details.isVisible() else "Details")
        self.adjustSize()

    def _primary(self) -> None:
        if self._state.needs_restart:
            self._restart()
            return
        self._status.setText("Waiting for the administrator password…")
        self._run(self._run_setup, self._setup_done)

    def _remove(self) -> None:
        self._status.setText("Waiting for the administrator password…")
        self._run(self._run_uninstall, self._remove_done)

    def _run(self, work: Callable[[], tuple[bool, str]], done: Callable[[bool, str], None]) -> None:
        """pkexec blocks until the password prompt closes: keep the window alive meanwhile."""
        for b in (self.setup_btn, self.remove_btn, self.later_btn):
            b.setEnabled(False)
        if not self._background:
            done(*work())
            return
        box: list[tuple[bool, str]] = []
        threading.Thread(target=lambda: box.append(work()), daemon=True).start()
        timer = QTimer(self)

        def poll() -> None:
            if box:
                timer.stop()
                done(*box[0])

        timer.timeout.connect(poll)
        timer.start(200)

    def _enable_buttons(self) -> None:
        for b in (self.setup_btn, self.remove_btn, self.later_btn):
            b.setEnabled(True)

    def _setup_done(self, ok: bool, msg: str) -> None:
        self._enable_buttons()
        self.result_ok, self.message = ok, msg
        if not ok:
            self._status.setText(f"Setup did not finish: {msg}")
            return
        self._state = access.detect()
        self._intro.setText(DONE_INTRO if self._state.ready else RELOGIN_NOTE)
        self._note.setVisible(False)
        self._status.setText("")
        self.remove_btn.setVisible(True)
        if self._state.ready:
            self.setup_btn.setVisible(False)
            self.later_btn.setText("Close")
        else:
            self.setup_btn.setText("Restart ZenWatt")
            self.later_btn.setText("Later")

    def _remove_done(self, ok: bool, msg: str) -> None:
        self._enable_buttons()
        self.message = msg
        if not ok:
            self._status.setText(f"Could not remove the setup: {msg}")
            return
        self._status.setText(
            "Hardware access removed. ZenWatt stays in read-only mode until it is set up again "
            "(your group membership ends at the next login)."
        )
        self.remove_btn.setVisible(False)
        self.setup_btn.setVisible(False)
        self.later_btn.setText("Close")
        self._state = access.detect()


def restart_app() -> None:
    """Relaunch with group zenwatt active (sg), then quit this instance."""
    argv = access_setup.restart_argv()
    try:
        subprocess.Popen(argv, start_new_session=True, close_fds=True)
    except OSError as e:
        log.warning("restart via sg failed: %s", e)
        return
    app = QApplication.instance()
    if app is not None:
        app.quit()


def ensure_access(parent: QWidget | None, reason: str) -> bool:
    """True when a privileged action may go ahead now; otherwise offer the setup.

    Root, or setup done and in effect: True at once (re-applying file
    permissions first when the hardware files lost them, e.g. after a driver
    reload). Otherwise the dialog explains and offers Set up / Not now; the
    action goes ahead only if access works when it closes.
    """
    state = access.detect()
    if state.ready:
        if not state.is_root and state.smu_present and not state.smu_writable:
            access_setup.repair_perms()
        return True
    AccessSetupDialog(state, reason, parent).exec()
    return access.detect().ready


def read_only() -> bool:
    """Neither root nor a working setup: privileged controls are offered via the setup."""
    return os.geteuid() != 0 and not access.detect().ready
