"""Shared base for the systemd files CoreCycler installs (root only).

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

    def _systemctl(self, *args: str) -> tuple[bool, str]:
        argv = ["systemctl", *args]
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
            else:
                path.unlink(missing_ok=True)
