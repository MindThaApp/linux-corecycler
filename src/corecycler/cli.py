"""Headless commands — tune, resume and inspect sessions without a display."""

from __future__ import annotations

import os
import signal
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from corecycler.config import tools
from corecycler.config.settings import load_settings

if TYPE_CHECKING:
    from corecycler.config.tools import Resolution

EXIT_COMPLETED = 0
EXIT_PAUSED = 3
EXIT_QUARANTINED = 4
EXIT_REFUSED = 5
EXIT_ENGINE_ABORTED = 6
EXIT_LOCKED = 7
EXIT_SIGNAL = 130

USAGE = """\
corecycler headless commands:

  corecycler doctor               report every external tool and where it resolved
  corecycler status               list tuner sessions and their state
  corecycler tune [--config F]    start a NEW tuning session and run to the end
  corecycler resume [SESSION_ID]  resume a mid-run/paused session (newest if omitted)
  corecycler retest [--config F] [--dry-run-plan]
                                  compare the last tested setup with now and re-test
                                  only what changed (--dry-run-plan: print the plan only;
                                  without --config the tested setup's settings are used)

tune/resume/retest options:
  --trust-co-writes               trust SMU-accepted CO writes on CPUs whose CO
                                  read-back is unsupported (values are assumed,
                                  not verified); env CORECYCLER_TRUST_CO_WRITES=1
  --co-reapply-minutes N          in trust mode, re-send the written CO values
                                  every N minutes (0 = off)

Exit codes: 0 completed, 3 paused (needs attention), 4 quarantined,
5 refused (bad config/environment), 6 engine aborted, 7 already running,
130 stopped by signal (offsets reverted to baseline).

Running the binary with no command opens the GUI.
"""


def cli_main(argv: list[str]) -> int:
    command = argv[0]
    if command == "doctor":
        return cmd_doctor()
    if command == "status":
        return cmd_status()
    if command in ("tune", "resume", "retest"):
        parsed = _trust_options(argv[1:])
        if parsed is _INVALID:
            print(f"corecycler {command}: --co-reapply-minutes requires a whole number >= 0", file=sys.stderr)
            return EXIT_REFUSED
        trust, minutes, args = parsed
        trust_kw = {"trust_co_writes": trust, "co_reapply_minutes": minutes}
    if command == "tune":
        config_path = _flag_value(args, "--config")
        if config_path is _INVALID:
            print("corecycler tune: --config requires a file path", file=sys.stderr)
            return EXIT_REFUSED
        return cmd_run(config_path=config_path, resume_id=None, auto_resume=False, **trust_kw)
    if command == "retest":
        config_path = _flag_value(args, "--config")
        if config_path is _INVALID:
            print("corecycler retest: --config requires a file path", file=sys.stderr)
            return EXIT_REFUSED
        return cmd_retest(config_path=config_path, dry_run="--dry-run-plan" in args, **trust_kw)
    if command == "resume":
        rest = [a for a in args if not a.startswith("-")]
        if len(rest) > 1:
            print("corecycler resume: at most one SESSION_ID", file=sys.stderr)
            return EXIT_REFUSED
        if rest:
            try:
                session_id = int(rest[0])
            except ValueError:
                print(f"corecycler resume: invalid session id {rest[0]!r}", file=sys.stderr)
                return EXIT_REFUSED
            return cmd_run(config_path=None, resume_id=session_id, auto_resume=False, **trust_kw)
        return cmd_run(config_path=None, resume_id=None, auto_resume=True, **trust_kw)
    print(USAGE, file=sys.stderr)
    return EXIT_REFUSED


_INVALID = object()


def doctor_lines(resolutions: list[Resolution], unmet: list[str]) -> list[str]:
    """The dependency report, one tool per line, grouped by how much it matters."""
    width = max(len(r.key) for r in resolutions)
    lines = ["corecycler doctor", ""]
    for kind in (tools.BACKEND, tools.CORE, tools.OPTIONAL):
        lines.append(kind)
        for resolution in [r for r in resolutions if tools.TOOLS[r.key].kind == kind]:
            detail = str(resolution.path) if resolution.path else resolution.problem
            lines.append(f"  {resolution.key:<{width}}  {resolution.origin:<7} {detail}")
            if resolution.path is None:
                lines += [f"    candidate: {c}" for c in tools.discover(resolution.key)]
        lines.append("")
    if os.geteuid() == 0:
        lines += [tools.SUDO_PATH_NOTE, ""]
    lines.append("Pin a path with CORECYCLER_<TOOL>_BIN, or in the GUI when a backend is missing.")
    lines.append("")
    lines += [f"doctor: FAILED -- {problem}" for problem in unmet] or ["doctor: ok"]
    return lines


