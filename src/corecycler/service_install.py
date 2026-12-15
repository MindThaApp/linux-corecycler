"""Install, start and remove the background tuner service (systemd, root only)."""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

from corecycler.service import SERVICE_NAME
from corecycler.systemd_files import MARKER, SYSTEMCTL_TIMEOUT, SystemdManaged

log = logging.getLogger(__name__)

_UNIT_DIR = "etc/systemd/system"
# Exit codes that are answers, not failures: paused, quarantined, refused,
# engine aborted, already running, stopped by signal. Never restart on them.
_NO_RESTART = "3 4 5 6 7 130"
_USER_RE = re.compile(r"^[a-z_][a-z0-9_-]*\$?$")


@dataclass(frozen=True)
class ServiceSpec:
    """Everything the unit pins at install time (absolute paths only)."""

    python: str
    pythonpath: str
    owner: str
    trust_co_writes: bool = False
    co_reapply_minutes: int = 0
    tool_pins: dict[str, str] = field(default_factory=dict)


class ServiceStatus(NamedTuple):
    installed: bool
    enabled: bool
    active: bool


def _value(text: str) -> str:
    """One systemd word: refuse what cannot be quoted safely, escape specifiers."""
    if any(c in text for c in '"\\$\n\r') or any(ord(c) < 32 for c in text):
        raise ValueError(f"unsupported character in {text!r}")
    return text.replace("%", "%%")


