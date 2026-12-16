"""Password-free panic for a keyboard shortcut (sudoers drop-in, root only).

Writes ``/etc/sudoers.d/corecycler-panic`` letting ONE user run exactly
``<python> -I -m corecycler.main panic`` as root without a password, and
nothing else. The file carries the CoreCycler marker; a file without it is
never overwritten or removed. ``visudo -cf`` checks the new file before it is
moved into place, so a broken rule can never lock sudo.

Legacy, for the root launcher only. The rule runs the app's own (user-writable)
Python as root without a password. With the hardware access setup the panic
command works as the desktop user, so a shortcut can run it without sudo;
the install is refused when the app does not run as root.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from corecycler.systemd_files import MARKER

if TYPE_CHECKING:
    from collections.abc import Callable

SUDOERS_REL = "etc/sudoers.d/corecycler-panic"
VISUDO_TIMEOUT = 30
_USER_RE = re.compile(r"^[a-z_][a-z0-9_-]*\$?$")
# Characters sudoers treats specially (or a shell would) are refused outright.
_PATH_RE = re.compile(r"^/[A-Za-z0-9/._+-]+$")


def panic_command(python: str | None = None) -> list[str]:
    """The one command the rule allows. ``-I``: no current-folder or
    environment imports, so only the installed app can run."""
    return [os.path.abspath(python or sys.executable), "-I", "-m", "corecycler.main", "panic"]


def sudoers_text(user: str, python: str) -> str:
    if not _USER_RE.match(user) or user == "root":
        raise ValueError(f"invalid user name {user!r}")
    if not _PATH_RE.match(python):
        raise ValueError(f"unsupported interpreter path {python!r}")
    cmd = " ".join(panic_command(python))
    return (
        f"{MARKER}\n"
        f"# Lets {user} run the CoreCycler panic command (all undervolts and clock caps\n"
        "# to stock) without a password, for a keyboard shortcut. Nothing else.\n"
        f"{user} ALL=(root) NOPASSWD: {cmd}\n"
    )


def shortcut_help(python: str | None = None) -> str:
    cmd = "sudo -n " + " ".join(panic_command(python))
    return (
        "To bind it to a key in GNOME: Settings > Keyboard > View and Customise Shortcuts > "
        "Custom Shortcuts > Add Shortcut.\n"
        "  Name:     ZenWatt panic\n"
        f"  Command:  {cmd}\n"
        "  Shortcut: for example Ctrl+Alt+Shift+P"
    )


def writable_by_user(python: str, uid: int) -> list[str]:
    """Paths the command runs from that the user can change (each one lets that
    user run their own code as root through the rule)."""
    import corecycler

    out = []
    for p in (Path(python), Path(python).parent, Path(corecycler.__file__).parent):
        try:
            st = p.lstat()
        except OSError:
            continue
        if st.st_uid == uid:
            out.append(str(p))
    return out


class PanicSudoers:
    def __init__(
        self,
        root: Path = Path("/"),
        run: Callable[..., Any] = subprocess.run,
    ) -> None:
        self._root = Path(root)
        self._run = run

    @property
    def path(self) -> Path:
        return self._root / SUDOERS_REL

    @staticmethod
    def _ours(path: Path) -> bool:
        try:
            with open(path) as f:
                return any(line.strip() == MARKER for line in f)
        except OSError:
            return False

    def installed(self) -> bool:
        return self._ours(self.path)

    def install(self, user: str, python: str | None = None) -> tuple[bool, str]:
        if self._root == Path("/") and os.geteuid() != 0:
            return False, (
                "Not needed without sudo: with hardware access set up, a shortcut can run "
                "'corecycler panic' as you. (This legacy sudo rule needs ZenWatt running as root.)"
            )
        python = os.path.abspath(python or sys.executable)
        try:
            text = sudoers_text(user, python)
        except ValueError as e:
            return False, str(e)
        path = self.path
        if (path.exists() or path.is_symlink()) and not self._ours(path):
            return False, f"{path} exists and is not managed by ZenWatt; not overwriting"
        if not path.parent.is_dir():
            return False, f"{path.parent} does not exist; sudo is not set up for drop-in files"
        tmp = path.with_name(f".{path.name}.tmp")
        try:
            with open(tmp, "w") as f:
                f.write(text)
            os.chmod(tmp, 0o440)
            try:
                r = self._run(["visudo", "-cf", str(tmp)], capture_output=True, text=True, timeout=VISUDO_TIMEOUT)
            except (OSError, subprocess.SubprocessError) as e:
                return False, f"visudo could not check the rule ({e}); nothing installed"
            if r.returncode != 0:
                err = ((getattr(r, "stderr", "") or "") + (getattr(r, "stdout", "") or "")).strip()
                return False, f"visudo rejected the rule ({err or r.returncode}); nothing installed"
            os.replace(tmp, path)
        except OSError as e:
            return False, f"could not write {path}: {e}"
        finally:
            tmp.unlink(missing_ok=True)
        return True, f"Installed {path}"

    def remove(self) -> tuple[bool, str]:
        path = self.path
        if not path.exists() and not path.is_symlink():
            return True, "Not installed"
        if not self._ours(path):
            return False, f"{path} is not managed by ZenWatt; not removing"
        try:
            path.unlink()
        except OSError as e:
            return False, f"could not remove {path}: {e}"
        return True, f"Removed {path}"


def invoking_user() -> str:
    import pwd

    from corecycler.config.paths import invoking_uid

    return os.environ.get("SUDO_USER") or pwd.getpwuid(invoking_uid()).pw_name
