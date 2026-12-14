"""Tested-setup snapshots and re-test sessions in the history database (schema v16)."""

from __future__ import annotations

import sqlite3

from corecycler.history.db import HistoryDB


def _make_v15(path) -> int:
    """A database as v15 left it: no snapshot table, no retest_json column."""
    db = HistoryDB(path)
    sid = db.create_tuner_session('{"backend":"mprime"}', "1.10", "cpu")
    db.update_tuner_session_status(sid, "completed")
    db.close()
    conn = sqlite3.connect(str(path), isolation_level=None)
    conn.execute("DROP TABLE tuner_snapshots")
    conn.execute("ALTER TABLE tuner_sessions DROP COLUMN retest_json")
    conn.execute("UPDATE schema_version SET version=15")
    conn.close()
    return sid


class TestMigration:
    def test_v15_database_opens_with_its_sessions_unchanged(self, tmp_path):
        path = tmp_path / "old.db"
        sid = _make_v15(path)
        db = HistoryDB(path)
        try:
            sess = db.get_tuner_session(sid)
            assert sess.status == "completed"
            assert sess.config_json == '{"backend":"mprime"}'
            assert sess.retest_json == ""
            assert db.get_latest_tuner_snapshot() is None
            assert db._execute_raw("SELECT version FROM schema_version").fetchone()[0] == HistoryDB.SCHEMA_VERSION
        finally:
            db.close()


class TestSnapshots:
    def test_latest_snapshot_wins_and_older_ones_are_kept(self, tmp_path):
        db = HistoryDB(tmp_path / "h.db")
        try:
            a = db.create_tuner_session("{}", "", "")
            b = db.create_tuner_session("{}", "", "")
            db.save_tuner_snapshot(a, '{"n": 1}')
            db.save_tuner_snapshot(b, '{"n": 2}')
            latest = db.get_latest_tuner_snapshot()
            assert latest["session_id"] == b and latest["snapshot_json"] == '{"n": 2}'
            assert db._execute_raw("SELECT COUNT(*) FROM tuner_snapshots").fetchone()[0] == 2
        finally:
            db.close()

    def test_retest_marker_round_trips(self, tmp_path):
        db = HistoryDB(tmp_path / "h.db")
        try:
            sid = db.create_tuner_session("{}", "", "")
            db.set_tuner_session_retest(sid, '{"items": []}')
            assert db.get_tuner_session(sid).retest_json == '{"items": []}'
        finally:
            db.close()

    def test_merge_imports_snapshots_and_retest_markers(self, tmp_path):
        src = HistoryDB(tmp_path / "src.db")
        sid = src.create_tuner_session("{}", "", "")
        src.set_tuner_session_retest(sid, '{"items": ["x"]}')
        src.save_tuner_snapshot(sid, '{"n": 7}')
        src.close()
        dst = HistoryDB(tmp_path / "dst.db")
        try:
            dst.merge_from(tmp_path / "src.db")
            latest = dst.get_latest_tuner_snapshot()
            assert latest["snapshot_json"] == '{"n": 7}'
            assert dst.get_tuner_session(latest["session_id"]).retest_json == '{"items": ["x"]}'
        finally:
            dst.close()


class TestListSnapshots:
    def test_newest_first_with_limit(self, tmp_path):
        db = HistoryDB(tmp_path / "h.db")
        try:
            ids = [db.create_tuner_session("{}", "", "") for _ in range(3)]
            for n, sid in enumerate(ids):
                db.save_tuner_snapshot(sid, f'{{"n": {n}}}')
            rows = db.list_tuner_snapshots()
            assert [r["session_id"] for r in rows] == ids[::-1]
            assert rows[0] == db.get_latest_tuner_snapshot()
            assert len(db.list_tuner_snapshots(limit=2)) == 2
        finally:
            db.close()