def cmd_doctor() -> int:
    tools.load_configured_paths()
    resolutions = tools.report()
    unmet = tools.unmet_requirements(resolutions)
    for line in doctor_lines(resolutions, unmet):
        print(line)
    return EXIT_REFUSED if unmet else EXIT_COMPLETED


def _trust_options(args: list[str]):
    """Strip the trust-mode flags: (trust or None, minutes or None, other args)."""
    trust = True if "--trust-co-writes" in args else None
    rest = [a for a in args if a != "--trust-co-writes"]
    raw = _flag_value(rest, "--co-reapply-minutes")
    if raw is None:
        return trust, None, rest
    if raw is _INVALID or not raw.isdigit():
        return _INVALID
    i = rest.index("--co-reapply-minutes")
    return trust, int(raw), rest[:i] + rest[i + 2 :]


def _flag_value(args: list[str], flag: str):
    if flag not in args:
        return None
    i = args.index(flag)
    if i + 1 >= len(args):
        return _INVALID
    return args[i + 1]


def cmd_status(db=None) -> int:
    from corecycler.history.db import HistoryDB
    from corecycler.tuner import persistence as tp

    own_db = db is None
    if db is None:
        db = HistoryDB()
    try:
        sessions = db.list_tuner_sessions(limit=50)
        if not sessions:
            print("no tuner sessions")
            return EXIT_COMPLETED
        for sess in sessions:
            states = tp.load_core_states(db, sess.id)
            done = sum(1 for cs in states.values() if cs.phase in ("confirmed", "hardened"))
            print(
                f"#{sess.id}  {sess.status:<12} {done}/{len(states)} cores done  "
                f"created {sess.created_at[:19]}  {sess.cpu_model or ''}"
            )
        return EXIT_COMPLETED
    finally:
        if own_db:
            db.close()


def format_plan(plan, snapshot_row: dict | None = None) -> list[str]:
    """Human-readable re-test plan."""
    from corecycler.tuner.estimate import format_duration

    lines = []
    if snapshot_row is not None:
        lines.append(f"Tested setup: session #{snapshot_row['session_id']}, saved {snapshot_row['created_at'][:19]}")
    if plan.changes:
        lines.append("Changes since the tested setup:")
        lines += [f"  - {c}" for c in plan.changes]
    for w in plan.warnings:
        lines.append(f"WARNING: {w}")
    if plan.nothing_to_test:
        lines.append("Everything already tested: nothing to re-test.")
        return lines
    lines.append(f"Planned tests (about {format_duration(plan.seconds())} in total):")
    lines += [f"  [{i.key}] {i.label} (~{format_duration(i.seconds)})" for i in plan.items]
    return lines


def cmd_retest(
    config_path: str | None,
    dry_run: bool,
    *,
    db=None,
    current_factory=None,
    engine_factory=None,
    trust_co_writes: bool | None = None,
    co_reapply_minutes: int | None = None,
) -> int:
    """Plan a re-test from the newest tested-setup snapshot and run it."""
    from corecycler.history.db import HistoryDB
    from corecycler.tuner import persistence as tp
    from corecycler.tuner import retest as rt
    from corecycler.tuner.config import TunerConfig

    own_db = db is None
    if db is None:
        db = HistoryDB()
    try:
        row = tp.get_latest_snapshot(db)
        snapshot = rt.load_snapshot(row["snapshot_json"]) if row else None
        if snapshot is None:
            print("corecycler retest: no tested setup yet -- finish a full tune first", file=sys.stderr)
            return EXIT_REFUSED
        if config_path is not None:
            try:
                config = TunerConfig.from_json(Path(config_path).read_text())
            except OSError as e:
                print(f"corecycler: cannot read config: {e}", file=sys.stderr)
                return EXIT_REFUSED
        else:
            session = tp.get_session(db, row["session_id"])
            config = TunerConfig.from_json(session.config_json if session else "{}")
        errors = config.validate()
        if errors:
            print("corecycler: invalid config: " + "; ".join(errors), file=sys.stderr)
            return EXIT_REFUSED
        current = (current_factory or _current_setup)(config, rt.proven_offsets(snapshot), trust_co_writes)
        if current is None:
            return EXIT_REFUSED
        plan = rt.plan_retest(snapshot, current)
        for line in format_plan(plan, row):
            print(line, flush=True)
        if dry_run or plan.nothing_to_test:
            return EXIT_COMPLETED
        spec = rt.build_spec(plan, snapshot, [i.key for i in plan.items])
        return cmd_run(
            config_path=None,
            resume_id=None,
            auto_resume=False,
            engine_factory=engine_factory,
            db=db,
            trust_co_writes=trust_co_writes,
            co_reapply_minutes=co_reapply_minutes,
            config=config,
            retest_spec=spec,
        )
    finally:
        if own_db:
            db.close()


