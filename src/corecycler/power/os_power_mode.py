"""Linux's power-profiles-daemon mode: power-saver, balanced or performance.

Read with ``powerprofilesctl get`` and set with ``powerprofilesctl set <mode>``.
The daemon is reached over the system D-Bus and polkit allows the active
desktop user and root, so the app runs the command as itself, also when it was
started with sudo (no ``runuser`` needed). The daemon remembers the mode across
reboots, so nothing is installed for boot.

Every call has a timeout and returns a result instead of raising.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
from collections.abc import Callable

log = logging.getLogger(__name__)

MODES = ("power-saver", "balanced", "performance")
LABELS = {"power-saver": "Power saver", "balanced": "Balanced", "performance": "Performance"}
NOT_SET = "Not set by this profile"
TIMEOUT_S = 10

Run = Callable[..., subprocess.CompletedProcess]


def _exe() -> str | None:
    return shutil.which("powerprofilesctl")


def available() -> bool:
    return _exe() is not None


def _run(args: list[str], run: Run) -> tuple[bool, str]:
    """(ok, stdout or the reason it failed)."""
    exe = _exe()
    if exe is None:
        return False, "powerprofilesctl is not installed (power-profiles-daemon)"
    try:
        r = run([exe, *args], capture_output=True, text=True, timeout=TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired:
        return False, "powerprofilesctl did not answer in time"
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"powerprofilesctl failed: {e}"
    if r.returncode != 0:
        return False, (r.stderr or "").strip() or f"powerprofilesctl exited with {r.returncode}"
    return True, (r.stdout or "").strip()


def get(run: Run = subprocess.run) -> str | None:
    """The mode in force, or None when it cannot be read."""
    ok, out = _run(["get"], run)
    if not ok:
        log.info("OS power mode not readable: %s", out)
        return None
    return out if out in MODES else None


def modes(run: Run = subprocess.run) -> list[str]:
    """The modes this machine offers (power-saver may be missing), in MODES order."""
    ok, out = _run(["list"], run)
    if not ok:
        return list(MODES)
    found = [m for m in MODES if f"{m}:" in out]
    return found or list(MODES)


def set_mode(mode: str, run: Run = subprocess.run) -> tuple[bool, str]:
    if mode not in MODES:
        return False, f"unknown OS power mode {mode!r}"
    ok, out = _run(["set", mode], run)
    if not ok and "AccessDenied" in out:
        ok, out = _set_via_helper(mode, run, out)
    return (True, f"OS power mode {LABELS[mode]}") if ok else (False, out)


def _set_via_helper(mode: str, run: Run, denied: str) -> tuple[bool, str]:
    """polkit refused the desktop user (e.g. a remote session with no seat): use
    the hardware access helper, which group zenwatt may run without a password."""
    from corecycler import access
    from corecycler.access.setup import helper_argv

    if access.use_helper() is None:
        return False, denied + " (set up hardware access to change it as a normal user)"
    try:
        r = run(helper_argv("hw", "power-mode", mode), capture_output=True, text=True, timeout=TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"zenwatt-helper failed: {e}"
    if r.returncode != 0:
        return False, (r.stderr or "").strip() or f"zenwatt-helper exited with {r.returncode}"
    return True, ""


TIP = (
    "Linux's power-profiles-daemon mode. The firmware Mode biases the chip's own boost policy; "
    "the OS power mode sets Linux's CPU energy preference. They stack. The daemon remembers the "
    "last mode across reboots, so no boot setup is needed."
)