def unit_text(spec: ServiceSpec) -> str:
    if not _USER_RE.match(spec.owner):
        raise ValueError(f"invalid user name {spec.owner!r}")
    for path in (spec.python, spec.pythonpath, *spec.tool_pins.values()):
        if not os.path.isabs(path):
            raise ValueError(f"not an absolute path: {path!r}")
    if not 0 <= spec.co_reapply_minutes <= 1440:
        raise ValueError("re-apply minutes must be 0-1440")
    env = {
        "CORECYCLER_USER": spec.owner,
        "PYTHONPATH": spec.pythonpath,
        "PYTHONUNBUFFERED": "1",
        "QT_QPA_PLATFORM": "offscreen",
        **{k: v for k, v in sorted(spec.tool_pins.items()) if re.match(r"^CORECYCLER_[A-Z0-9_]+_BIN$", k)},
    }
    args = ["service", "--co-reapply-minutes", str(spec.co_reapply_minutes)]
    if spec.trust_co_writes:
        args.append("--trust-co-writes")
    env_lines = "".join(f'Environment="{k}={_value(v)}"\n' for k, v in env.items())
    return (
        f"{MARKER}\n"
        "[Unit]\n"
        "Description=CoreCycler Auto-Tuner (continue tuning after a crash)\n"
        "After=systemd-modules-load.service\n"
        "StartLimitIntervalSec=900\n"
        "StartLimitBurst=4\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"{env_lines}"
        f'ExecStart="{_value(spec.python)}" -m corecycler.main {" ".join(args)}\n'
        "Restart=on-failure\n"
        "RestartSec=30\n"
        f"RestartPreventExitStatus={_NO_RESTART}\n"
        "SuccessExitStatus=3 4\n"
        "KillMode=mixed\n"
        "TimeoutStopSec=90\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def current_spec() -> ServiceSpec:
    """The spec for this app as it runs now: its Python, its source tree, the
    user whose data it uses, the trust/re-apply settings and every tool path
    it resolves (pinned, so the root service never reads them from $HOME)."""
    import pwd

    import corecycler
    from corecycler.config import tools
    from corecycler.config.paths import OWNER_ENV, invoking_uid
    from corecycler.config.settings import load_settings, trust_co_writes_enabled

    owner = os.environ.get("SUDO_USER") or os.environ.get(OWNER_ENV) or pwd.getpwuid(invoking_uid()).pw_name
    settings = load_settings()
    tools.load_configured_paths()
    pins = {}
    for key in tools.TOOLS:
        resolution = tools.resolve(key)
        if resolution.path is not None:
            pins[tools.env_var(key)] = str(resolution.path)
    return ServiceSpec(
        python=os.path.abspath(sys.executable),
        pythonpath=str(Path(corecycler.__file__).resolve().parents[1]),
        owner=owner,
        trust_co_writes=trust_co_writes_enabled(settings),
        co_reapply_minutes=settings.co_reapply_minutes,
        tool_pins=pins,
    )


class TunerService(SystemdManaged):
    @property
    def unit_path(self) -> Path:
        return self._root / _UNIT_DIR / SERVICE_NAME

    def _write(self, text: str) -> None:
        path = self.unit_path
        if self._dry:
            log.info("dry-run: write %s", path)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp")
        try:
            with open(tmp, "w") as f:
                f.write(text)
            os.chmod(tmp, 0o644)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)

    def _refuse_foreign(self) -> str | None:
        p = self.unit_path
        if (p.exists() or p.is_symlink()) and not self._ours(p):
            return f"{p} exists and is not managed by CoreCycler; not overwriting"
        return None

    def status(self) -> ServiceStatus:
        installed = self._ours(self.unit_path)
        if not installed:
            return ServiceStatus(False, False, False)
        enabled, _ = self._systemctl("is-enabled", SERVICE_NAME)
        active, _ = self._systemctl("is-active", SERVICE_NAME)
        return ServiceStatus(True, enabled, active)

    def enable(self, spec: ServiceSpec) -> tuple[bool, str]:
        """Write the unit and enable it for the next boot. Does not start it."""
        refusal = self._refuse_foreign()
        if refusal:
            return False, refusal
        try:
            text = unit_text(spec)
        except ValueError as e:
            return False, f"Cannot install the service: {e}"
        try:
            self._write(text)
        except OSError as e:
            return False, f"Could not write {self.unit_path}: {e}"
        for args in (("daemon-reload",), ("enable", SERVICE_NAME)):
            ok, err = self._systemctl(*args)
            if not ok:
                return False, f"systemctl {args[0]} failed: {err}"
        return True, "Tuning will continue automatically after a crash"

    def refresh(self, spec: ServiceSpec) -> tuple[bool, str]:
        """Rewrite our unit when the app's paths or settings changed since install."""
        if not self._ours(self.unit_path):
            return False, "The background service is not installed"
        try:
            text = unit_text(spec)
        except ValueError as e:
            return False, f"Cannot update the service: {e}"
        try:
            if self.unit_path.read_text() == text:
                return True, ""
            self._write(text)
        except OSError as e:
            return False, f"Could not update {self.unit_path}: {e}"
        ok, err = self._systemctl("daemon-reload")
        return (True, "") if ok else (False, f"systemctl daemon-reload failed: {err}")

    def start(self, spec: ServiceSpec | None = None) -> tuple[bool, str]:
        if spec is not None:
            ok, msg = self.refresh(spec)
            if not ok:
                return False, msg
        elif not self._ours(self.unit_path):
            return False, "The background service is not installed"
        ok, err = self._systemctl("start", "--no-block", SERVICE_NAME)
        return (True, "") if ok else (False, f"systemctl start failed: {err}")

    def last_failure(self) -> tuple[str, str] | None:
        """(run id, reason) when the service's last run ended in failure, else None.

        The reason is that one run's own messages from the journal, without the
        log-format lines and systemd's exit lines.
        """
        if self._dry:
            return None
        try:
            r = self._run(
                ["systemctl", "is-failed", SERVICE_NAME], capture_output=True, text=True, timeout=SYSTEMCTL_TIMEOUT
            )
            if r.returncode != 0:
                return None
            r = self._run(
                ["systemctl", "show", "-p", "InvocationID", "--value", SERVICE_NAME],
                capture_output=True,
                text=True,
                timeout=SYSTEMCTL_TIMEOUT,
            )
            run_id = (r.stdout or "").strip()
            if not run_id:
                return run_id, "The background service stopped with an error."
            r = self._run(
                ["journalctl", f"_SYSTEMD_INVOCATION_ID={run_id}", "-o", "cat", "--no-pager", "-q"],
                capture_output=True,
                text=True,
                timeout=SYSTEMCTL_TIMEOUT,
            )
        except (OSError, subprocess.SubprocessError) as e:
            log.info("Service failure reason not readable: %s", e)
            return None
        lines = [
            ln.strip()
            for ln in (r.stdout or "").splitlines()
            if ln.strip()
            and not re.match(r"\d{4}-\d{2}-\d{2} \d", ln)  # log-format lines
            and SERVICE_NAME not in ln  # systemd's own exit lines
        ]
        return run_id, "\n".join(lines[-6:]) or "The background service stopped with an error."

    def stop(self) -> tuple[bool, str]:
        """Abort the running session: SIGTERM reverts every core to its baseline."""
        ok, err = self._systemctl("stop", "--no-block", SERVICE_NAME)
        return (True, "") if ok else (False, f"systemctl stop failed: {err}")

    def disable(self) -> tuple[bool, str]:
        """Disable and remove our unit. Never stops a running session (the app
        refuses to turn this off while one runs)."""
        problems = []
        if self._ours(self.unit_path):
            ok, err = self._systemctl("disable", SERVICE_NAME)
            if not ok:
                problems.append(err)
            try:
                if self._dry:
                    log.info("dry-run: remove %s", self.unit_path)
                else:
                    self.unit_path.unlink(missing_ok=True)
            except OSError as e:
                return False, f"Could not remove {self.unit_path}: {e}"
            ok, err = self._systemctl("daemon-reload")
            if not ok:
                problems.append(err)
        if problems:
            return False, "Service removed, but systemctl reported: " + "; ".join(p for p in problems if p)
        return True, "Tuning no longer continues automatically after a crash"
