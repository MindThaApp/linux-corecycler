"""Time estimate, new slot config fields and mix workload selection."""

from __future__ import annotations

import json

import pytest

from corecycler.engine.sequence import MIX_WORKLOAD_IDS, build_plan, mix_entries
from corecycler.tuner.config import TunerConfig
from corecycler.tuner.estimate import estimate_seconds, format_estimate


def cfg(**kw):
    base = {"hardening_tiers": [], "auto_validate": False}
    base.update(kw)
    return TunerConfig(**base)


class TestEstimate:
    def test_default_path(self):
        # span 50 / step 5 = 10 -> 5 coarse; fine 5/1/2 -> 3; 8 slots x 60 s + confirm 300
        per_core, total = estimate_seconds(cfg(), 4)
        assert per_core == 8 * 60 + 300
        assert total == 4 * per_core

    def test_mix_does_not_change_time(self):
        assert estimate_seconds(cfg(workload_mix=True), 4) == estimate_seconds(cfg(), 4)

    def test_clock_steps_split_unchanged(self):
        assert estimate_seconds(cfg(frequency_steps=[100, 60]), 2) == estimate_seconds(cfg(), 2)

    def test_step_seconds_adds_time(self):
        base = estimate_seconds(cfg(), 2)[0]
        longer = estimate_seconds(cfg(frequency_steps=[100, 80, 60, 40], frequency_step_seconds=120), 2)[0]
        assert longer == base - 300 + 480

    def test_step_seconds_ignored_without_steps(self):
        assert estimate_seconds(cfg(frequency_step_seconds=120), 2) == estimate_seconds(cfg(), 2)

    def test_tiers_and_validation(self):
        tiers = [{"backend": "mprime", "stress_mode": "SSE", "fft_preset": "SMALL"}]
        c = TunerConfig(
            hardening_tiers=tiers,
            auto_validate=True,
            validate_transitions=True,
            validate_spectrum=True,
            validate_memory=True,
            validate_soak=False,
        )
        per_core, total = estimate_seconds(c, 2)
        assert per_core == 8 * 60 + 300 + 300
        assert total == 2 * per_core + 300 + 2 * c.spectrum_slot_seconds + 300

    def test_mix_selection_does_not_change_estimate(self):
        assert estimate_seconds(cfg(workload_mix=True, mix_workloads=["y-cruncher"]), 3) == estimate_seconds(cfg(), 3)

    def test_format(self):
        assert format_estimate(1200, 3600 * 2 + 600) == "Estimated: ~2 h 10 min (about 20 min per core)"


class TestConfig:
    def test_step_seconds_validation(self):
        assert cfg(frequency_step_seconds=0).validate() == []
        assert cfg(frequency_step_seconds=10).validate() == []
        assert any("frequency_step_seconds" in e for e in cfg(frequency_step_seconds=5).validate())
        assert any("frequency_step_seconds" in e for e in cfg(frequency_step_seconds=4000).validate())

    def test_step_seconds_lifts_the_split_limit(self):
        steps = [100, 90, 80, 70, 60, 50, 40, 30]
        assert cfg(confirm_duration_seconds=30, frequency_steps=steps).validate()
        assert cfg(confirm_duration_seconds=30, frequency_steps=steps, frequency_step_seconds=20).validate() == []

    def test_mix_workloads_validation(self):
        assert cfg(mix_workloads=[]).validate()
        assert cfg(mix_workloads=["nope"]).validate()
        assert cfg(mix_workloads=["y-cruncher"]).validate() == []

    def test_old_config_json_loads_with_defaults(self):
        old = json.loads(TunerConfig().to_json())
        for k in ("mix_workloads", "frequency_step_seconds"):
            del old[k]
        c = TunerConfig.from_json(json.dumps(old))
        assert c.frequency_step_seconds == 0
        assert c.mix_workloads == list(MIX_WORKLOAD_IDS)

    def test_round_trip(self):
        c = TunerConfig(mix_workloads=["mprime-sse"], frequency_step_seconds=90)
        out = TunerConfig.from_json(c.to_json())
        assert out.mix_workloads == ["mprime-sse"] and out.frequency_step_seconds == 90


class TestMixSelection:
    @staticmethod
    def resolve(name):
        return object()

    def test_default_is_full_rotation(self):
        assert len(mix_entries(self.resolve)) == 4

    def test_filters_keep_rotation_order(self):
        sel = ["y-cruncher", "stress-ng-int64", "stress-ng-matrixprod", "mprime-avx2"]
        entries = mix_entries(self.resolve, sel)
        labels = [[w.label for w in e] for e in entries]
        assert labels == [["mprime AVX2 small FFT"], ["stress-ng matrixprod", "stress-ng int64"], ["y-cruncher"]]

    def test_single_selection_runs_one_segment_plan(self):
        entries = mix_entries(self.resolve, ["mprime-sse"])
        assert len(build_plan(60, entries, segment_seconds=20)) == 1

    def test_nothing_selected_is_empty(self):
        assert mix_entries(self.resolve, []) == []


class TestGui:
    def test_toggles_enable_controls_and_update_estimate(self):
        pytest.importorskip("PySide6")
        from PySide6.QtWidgets import QApplication

        from corecycler.gui import tuner_tab as tt

        QApplication.instance() or QApplication([])
        tab = tt.TunerTab(db=None, topology=None, smu=None)
        assert not tab._mix_seg_spin.isEnabled() and not tab._freq_steps_edit.isEnabled()
        tab._workload_mix_check.setChecked(True)
        assert tab._mix_seg_spin.isEnabled() and tab._mix_box.isEnabled()
        tab._freq_steps_check.setChecked(True)
        assert tab._freq_steps_edit.isEnabled() and tab._freq_step_secs_spin.isEnabled()
        before = tab._estimate_label.text()
        tab._freq_step_secs_spin.setValue(300)
        assert tab._estimate_label.text() != before
        assert "4 × 5 min = 20 min" in tab._confirm_info.text()
        assert tab._get_config().frequency_step_seconds == 300
        tab._freq_steps_edit.setText("100, 90, 90, 75")
        assert tab._get_config().frequency_steps == [100, 90, 75]
        tab._freq_steps_edit.setText("abc")
        assert tab._get_config().validate()
