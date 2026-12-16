"""Tuning results derived from snapshots, renames, hide, iGPU results."""

from __future__ import annotations

import json

from corecycler.history.db import HistoryDB
from corecycler.profiles import results as res


def _snap(fmax=4500.0, offsets=None):
    return json.dumps(
        {
            "version": 1,
            "offsets": offsets or {"0": -20, "1": -15, "2": None},
            "fmax_mhz": fmax,
            "power": {"stapm_w": 45},
            "recipe": {"workloads": ["mprime-sse"]},
        }
    )


def _db(tmp_path):
    db = HistoryDB(tmp_path / "h.db")
    sid = db.create_tuner_session("{}", "bios", "cpu")
    db.save_tuner_snapshot(sid, _snap())
    return db


def test_results_from_snapshot_and_stock(tmp_path):
    db = _db(tmp_path)
    try:
        out = res.list_results(db=db, base=tmp_path / "p")
    finally:
        db.close()
    assert out[0].stock and out[0].kind == "cpu"
    cpu = [r for r in out if r.kind == "cpu" and not r.stock]
    assert len(cpu) == 1
    assert cpu[0].proven_fmax_mhz == 4500.0
    assert cpu[0].offsets == {"0": -20, "1": -15}
    assert cpu[0].name.startswith("CPU @ 4500 MHz (")
    assert any(r.stock and r.kind == "gpu" for r in out)


def test_rename_and_hide_do_not_touch_snapshots(tmp_path):
    db = _db(tmp_path)
    base = tmp_path / "p"
    try:
        rid = next(r.id for r in res.list_results(db=db, base=base) if not r.stock)
        before = db.get_latest_tuner_snapshot()
        assert res.rename_result(rid, "  My best  ", base)
        assert res.set_hidden(rid, True, base)
        after = db.get_latest_tuner_snapshot()
        r = res.find_result(res.list_results(db=db, base=base), rid)
    finally:
        db.close()
    assert before == after
    assert r.name == "My best" and r.hidden
    assert any("Renamed" in h for h in r.history)


def test_stock_cannot_be_renamed_or_hidden(tmp_path):
    assert not res.rename_result(res.STOCK_CPU, "x", tmp_path)
    assert not res.set_hidden(res.STOCK_GPU, True, tmp_path)
    assert not (tmp_path / "results.json").exists()


def test_snapshots_accumulate_even_if_db_lists_only_latest(tmp_path):
    base = tmp_path / "p"
    res.list_results(
        base=base, rows=[{"id": 1, "session_id": 1, "created_at": "2026-01-01", "snapshot_json": _snap(4000)}]
    )
    out = res.list_results(
        base=base, rows=[{"id": 2, "session_id": 2, "created_at": "2026-02-01", "snapshot_json": _snap(4600)}]
    )
    cpu = [r for r in out if r.kind == "cpu" and not r.stock]
    assert [r.proven_fmax_mhz for r in cpu] == [4600.0, 4000.0]


def test_bad_snapshot_ignored(tmp_path):
    out = res.list_results(base=tmp_path, rows=[{"id": 1, "snapshot_json": "nope"}])
    assert [r.id for r in out] == [res.STOCK_CPU, res.STOCK_GPU]


def test_add_gpu_result_never_replaces(tmp_path):
    a = res.add_gpu_result("A", 2400, {"igpu": -10}, base=tmp_path)
    b = res.add_gpu_result("A", 2500, base=tmp_path)
    assert a != b
    gpu = [r for r in res.list_results(base=tmp_path, rows=[]) if r.kind == "gpu" and not r.stock]
    assert {r.proven_igpu_mhz for r in gpu} == {2400, 2500}
    assert (tmp_path / "results.json").exists()
    assert not list(tmp_path.glob("*.tmp"))


def test_a_user_saved_result_is_listed_and_never_replaces_one(tmp_path):
    from corecycler.profiles import results as res

    a = res.add_user_cpu_result("Mine", {0: -50, 1: -45}, 4450, "partly tested", base=tmp_path)
    b = res.add_user_cpu_result("Mine 2", {0: -40}, 4450, "x", base=tmp_path)
    assert a != b
    got = res.find_result(res.list_results(rows=[], base=tmp_path), a)
    assert got.name == "Mine" and got.offsets == {"0": -50, "1": -45}
    assert got.proven_fmax_mhz == 4450 and got.tests == "partly tested"
    assert got.history[0].startswith("Saved by you")
