"""plan_retest: what changed since the tested setup and which tests cover it."""

from __future__ import annotations

import json

from corecycler.tuner.config import TunerConfig
from corecycler.tuner.retest import (
    STAGES,
    build_snapshot,
    build_spec,
    carry_forward,
    plan_retest,
    primary_workload_id,
)
from corecycler.tuner.retest import tested_workloads as workloads_run

ENV = {"bios": "1.10", "kernel": "6.18.0", "cpu_model": "Strix Halo", "zensmu_version": "zensmu 0.13.5"}
POWER = {"stapm_w": 120.0, "slow_w": 140.0, "fast_w": 160.0}
OFFSETS = {0: -20, 1: -15, 2: -25, 3: -10}
ALL_STAGES = ("core", "transitions", "spectrum", "memory", "soak")


def cfg(**over) -> TunerConfig:
    return TunerConfig(**over)


def snap(config=None, offsets=None, env=None, fmax=4800.0, power=None):
    return build_snapshot(
        config or cfg(),
        dict(OFFSETS if offsets is None else offsets),
        env=dict(ENV if env is None else env),
        fmax_mhz=fmax,
        power=dict(POWER if power is None else power),
    )


def items(plan):
    return {i.key: i for i in plan.items}


class TestNothingChanged:
    def test_identical_setup_offers_nothing(self):
        plan = plan_retest(snap(), snap())
        assert plan.changes == []
        assert plan.nothing_to_test
        assert not plan.full_retune

    def test_snapshot_survives_a_json_round_trip(self):
        old = json.loads(json.dumps(snap()))
        assert plan_retest(old, snap()).nothing_to_test

    def test_co_at_stock_everywhere_is_not_an_edit(self):
        plan = plan_retest(snap(), snap(offsets={c: 0 for c in OFFSETS}))
        assert plan.nothing_to_test
        assert any("at stock" in c for c in plan.changes)

    def test_unreadable_co_is_not_an_edit(self):
        plan = plan_retest(snap(), snap(offsets={c: None for c in OFFSETS}))
        assert plan.nothing_to_test

    def test_version_bumps_are_listed_but_need_nothing(self):
        plan = plan_retest(snap(), snap(env={**ENV, "zensmu_version": "zensmu 0.14.0"}))
        assert plan.nothing_to_test
        assert any("zensmu version" in c and "nothing to test" in c for c in plan.changes)


class TestEnvironment:
    def test_bios_change_suggests_a_full_retune(self):
        plan = plan_retest(snap(), snap(env={**ENV, "bios": "1.20"}))
        assert plan.full_retune and plan.warnings
        full = items(plan)["full"]
        assert full.cores == tuple(OFFSETS) and full.confirm
        assert full.workloads is None and full.steps is None
        assert full.tiers == (0, 1, 2)
        assert items(plan)["validation"].stages == ALL_STAGES

    def test_kernel_and_cpu_changes_also_count(self):
        for key in ("kernel", "cpu_model"):
            assert plan_retest(snap(), snap(env={**ENV, key: "other"})).full_retune, key

    def test_unknown_bios_on_one_side_is_treated_as_a_change(self):
        assert plan_retest(snap(), snap(env={**ENV, "bios": ""})).full_retune


class TestFmaxAndPower:
    def test_raised_fmax_confirms_and_hardens_every_core_then_validates(self):
        plan = plan_retest(snap(fmax=4800.0), snap(fmax=5000.0))
        it = items(plan)
        assert it["fmax"].cores == tuple(OFFSETS) and it["fmax"].confirm and it["fmax"].tiers == (0, 1, 2)
        assert it["validation"].stages == ALL_STAGES
        assert not plan.full_retune

    def test_lowered_fmax_validates_only(self):
        plan = plan_retest(snap(fmax=5000.0), snap(fmax=4800.0))
        assert set(items(plan)) == {"validation"}

    def test_unknown_fmax_on_one_side_is_treated_as_raised(self):
        assert "fmax" in items(plan_retest(snap(fmax=4800.0), snap(fmax=None)))
        assert "fmax" in items(plan_retest(snap(fmax=None), snap(fmax=4800.0)))

    def test_power_limit_change_validates_only(self):
        plan = plan_retest(snap(), snap(power={**POWER, "slow_w": 150.0}))
        assert set(items(plan)) == {"validation"}
        assert items(plan)["validation"].stages == ALL_STAGES


class TestEditedCores:
    def test_an_edited_core_is_confirmed_and_hardened_at_the_new_value(self):
        plan = plan_retest(snap(), snap(offsets={**OFFSETS, 2: -28}))
        it = items(plan)
        edit = it["edit:2"]
        assert edit.cores == (2,) and edit.confirm and edit.tiers == (0, 1, 2)
        assert edit.start_offsets == ((2, -28),)
        assert it["validation"].stages == ALL_STAGES
        assert set(it) == {"edit:2", "validation"}

    def test_an_edit_toward_stock_is_still_tested(self):
        assert "edit:1" in items(plan_retest(snap(), snap(offsets={**OFFSETS, 1: -5})))


