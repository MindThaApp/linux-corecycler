"""Shared base for the systemd files CoreCycler installs (root, or the access helper).

Every file it writes carries the marker line; files without it are never
overwritten or removed. systemctl runs with a list argv and a timeout, and
``dry_run`` only logs what would happen.
"""

from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger(__name__)

MARKER = "# Managed by CoreCycler"
SYSTEMCTL_TIMEOUT = 30
_MUTATING = {"daemon-reload", "enable", "disable", "start", "stop", "restart", "reset-failed"}


class SystemdManaged:
    def __init__(
        self,
        root: Path = Path("/"),
        run: Callable[..., Any] = subprocess.run,
        dry_run: bool = False,
    ) -> None:
        self._root = Path(root)
        self._run = run
        self._dry = dry_run

    @staticmethod
    def _ours(path: Path) -> bool:
        try:
            with open(path) as f:
                return any(line.strip() == MARKER for line in f)
        except OSError:
            return False

    def _via_helper(self) -> bool:
        """A normal user with the hardware access setup: root work goes through
        the helper (pkexec asks for the admin password; boot services only)."""
        if self._dry or self._root != Path("/") or os.geteuid() == 0:
            return False
        from corecycler import access

        return access.use_helper() is not None

    def _helper(self, *args: str) -> tuple[bool, str]:
        from corecycler.access.setup import PKEXEC_TIMEOUT_S, run_helper

        code, out, err = run_helper(list(args), self._run, timeout=PKEXEC_TIMEOUT_S, role="admin")
        return code == 0, (err or out).strip() or ("" if code == 0 else f"exit {code}")

    def _systemctl(self, *args: str) -> tuple[bool, str]:
        argv = ["systemctl", *args]
        if args and args[0] in _MUTATING and self._via_helper():
            return self._helper("systemctl", *args)
        if self._dry:
            log.info("dry-run: %s", " ".join(argv))
            return True, ""
        try:
            r = self._run(argv, capture_output=True, text=True, timeout=SYSTEMCTL_TIMEOUT)
        except (OSError, subprocess.SubprocessError) as e:
            return False, str(e)
        if r.returncode != 0:
            return False, (getattr(r, "stderr", "") or "").strip() or f"exit {r.returncode}"
        return True, ""

    def _install(self, kind: str, *fields: str) -> None:
        """Install one kind of boot-service files, built from ``fields`` by the
        templates in the root helper (never from free text). As a normal user
        the helper builds and writes them; as root they are built the same way
        here."""
        from corecycler.access import zenwatt_helper as templates

        if self._via_helper():
            ok, err = self._helper("system-install", kind, *fields)
            if not ok:
                raise OSError(f"could not install the {kind} files: {err}")
            return
        try:
            files = templates.render(kind, list(fields))
        except ValueError as e:
            raise OSError(str(e)) from e
        for rel, text, mode in files:
            self._write_file(self._root / rel, text, mode)

    def _write_file(self, path: Path, text: str, mode: int) -> None:
        """Write one managed file via a temp file and rename (logs only in dry run)."""
        if self._dry:
            log.info("dry-run: write %s", path)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp")
        try:
            with open(tmp, "w") as f:
                f.write(text)
            os.chmod(tmp, mode)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)

    def _remove_ours(self, path: Path) -> None:
        """Remove ``path`` only when it carries the marker line."""
        if self._ours(path):
            if self._dry:
                log.info("dry-run: remove %s", path)
            elif self._via_helper():
                ok, err = self._helper("system-remove", str(path.relative_to(self._root)))
                if not ok:
                    raise OSError(f"could not remove {path}: {err}")
            else:
                path.unlink(missing_ok=True)
