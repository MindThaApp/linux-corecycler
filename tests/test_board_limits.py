"""Board power ceilings, learned from zensmu's clamp reports."""

from corecycler.power import board_limits as bl

MSG = (
    "error: motherboard/BIOS firmware clamped apu.stapm_w (req 140W cap 132) "
    "(SMU accepted the command but capped the limit at the board VRM/BIOS ceiling; check BIOS PBO Limits)"
)


def test_parses_every_clamp_in_a_message():
    assert bl.parse(MSG) == {"stapm": 132}
    two = "clamped apu.fast_w (req 160W cap 154); firmware clamped apu.slow_w (req 160W cap 152)"
    assert bl.parse(two) == {"fast": 154, "slow": 152}
    assert bl.parse("Done") == {}


def test_record_keeps_and_merges(tmp_path):
    f = tmp_path / "board-limits.json"
    bl.record(MSG, f)
    bl.record("clamped apu.fast_w (req 160W cap 154)", f)
    assert bl.load(f) == {"stapm": 132, "fast": 154}


def test_record_ignores_messages_without_a_clamp(tmp_path):
    f = tmp_path / "board-limits.json"
    bl.record("Done", f)
    assert not f.exists()


def test_a_broken_file_reads_as_empty(tmp_path):
    f = tmp_path / "board-limits.json"
    f.write_text("{not json")
    assert bl.load(f) == {}


def test_over_names_the_ceiling(tmp_path):
    f = tmp_path / "board-limits.json"
    bl.record(MSG, f)
    assert bl.over("stapm", 140, f) == 132
    assert bl.over("stapm", 132, f) is None
    assert bl.over("slow", 200, f) is None  # no known ceiling