class TestWorkloads:
    def test_added_workloads_confirm_only_those(self):
        old = cfg(workload_mix=True, mix_workloads=["mprime-sse", "mprime-avx2"])
        new = cfg(workload_mix=True, mix_workloads=["mprime-sse", "mprime-avx2", "y-cruncher"])
        plan = plan_retest(snap(old), snap(new))
        it = items(plan)
        assert set(it) == {"workloads"}
        assert it["workloads"].workloads == ("y-cruncher",)
        assert it["workloads"].cores == tuple(OFFSETS) and it["workloads"].tiers == ()

    def test_removed_workloads_need_nothing(self):
        old = cfg(workload_mix=True, mix_workloads=["mprime-sse", "y-cruncher"])
        new = cfg(workload_mix=True, mix_workloads=["mprime-sse"])
        plan = plan_retest(snap(old), snap(new))
        assert plan.nothing_to_test
        assert any("removed" in c for c in plan.changes)

    def test_turning_the_mix_on_skips_the_workload_already_tested(self):
        # mprime SSE small FFT was the plain workload: the mix adds the rest only.
        new = cfg(workload_mix=True)
        it = items(plan_retest(snap(cfg()), snap(new)))["workloads"]
        assert "mprime-sse" not in it.workloads and "mprime-avx2" in it.workloads

    def test_a_different_plain_workload_is_a_full_confirm_plus_validation(self):
        new = cfg(stress_mode="AVX2", fft_preset="LARGE")
        it = items(plan_retest(snap(cfg()), snap(new)))
        assert it["workloads"].workloads is None
        assert it["validation"].stages == ALL_STAGES

    def test_uninstalled_rotation_tools_were_never_tested(self):
        c = cfg(workload_mix=True, mix_workloads=["mprime-sse", "y-cruncher"])
        assert workloads_run(c, available=lambda tool: tool != "y-cruncher") == ["mprime-sse"]
        assert workloads_run(c, available=lambda tool: False) == [primary_workload_id("mprime", "SSE", "SMALL")]


class TestClockSteps:
    def test_added_steps_confirm_only_the_new_steps(self):
        old = cfg(frequency_steps=[100, 80])
        new = cfg(frequency_steps=[100, 80, 60, 40])
        it = items(plan_retest(snap(old), snap(new)))
        assert set(it) == {"steps"}
        assert it["steps"].steps == (60, 40)

    def test_no_steps_counts_as_the_full_clock_step(self):
        it = items(plan_retest(snap(cfg()), snap(cfg(frequency_steps=[100, 80]))))
        assert it["steps"].steps == (80,)

    def test_removed_steps_need_nothing(self):
        assert plan_retest(
            snap(cfg(frequency_steps=[100, 80, 60])), snap(cfg(frequency_steps=[100, 80]))
        ).nothing_to_test


class TestDurationsTiersAndValidation:
    def test_longer_confirm_is_a_full_confirm_and_longer_hardening(self):
        it = items(plan_retest(snap(cfg(confirm_duration_seconds=300)), snap(cfg(confirm_duration_seconds=600))))
        assert it["confirm_seconds"].confirm and it["confirm_seconds"].workloads is None
        assert it["hardening_seconds"].tiers == (0, 1, 2) and not it["hardening_seconds"].confirm

    def test_longer_clock_step_time_reconfirms_but_does_not_reharden(self):
        old = cfg(frequency_steps=[100, 80], frequency_step_seconds=60)
        new = cfg(frequency_steps=[100, 80], frequency_step_seconds=120)
        assert set(items(plan_retest(snap(old), snap(new)))) == {"confirm_seconds"}

    def test_shorter_durations_need_nothing(self):
        assert plan_retest(
            snap(cfg(confirm_duration_seconds=600)), snap(cfg(confirm_duration_seconds=300))
        ).nothing_to_test

    def test_new_hardening_tier_runs_only_that_tier(self):
        old = cfg()
        new = cfg(
            hardening_tiers=[*old.hardening_tiers, {"backend": "mprime", "stress_mode": "AVX2", "fft_preset": "LARGE"}]
        )
        it = items(plan_retest(snap(old), snap(new)))
        assert set(it) == {"tiers"}
        assert it["tiers"].tiers == (3,) and not it["tiers"].confirm

    def test_newly_enabled_validation_stage_runs_only_that_stage(self):
        it = items(plan_retest(snap(cfg(validate_memory=False)), snap(cfg())))
        assert set(it) == {"validation"}
        assert it["validation"].stages == ("memory",)

    def test_longer_soak_runs_only_the_soak(self):
        it = items(plan_retest(snap(cfg(soak_duration_seconds=1800)), snap(cfg(soak_duration_seconds=3600))))
        assert it["validation"].stages == ("soak",)

    def test_longer_validation_slot_reruns_the_stages_that_use_it(self):
        it = items(plan_retest(snap(cfg(validate_duration_seconds=300)), snap(cfg(validate_duration_seconds=600))))
        assert it["validation"].stages == ("core", "transitions", "memory")

    def test_validation_needs_merge_into_one_item(self):
        plan = plan_retest(snap(cfg(validate_soak=False), fmax=5000.0), snap(cfg(), fmax=4800.0))
        assert [i.key for i in plan.items] == ["validation"]
        assert plan.items[0].stages == ALL_STAGES

    def test_a_single_core_has_no_validation(self):
        plan = plan_retest(snap(offsets={0: -20}), snap(offsets={0: -20}, power={**POWER, "fast_w": 1.0}))
        assert plan.nothing_to_test


