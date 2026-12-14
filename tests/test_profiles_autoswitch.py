"""Auto-switch: pattern matching, hysteresis, tuning and proof gates."""

from __future__ import annotations

from corecycler.profiles.autoswitch import AutoSwitcher, default_process_lister, matches

RULES = [{"pattern": "Cities2.exe", "profile": "Game"}, {"pattern": "lm-studio|llama-*", "profile": "AI"}]


def _sw(procs, tuning=False, proven=True, apply_ok=True):
    state = {"procs": procs, "tuning": tuning, "proven": proven, "applied": []}

    def apply_fn(name):
        state["applied"].append(name)
        return apply_ok

    sw = AutoSwitcher(
        RULES, "Quiet", apply_fn, lambda n: state["proven"], lambda: state["tuning"], lambda: state["procs"]
    )
    return sw, state


def test_matching():
    procs = ["cities2.exe\nz:\\games\\cities2.exe -x", "bash\nbash"]
    assert matches("Cities2.exe", procs)
    assert matches("nope|BASH", procs)
    assert matches("llama-*", ["llama-server\n/usr/bin/llama-server --x"])
    assert not matches("steam", procs)
    assert not matches("", procs)


def test_hysteresis_needs_two_polls():
    sw, st = _sw(["cities2.exe\n"])
    assert sw.poll() is None and st["applied"] == []
    assert sw.poll() == "Game"
    assert sw.poll() is None and st["applied"] == ["Game"]


def test_single_blip_does_not_switch():
    sw, st = _sw(["cities2.exe\n"])
    sw.poll()
    st["procs"] = []
    sw.poll()
    st["procs"] = ["cities2.exe\n"]
    sw.poll()
    assert st["applied"] == []


def test_falls_back_to_default_after_exit():
    sw, st = _sw(["cities2.exe\n"])
    sw.poll()
    sw.poll()
    st["procs"] = []
    sw.poll()
    assert sw.poll() == "Quiet"
    assert st["applied"] == ["Game", "Quiet"]


def test_no_switch_while_tuning():
    sw, st = _sw([], tuning=True)
    for _ in range(5):
        sw.poll()
    assert st["applied"] == []
    st["tuning"] = False
    sw.poll()
    assert sw.poll() == "Quiet"  # counting restarted after tuning


def test_never_applies_unproven_and_does_not_spam():
    sw, st = _sw([], proven=False)
    for _ in range(5):
        sw.poll()
    assert st["applied"] == []


def test_failed_apply_not_retried_every_poll():
    sw, st = _sw([], apply_ok=False)
    for _ in range(6):
        sw.poll()
    assert st["applied"] == ["Quiet"]
    assert sw.current is None


def test_process_lister_reads_proc(tmp_path):
    d = tmp_path / "123"
    d.mkdir()
    (d / "comm").write_text("Game.exe\n")
    (d / "cmdline").write_bytes(b"/opt/Game.exe\0--fast\0")
    (tmp_path / "self").mkdir()
    assert default_process_lister(tmp_path) == ["game.exe\n/opt/game.exe --fast"]