def _current_setup(config, cores, trust_co_writes: bool | None):
    """The current setup (read-only): CO values applied now, limits, versions, recipe."""
    from corecycler.config.settings import trust_co_writes_enabled
    from corecycler.engine.backends import get_backend, load_all
    from corecycler.engine.topology import detect_topology
    from corecycler.tuner import retest as rt

    load_all()
    tools.load_configured_paths()
    topology = detect_topology()
    if topology is None or not topology.cores:
        print("corecycler: CPU topology detection failed", file=sys.stderr)
        return None
    smu = _build_smu(topology, trust_writes=trust_co_writes_enabled(load_settings(), trust_co_writes))

    def available(tool: str) -> bool:
        try:
            return get_backend(tool).is_available()
        except KeyError:
            return False

    return rt.current_state(config, smu, sorted(cores), topology.model_name, available=available)


def _build_smu(topology, trust_writes: bool = False):
    from corecycler.smu.commands import detect_generation, get_commands
    from corecycler.smu.driver import RyzenSMU, core_map_blocked

    commands = get_commands(detect_generation(topology.family, topology.model, topology.model_name))
    if commands is None or not commands.has_co or not RyzenSMU.is_available():
        return None
    smu = RyzenSMU(commands, trust_writes=trust_writes)
    smu.set_topology(topology)
    map_err = core_map_blocked(smu)
    if map_err is not None:
        print(f"corecycler: per-core CO disabled: {map_err}", file=sys.stderr)
        return None
    return smu