class TestCombinationsAndSpec:
    def test_workloads_and_steps_together_become_a_full_confirm(self):
        old = cfg(workload_mix=True, mix_workloads=["mprime-sse"], frequency_steps=[100])
        new = cfg(workload_mix=True, mix_workloads=["mprime-sse", "y-cruncher"], frequency_steps=[100, 60])
        plan = plan_retest(snap(old), snap(new))
        assert {"workloads", "steps"} <= set(items(plan))
        spec = build_spec(plan, snap(old), [i.key for i in plan.items])
        assert spec["confirm"]["0"] == {"workloads": None, "steps": None}

    def test_one_restriction_kind_stays_restricted(self):
        old = cfg(frequency_steps=[100])
        new = cfg(frequency_steps=[100, 60])
        plan = plan_retest(snap(old), snap(new))
        spec = build_spec(plan, snap(old), ["steps"])
        assert spec["confirm"]["2"] == {"workloads": None, "steps": [60]}
        assert spec["tiers"] == {} and spec["stages"] == []

    def test_unticked_edit_starts_from_the_proven_value(self):
        plan = plan_retest(snap(), snap(offsets={**OFFSETS, 2: -28}))
        spec = build_spec(plan, snap(), ["validation"])
        assert spec["starts"] == {}
        assert spec["confirm"] == {}
        assert spec["stages"] == list(ALL_STAGES)

    def test_ticked_edit_starts_from_the_edited_value(self):
        plan = plan_retest(snap(), snap(offsets={**OFFSETS, 2: -28}))
        spec = build_spec(plan, snap(), ["edit:2", "validation"])
        assert spec["starts"] == {"2": -28}
        assert spec["tiers"] == {"2": [0, 1, 2]}

    def test_fmax_plus_new_tier_unions_the_tiers(self):
        old = cfg()
        new = cfg(
            hardening_tiers=[*old.hardening_tiers, {"backend": "mprime", "stress_mode": "AVX2", "fft_preset": "LARGE"}]
        )
        plan = plan_retest(snap(old, fmax=4800.0), snap(new, fmax=5000.0))
        spec = build_spec(plan, snap(old), [i.key for i in plan.items])
        assert spec["tiers"]["0"] == [0, 1, 2, 3]
        assert spec["confirm"]["0"] == {"workloads": None, "steps": None}

    def test_estimate_counts_only_ticked_items(self):
        plan = plan_retest(snap(fmax=4800.0), snap(fmax=5000.0))
        assert plan.seconds(["validation"]) < plan.seconds()
        assert plan.seconds([]) == 0


class TestCarryForward:
    def test_unticked_change_keeps_the_old_value_so_it_shows_again(self):
        old_cfg = cfg(frequency_steps=[100])
        new_cfg = cfg(frequency_steps=[100, 60], validate_memory=True)
        old = snap(cfg(frequency_steps=[100], validate_memory=False))
        plan = plan_retest(old, snap(new_cfg))
        spec = build_spec(plan, old, ["validation"])  # steps left unticked
        written = carry_forward(snap(new_cfg), spec)
        assert written["recipe"]["frequency_steps"] == old_cfg.frequency_steps
        again = plan_retest(written, snap(new_cfg))
        assert [i.key for i in again.items] == ["steps"]

    def test_everything_ticked_leaves_nothing_owed(self):
        old = snap(fmax=4800.0)
        plan = plan_retest(old, snap(fmax=5000.0))
        spec = build_spec(plan, old, [i.key for i in plan.items])
        written = carry_forward(snap(fmax=5000.0), spec)
        assert plan_retest(written, snap(fmax=5000.0)).nothing_to_test

    def test_edit_without_validation_is_owed_next_time(self):
        cur = snap(offsets={**OFFSETS, 2: -28})
        plan = plan_retest(snap(), cur)
        spec = build_spec(plan, snap(), ["edit:2"])
        written = carry_forward(cur, spec)
        assert written["unvalidated"] == [2]
        again = plan_retest(written, cur)
        assert [i.key for i in again.items] == ["validation"]

    def test_stage_order_constant(self):
        assert STAGES == ALL_STAGES
