"""Filesystem identity for persistent state — always the INVOKING user.

Under ``sudo corecycler``, ``Path.home()`` is ``/root``, which silently splits
the history database and settings into a second root-owned tree (sudo and
non-sudo runs then see different data). All persistent app state resolves
through :func:`user_home`, and :func:`fix_sudo_ownership` hands root-created
files back to the user so a later non-sudo run can still write them.
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path

# The background service runs as root with no SUDO_USER; it names the user whose
# data it works on here, so it shares the GUI's database, settings and logs.
OWNER_ENV = "CORECYCLER_USER"


def _service_owner():
    """passwd entry named by CORECYCLER_USER, only for root without SUDO_USER."""
    if os.environ.get("SUDO_USER"):
        return None
    name = os.environ.get(OWNER_ENV, "").strip()
    if not name or name == "root":
        return None
    import pwd

    try:
        return pwd.getpwnam(name)
    except KeyError:
        return None


def user_home() -> Path:
    """Home directory of the invoking user — SUDO_USER-aware under sudo."""
    if os.geteuid() == 0:
        sudo_user = os.environ.get("SUDO_USER")
        if sudo_user and sudo_user != "root":
            import pwd

            with contextlib.suppress(KeyError):
                return Path(pwd.getpwnam(sudo_user).pw_dir)
        owner = _service_owner()
        if owner is not None:
            return Path(owner.pw_dir)
    return Path.home()


def monitor_config_dir() -> Path:
    """Settings of the Monitor tab (``~/.config/corecycler/monitor``)."""
    return user_home() / ".config" / "corecycler" / "monitor"


def monitor_data_dir() -> Path:
    """Recorded sensor history of the Monitor tab (``~/.local/share/corecycler/monitor``)."""
    return user_home() / ".local" / "share" / "corecycler" / "monitor"


def unique_file(path: Path) -> Path:
    """``path`` if nothing is there, else ``name (2).ext``, ``name (3).ext``... so an export never overwrites a file."""
    if not path.exists():
        return path
    n = 2
    while (candidate := path.with_name(f"{path.stem} ({n}){path.suffix}")).exists():
        n += 1
    return candidate


def atomic_write(path: Path, content: str) -> None:
    """Write via temp file + rename, then hand the file back to the user."""
    tmp = path.with_suffix(".tmp")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(path)
    fix_sudo_ownership(path.parent, path)


def invoking_uid() -> int:
    """Uid of the user who started the run — SUDO_UID-aware under sudo."""
    if os.geteuid() == 0:
        sudo_uid = os.environ.get("SUDO_UID", "")
        if sudo_uid.isdigit():
            return int(sudo_uid)
        owner = _service_owner()
        if owner is not None:
            return owner.pw_uid
    return os.geteuid()


def resolve_work_dir(configured: str = "") -> Path:
    """The stress work root: configured path, else a per-user default.

    The default is never a shared world-writable location — a root-owned
    /tmp/corecycler left by one sudo run made every later plain run unable to
    write its backend config. The runtime directory is used only when it belongs
    to the INVOKING user, like every other path here: under sudo it is root's
    own private one, which is Qt's to keep its runtime files in, not a work root
    the user could reach afterwards."""
    if configured:
        return Path(configured)
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    if runtime:
        root = Path(runtime)
        with contextlib.suppress(OSError):
            if root.is_dir() and root.stat().st_uid == invoking_uid():
                return root / "corecycler" / "work"
    return user_home() / ".cache" / "corecycler" / "work"


def ensure_work_dir(configured: str = "") -> Path:
    work = resolve_work_dir(configured)
    work.mkdir(parents=True, exist_ok=True)
    fix_sudo_ownership(work.parent, work)
    return work


def fix_sudo_ownership(*paths: Path) -> None:
    """chown root-created state files/dirs back to the invoking user.

    No-op unless running as root under sudo (or as the background service,
    which names its user in CORECYCLER_USER). Never raises: ownership repair
    must not break the write that just succeeded — a root-owned file is
    strictly less bad than losing the data.
    """
    if os.geteuid() != 0:
        return
    uid = os.environ.get("SUDO_UID", "")
    gid = os.environ.get("SUDO_GID", "")
    if not (uid.isdigit() and gid.isdigit()):
        owner = _service_owner()
        if owner is None:
            return
        uid, gid = str(owner.pw_uid), str(owner.pw_gid)
    for p in paths:
        with contextlib.suppress(OSError):
            if p.exists():
                os.chown(p, int(uid), int(gid))


def mkdir_for_user(path: Path) -> None:
    """``mkdir -p`` that hands every folder it creates (and only those) back
    to the invoking user under sudo. Raises OSError like ``Path.mkdir``."""
    created = []
    p = Path(path)
    while not p.exists() and p != p.parent:
        created.append(p)
        p = p.parent
    Path(path).mkdir(parents=True, exist_ok=True)
    fix_sudo_ownership(*reversed(created))