def cmd_run(
    config_path: str | None,
    resume_id: int | None,
    auto_resume: bool,
    *,
    engine_factory=None,
    db=None,
    trust_co_writes: bool | None = None,
    co_reapply_minutes: int | None = None,
    config=None,
    retest_spec: dict | None = None,
) -> int:
    from PySide6.QtCore import QCoreApplication, QLockFile

    from corecycler.config.paths import user_home

    app = QCoreApplication.instance() or QCoreApplication(sys.argv[:1])

    lock_dir = user_home() / ".local" / "share" / "corecycler"
    lock_dir.mkdir(parents=True, exist_ok=True)
    instance_lock = QLockFile(str(lock_dir / "corecycler.lock"))
    if not instance_lock.tryLock(0):
        print("corecycler: another instance is already running.", file=sys.stderr)
        return EXIT_LOCKED

    from corecycler.engine import freq_cap

    stale_cap = freq_cap.restore_stale()
    if stale_cap:
        print(f"corecycler: {stale_cap}", file=sys.stderr)

    from corecycler.engine.backends import get_backend, load_all
    from corecycler.engine.topology import detect_topology
    from corecycler.history.db import HistoryDB
    from corecycler.tuner import persistence as tp
    from corecycler.tuner.config import TunerConfig
    from corecycler.tuner.engine import TunerEngine

    if config is None:
        config = TunerConfig()
    if config_path is not None:
        try:
            config = TunerConfig.from_json(Path(config_path).read_text())
        except OSError as e:
            print(f"corecycler: cannot read config: {e}", file=sys.stderr)
            return EXIT_REFUSED
    errors = config.validate()
    if errors:
        print("corecycler: invalid config: " + "; ".join(errors), file=sys.stderr)
        return EXIT_REFUSED

    load_all()
    tools.load_configured_paths()
    if db is None:
        db = HistoryDB()
    smu = None
    reapply_minutes = 0
    trust = False
    if engine_factory is not None:
        engine = engine_factory(db, config)
    else:
        from corecycler.config.settings import trust_co_writes_enabled

        settings = load_settings()
        trust = trust_co_writes_enabled(settings, trust_co_writes)
        reapply_minutes = settings.co_reapply_minutes if co_reapply_minutes is None else co_reapply_minutes
        topology = detect_topology()
        if topology is None or not topology.cores:
            print("corecycler: CPU topology detection failed", file=sys.stderr)
            return EXIT_REFUSED
        smu = _build_smu(topology, trust_writes=trust)
        if smu is None:
            print(
                "corecycler: per-core SMU access is unavailable — the tuner "
                "needs it (any refusal reason is printed above; otherwise "
                "check modprobe ryzen_smu and device permissions).",
                file=sys.stderr,
            )
            return EXIT_REFUSED
        try:
            backend = get_backend(config.backend)
        except KeyError:
            print(f"corecycler: unknown backend {config.backend!r}", file=sys.stderr)
            return EXIT_REFUSED
        if not backend.is_available():
            resolution = backend.resolution()
            print(
                f"corecycler: backend {config.backend!r} {resolution.problem} -- "
                f"install {tools.TOOLS[config.backend].package}, or set "
                f"{tools.env_var(config.backend)}; run 'corecycler doctor' for the full report",
                file=sys.stderr,
            )
            return EXIT_REFUSED
        engine = TunerEngine(db=db, topology=topology, smu=smu, backend=backend, config=config)
        if trust:
            print(
                "corecycler: trust-CO-writes mode ON — CO values are assumed applied, "
                "NOT verified (read-back unsupported on this CPU)",
                flush=True,
            )

    outcome: dict[str, int] = {}

    def finish(code: int, *, force: bool = False) -> None:
        if force:
            outcome["exit"] = code
        else:
            outcome.setdefault("exit", code)
        app.quit()

    engine.log_message.connect(lambda m: print(m, flush=True))
    engine.session_completed.connect(lambda _p: finish(EXIT_COMPLETED, force=True))

    def on_status(status: str) -> None:
        if status == "paused":
            finish(EXIT_PAUSED)
        elif status == "quarantined":
            finish(EXIT_QUARANTINED)
        elif status == "idle":
            finish(EXIT_ENGINE_ABORTED)

    engine.status_changed.connect(on_status)

    def on_signal(signum, _frame) -> None:
        print(f"corecycler: signal {signum} — aborting (offsets revert)", flush=True)
        outcome["exit"] = EXIT_SIGNAL
        engine.abort()
        app.quit()

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)

    if resume_id is not None:
        engine.resume(resume_id)
    elif auto_resume:
        session = tp.pick_auto_resume_session(db)
        if session is None:
            sessions = db.list_resumable_tuner_sessions()
            if not sessions:
                print("corecycler: no resumable session", file=sys.stderr)
                return EXIT_REFUSED
            session = sessions[0]
        engine.resume(session.id)
    elif retest_spec is not None:
        engine.start_retest(retest_spec)
    else:
        engine.start()

    if "exit" in outcome:
        return outcome["exit"]
    if engine.status not in ("running", "validating", "hunting"):
        print(
            f"corecycler: engine did not start (status {engine.status}) — see log",
            file=sys.stderr,
        )
        return EXIT_REFUSED

    from corecycler.smu.reapply import start_reapplier

    reapplier = start_reapplier(smu, trust, reapply_minutes)
    try:
        app.exec()
    finally:
        if reapplier is not None:
            reapplier.stop()
    code = outcome.get("exit", EXIT_ENGINE_ABORTED)
    _notify_outcome(code)
    return code


_OUTCOME_NOTES = {
    EXIT_COMPLETED: ("Tuning complete", "The session finished and confirmed a profile.", "normal"),
    EXIT_PAUSED: ("Tuning paused", "The tuner stopped for attention — check the log.", "critical"),
    EXIT_QUARANTINED: ("Tuning quarantined", "The profile is unsafe; cores forced to stock.", "critical"),
    EXIT_ENGINE_ABORTED: ("Tuning aborted", "The engine stopped itself — check the log.", "critical"),
}


def _notify_outcome(code: int) -> None:
    note = _OUTCOME_NOTES.get(code)
    if note is None:
        return
    try:
        if not load_settings().notify_on_completion:
            return
        from corecycler.notify import desktop_notify

        title, body, urgency = note
        desktop_notify(title, body, urgency=urgency)
    except Exception as e:
        print(f"notification failed: {e}", file=sys.stderr)
