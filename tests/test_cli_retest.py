"""corecycler retest: plan printing, dry run, exit codes, and the run itself."""

from __future__ import annotations

import json
import sys as _sys

import pytest

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("CLI tests require real PySide6", allow_module_level=True)

from corecycler import cli
from corecycler.history.db import HistoryDB
from corecycler.tuner import persistence as tp
from corecycler.tuner.config import TunerConfig
from corecycler.tuner.retest import build_snapshot
from tests.test_cli import FakeEngine


@pytest.fixture(autouse=True, scope="module")
def _qapp():
    from PySide6.QtWidgets import QApplication

    yield QApplication.instance() or QApplication([])


@pytest.fixture
def db():
    d = HistoryDB(":memory:")
    yield d
    d.close()


@pytest.fixture(autouse=True)
def _isolated_lock(tmp_path, monkeypatch):
    import corecycler.config.paths as paths

    monkeypatch.setattr(paths, "user_home", lambda: tmp_path)


ENV = {"bios": "1.10", "kernel": "6.18.0", "cpu_model": "Test CPU", "zensmu_version": "", "app_version": ""}
POWER = {"stapm_w": 120.0, "slow_w": 140.0, "fast_w": 160.0}
PROVEN = {0: -20, 1: -15}


def _seed(db, config=None) -> int:
    config = config or TunerConfig()
    sid = tp.create_session(db, config, "1.10", "Test CPU")
    tp.update_session_status(db, sid, "completed")
    snap = build_snapshot(config, dict(PROVEN), env=ENV, fmax_mhz=4800.0, power=POWER)
    tp.save_snapshot(db, sid, json.dumps(snap))
    return sid


def _current(fmax=4800.0, power=None):
    def factory(config, cores, _trust):
        assert sorted(cores) == sorted(PROVEN)
        return build_snapshot(config, dict(PROVEN), env=ENV, fmax_mhz=fmax, power=power or POWER)

    return factory


class RetestEngine(FakeEngine):
    def start_retest(self, spec: dict) -> None:
        self.spec = spec
        self._act()


class TestRetestCommand:
    def test_no_snapshot_is_refused(self, db, capsys):
        assert cli.cmd_retest(None, True, db=db, current_factory=_current()) == cli.EXIT_REFUSED
        assert "no tested setup" in capsys.readouterr().err

    def test_nothing_changed_prints_and_exits_zero(self, db, capsys):
        _seed(db)
        assert cli.cmd_retest(None, False, db=db, current_factory=_current()) == cli.EXIT_COMPLETED
        assert "Everything already tested" in capsys.readouterr().out

    def test_dry_run_prints_the_plan_and_runs_nothing(self, db, capsys):
        _seed(db)
        made = []
        code = cli.cmd_retest(
            None, True, db=db, current_factory=_current(fmax=5000.0), engine_factory=lambda *a: made.append(a)
        )
        out = capsys.readouterr().out
        assert code == cli.EXIT_COMPLETED and made == []
        assert "Fmax raised: 4800 -> 5000 MHz" in out
        assert "[fmax]" in out and "[validation]" in out
        assert "Planned tests (about" in out

    def test_run_starts_a_retest_with_every_item(self, db, capsys):
        _seed(db)
        made = []

        def factory(_db, config):
            made.append(RetestEngine("completes"))
            return made[0]

        code = cli.cmd_retest(
            None, False, db=db, current_factory=_current(power={**POWER, "slow_w": 1.0}), engine_factory=factory
        )
        assert code == cli.EXIT_COMPLETED
        assert made[0].spec["items"] == ["validation"]
        assert made[0].spec["stages"] == ["core", "transitions", "spectrum", "memory", "soak"]

    def test_config_file_overrides_the_tested_settings(self, db, tmp_path, capsys):
        _seed(db)
        path = tmp_path / "cfg.json"
        path.write_text(TunerConfig(frequency_steps=[100, 60]).to_json())
        assert cli.cmd_retest(str(path), True, db=db, current_factory=_current()) == cli.EXIT_COMPLETED
        assert "Clock steps added: 60 %" in capsys.readouterr().out

    def test_dispatch_parses_flags(self, monkeypatch):
        seen = {}
        monkeypatch.setattr(cli, "cmd_retest", lambda **k: seen.update(k) or 0)
        assert cli.cli_main(["retest", "--dry-run-plan", "--config", "x.json"]) == 0
        assert seen["dry_run"] is True and seen["config_path"] == "x.json"
        assert cli.cli_main(["retest", "--config"]) == cli.EXIT_REFUSED
