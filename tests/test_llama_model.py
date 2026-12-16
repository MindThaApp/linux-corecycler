"""The default llama-bench model download: never overwrites, cleans up only its own .part file (all faked)."""

from __future__ import annotations

import io

import pytest

from corecycler.engine.backends import llama_model as lm

GOOD = b"GGUF" + b"\0" * 28


class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def opener_for(body: bytes, calls: list | None = None):
    def opener(url, timeout=None):
        if calls is not None:
            calls.append((url, timeout))
        return Resp(body)

    return opener


@pytest.fixture
def dest(tmp_path):
    return tmp_path / "home" / "models" / lm.NAME


def test_downloads_to_a_part_file_checks_it_then_puts_it_in_place(dest):
    calls, seen = [], []
    ok, msg = lm.download(
        dest, size=len(GOOD), opener=opener_for(GOOD, calls), progress=lambda g, t: seen.append((g, t))
    )
    assert ok and dest.read_bytes() == GOOD
    assert calls == [(lm.URL, lm.TIMEOUT_S)] and seen[-1] == (len(GOOD), len(GOOD))
    assert sorted(p.name for p in dest.parent.iterdir()) == [lm.NAME]  # no .part left


@pytest.mark.parametrize("body", [GOOD[:-1], b"NOPE" + GOOD[4:], GOOD + b"x"])
def test_a_wrong_size_or_magic_fails_and_removes_only_its_part_file(dest, body):
    dest.parent.mkdir(parents=True)
    other = dest.with_name(dest.name + ".part")
    other.write_bytes(b"someone else's")  # not created by this download
    ok, msg = lm.download(dest, size=len(GOOD), opener=opener_for(body))
    assert not ok and "failed" in msg
    assert not dest.exists() and other.read_bytes() == b"someone else's"
    assert sorted(p.name for p in dest.parent.iterdir()) == [other.name]


def test_a_network_error_removes_the_part_file(dest):
    def opener(url, timeout=None):
        raise OSError("timed out")

    ok, msg = lm.download(dest, size=len(GOOD), opener=opener)
    assert not ok and "timed out" in msg and list(dest.parent.iterdir()) == []


def test_an_existing_valid_model_is_kept_and_nothing_is_fetched(dest):
    dest.parent.mkdir(parents=True)
    dest.write_bytes(GOOD)
    calls = []
    ok, msg = lm.download(dest, size=len(GOOD), opener=opener_for(b"", calls))
    assert ok and "already" in msg and calls == []


def test_an_existing_other_file_is_never_replaced(dest):
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"mine")
    calls = []
    ok, msg = lm.download(dest, size=len(GOOD), opener=opener_for(GOOD, calls))
    assert not ok and dest.read_bytes() == b"mine" and calls == []


def test_a_file_that_appears_during_the_download_is_not_replaced(dest):
    def opener(url, timeout=None):
        dest.write_bytes(b"arrived meanwhile")
        return Resp(GOOD)

    dest.parent.mkdir(parents=True)
    ok, msg = lm.download(dest, size=len(GOOD), opener=opener)
    assert not ok and dest.read_bytes() == b"arrived meanwhile"
    assert sorted(p.name for p in dest.parent.iterdir()) == [lm.NAME]


def test_is_valid_checks_size_and_magic(tmp_path):
    f = tmp_path / "m.gguf"
    f.write_bytes(GOOD)
    assert lm.is_valid(f, len(GOOD)) and not lm.is_valid(f, len(GOOD) + 1)
    assert not lm.is_valid(tmp_path / "missing.gguf", 4)


def test_the_default_target_is_the_real_users_models_folder(tmp_path, monkeypatch):
    import corecycler.config.paths as paths

    monkeypatch.setattr(paths, "user_home", lambda: tmp_path / "u")
    assert lm.default_path() == tmp_path / "u" / "models" / lm.NAME
    assert lm.SIZE == 1117320736 and lm.URL.endswith("/" + lm.NAME)
