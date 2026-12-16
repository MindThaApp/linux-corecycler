"""A sensor chip whose read blocks must not freeze the monitor."""

from __future__ import annotations

import threading

from corecycler.vendor.corex.core import hwmon


def _reset():
    hwmon._inflight.clear()
    hwmon._stuck_until.clear()


def test_hanging_chip_is_skipped_then_left_alone(monkeypatch):
    _reset()
    release = threading.Event()
    calls = []

    def fake_read(path, chip_id):
        calls.append(path)
        release.wait(5)
        return ["late"]

    monkeypatch.setattr(hwmon, "_read_groups", fake_read)
    monkeypatch.setattr(hwmon, "READ_TIMEOUT_S", 0.05)
    assert hwmon._read_groups_guarded("/x/hwmon1", "hwmon/nvme") == []
    assert hwmon._read_groups_guarded("/x/hwmon1", "hwmon/nvme") == []
    assert calls == ["/x/hwmon1"]          # no second reader piles up behind the stuck one
    release.set()
    _reset()


def test_answering_chip_is_read(monkeypatch):
    _reset()
    monkeypatch.setattr(hwmon, "_read_groups", lambda path, chip_id: ["groups"])
    assert hwmon._read_groups_guarded("/x/hwmon2", "hwmon/k10temp") == ["groups"]
    assert "/x/hwmon2" not in hwmon._stuck_until


def test_stuck_chip_is_retried_after_the_pause(monkeypatch):
    _reset()
    monkeypatch.setattr(hwmon, "_read_groups", lambda path, chip_id: ["back"])
    hwmon._stuck_until["/x/hwmon3"] = 0.0     # pause already over
    assert hwmon._read_groups_guarded("/x/hwmon3", "hwmon/nvme") == ["back"]
