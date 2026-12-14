"""iGPU Curve Optimizer tuning: monitor, load, search, crash recovery, CLI, service.

Everything is faked: zensmu, the load tool, the kernel log, the clock.
"""

from __future__ import annotations

import json
import subprocess
import threading

import pytest

from corecycler.engine import gpu_monitor as gm
from corecycler.engine.backends import gpu_load as gl
from corecycler.tuner import igpu_tuner as igt


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    import corecycler.config.paths as paths

    monkeypatch.setattr(paths, "user_home", lambda: tmp_path / "home")
    monkeypatch.setattr(igt, "LOAD_EXIT_GRACE_S", 0.01)


# --- fakes ------------------------------------------------------------------------------


class Zen:
    """Records every iGPU value written, and what the state file journaled at that moment."""

    def __init__(self, path=None, fail_zero=False):
        self.values: list[int] = []
        self.journal_at_write: list[object] = []
        self.path = path
        self.fail_zero = fail_zero

    def run_write(self, args, **_kw):
        assert args[:2] == ["co", "set"] and args[2] == "--igpu"
        v = int(args[3])
        self.values.append(v)
        if self.path is not None and v != 0:
            st = igt.load_state(self.path)
            self.journal_at_write.append(st.inflight["value"] if st and st.inflight else None)
        if v == 0 and self.fail_zero:
            return False, "smu busy"
        return True, "Done"

    def available(self):
        return True

    def capabilities(self):
        return frozenset({"igpu_co"})


class Load:
    def __init__(self, mixed, hw, value):
        self.mixed = mixed
        self.hw = hw
        self.value = value
        self.done = threading.Event()
        self.stops: list[bool] = []
        self.exit = None
        self.detail = ""

    def start(self):
        self.hw.loads.append(self)
        kind = igt.CONFIRM if self.mixed else igt.SOAK
        act = self.hw.script.get((kind, self.value), self.hw.script.get(self.value, "pass"))
        if act == "kernel":
            self.hw.monitor.on_warning(
                gm.GpuWarning(gm.KERNEL, "ring timeout", "amdgpu: ring gfx_0.0.0 timeout, signaled seq=1")
            )
        elif act == "temp":
            self.hw.monitor.on_warning(gm.GpuWarning(gm.TEMPERATURE, "GPU temperature 97 °C", ""))
        elif act in ("exit", "lost"):
            self.exit = 1
            self.detail = "VK_ERROR_DEVICE_LOST" if act == "lost" else "cannot open display"
            self.done.set()
        elif act == "stop":
            self.hw.tuner.request_stop()
        elif act == "pause":
            self.hw.pause_flag = True
        elif act == "boom":
            raise RuntimeError("load tool vanished")

    def stop(self, wait=True):
        self.stops.append(wait)

    def result(self):
        return gl.LoadResult(1.0, self.exit, 1, self.detail)


class Monitor:
    def __init__(self, on_warning, limit):
        self.on_warning = on_warning
        self.limit = limit
        self.last_temp = 60.0
        self.stopped = False

    def start(self):
        pass

    def stop(self):
        self.stopped = True


class Hw:
    def __init__(self, tmp_path, script=None, **cfg):
        self.path = tmp_path / "state" / igt.STATE_NAME
        self.zen = Zen(self.path)
        self.script = script or {}
        self.loads: list[Load] = []
        self.monitor = None
        self.tuner = None
        self.pause_flag = False
        self.t = 0.0
        self.boot = "boot-1"
        self.scan_hit = None
        self.results = tmp_path / "profiles"
        self.cap = None
        self.config = igt.IgpuTuneConfig(**{"soak_min": 5, "confirm_min": 20, **cfg})

    def clock(self):
        self.t += 5000.0
        return self.t

    def load_factory(self, mixed):
        return Load(mixed, self, self.tuner.state.next_value)

    def monitor_factory(self, on_warning, limit):
        self.monitor = Monitor(on_warning, limit)
        return self.monitor

    def new(self):
        return igt.new_session(self.config, self.path, read_cap=lambda: self.cap)

    def tuner_for(self, st):
        self.tuner = igt.IgpuTuner(
            st,
            zen=self.zen,
            load_factory=self.load_factory,
            monitor_factory=self.monitor_factory,
            path=self.path,
            clock=self.clock,
            wall=lambda: 1_000_000.0,
            sleep=lambda _s: None,
            boot_id=lambda: self.boot,
            scan=lambda _since: self.scan_hit,
            read_cap=lambda: self.cap,
            set_cap=lambda mhz: (True, "ok"),
            card_max=lambda: 2900,
            results_base=self.results,
            pause_requested=lambda: self.pause_flag,
        )
        return self.tuner

    def run(self, st=None):
        return self.tuner_for(st or self.new()).run()


def soaked(st):
    return [(t["kind"], t["value"], t["verdict"]) for t in st.tests]


# --- monitor -------------------------------------------------------------------------------


KERNEL_LINES = [
    ("[ 812.1] [drm:amdgpu_job_timedout [amdgpu]] *ERROR* ring gfx_0.0.0 timeout, signaled seq=1", "ring timeout"),
    ("[ 812.2] amdgpu 0000:c5:00.0: amdgpu: GPU reset begin!", "GPU reset"),
    ("[ 9.1] amdgpu 0000:c5:00.0: amdgpu: [gfxhub] page fault (src_id:0 ring:24 vmid:3)", "page fault"),
    ("[ 9.2] amdgpu 0000:c5:00.0: amdgpu: GCVM_L2_PROTECTION_FAULT_STATUS:0x00000000", None),
    ("[ 9.3] amdgpu 0000:c5:00.0: amdgpu:   VM_L2_PROTECTION_FAULT_STATUS:0x00301031", "VM protection fault"),
    ("[ 9.4] amdgpu 0000:c5:00.0: amdgpu: MES failed to respond to msg=MISC (WAIT_REG_MEM)", "MES failure"),
    ("[ 9.5] [drm:amdgpu_ring_test_helper [amdgpu]] *ERROR* ring kiq_0.2.1.0 test failed (-110)", "ring test failed"),
    ("[ 9.6] amdgpu 0000:c5:00.0: amdgpu: SMU: I'm not done with your previous command", "SMU failure"),
    ("[ 9.7] amdgpu 0000:c5:00.0: [drm] *ERROR* dc_dmub_srv_log_diagnostic_data", "amdgpu error"),
]


@pytest.mark.parametrize(("line", "label"), KERNEL_LINES)
def test_monitor_patterns(line, label):
    got = gm.match_line(line)
    if label is None:
        assert got in (None, "VM protection fault")  # GCVM_ lines also carry the fault name
    else:
        assert got == label


@pytest.mark.parametrize(
    "line",
    [
        "[ 1.0] amdgpu 0000:c5:00.0: amdgpu: SMU is initialized successfully!",
        "[ 2.0] usb 3-1: new high-speed USB device number 2",
        "[ 3.0] [drm] Initialized amdgpu 3.61.0 for 0000:c5:00.0",
    ],
)
def test_monitor_ignores_normal_lines(line):
    assert gm.match_line(line) is None


class Source:
    name = "fake"

    def __init__(self, lines, hold=False):
        self._lines = lines
        self._hold = hold
        self._closed = threading.Event()

    def lines(self):
        yield from self._lines
        if self._hold:
            self._closed.wait(5)

    def close(self):
        self._closed.set()


def _watch(**kw):
    got = []
    done = threading.Event()

    def on(w):
        got.append(w)
        done.set()

    m = gm.GpuMonitor(on, poll_s=0.01, **kw)
    m.start()
    done.wait(3)
    m.stop()
    return got, m


def test_monitor_reports_the_first_kernel_failure_once():
    got, m = _watch(
        source=Source(["[ 1.0] normal line", KERNEL_LINES[0][0], KERNEL_LINES[1][0]], hold=True),
    )
    assert len(got) == 1 and got[0].kind == gm.KERNEL and got[0].label == "ring timeout"
    assert "gfx_0.0.0" in got[0].line and m.warning is got[0]


def test_monitor_custom_patterns_are_injectable():
    got, _ = _watch(source=Source(["custom trouble here"], hold=True), patterns=[("mine", r"custom trouble")])
    assert got[0].label == "mine"


def test_monitor_temperature_limit():
    temps = iter([80.0, 94.0, 96.5])
    got, m = _watch(temp_reader=lambda: next(temps, 96.5), temp_limit_c=95)
    assert got[0].kind == gm.TEMPERATURE and "96" in got[0].label
    assert m.last_temp == 96.5


def test_monitor_reader_that_ends_is_a_warning():
    got, _ = _watch(source=Source(["[ 1.0] fine"]))
    assert got[0].kind == gm.MONITOR


def test_read_gpu_temp_takes_edge_and_junction(tmp_path):
    hw = tmp_path / "hwmon" / "hwmon3"
    hw.mkdir(parents=True)
    for i, (label, milli) in enumerate((("edge", 61000), ("junction", 72500), ("mem", 99000)), 1):
        (hw / f"temp{i}_label").write_text(label)
        (hw / f"temp{i}_input").write_text(str(milli))
    assert gm.read_gpu_temp(tmp_path) == 72.5
    assert gm.read_gpu_temp(None) is None


def test_scan_since_finds_a_survived_reset():
    out = subprocess.CompletedProcess(
        [], 0, stdout="[ 5.0] fine\n[ 6.0] amdgpu 0000:c5:00.0: amdgpu: GPU reset begin!\n"
    )
    calls = []

    def run(argv, **_kw):
        calls.append(argv)
        return out

    hit = gm.scan_since(1234.9, which=lambda _n: "/usr/bin/journalctl", run=run)
    assert hit.label == "GPU reset"
    assert "@1234" in calls[0] and "-b" in calls[0]
    assert gm.scan_since(1, which=lambda _n: None) is False


def test_pick_source_prefers_a_readable_journal(tmp_path):
    ok = subprocess.CompletedProcess([], 0, stdout="[ 0.0] Linux version\n")
    empty = subprocess.CompletedProcess([], 0, stdout="")
    assert isinstance(gm.pick_source(lambda _n: "/bin/journalctl", lambda *a, **k: ok), gm.JournalSource)
    nothing = tmp_path / "kmsg"
    assert gm.pick_source(lambda _n: "/bin/journalctl", lambda *a, **k: empty, kmsg=nothing) is None


# --- load ------------------------------------------------------------------------------------


def test_find_tools_order_and_flags(tmp_path):
    model = tmp_path / "m.gguf"
    model.write_text("x")
    have = {"vkmark": "/usr/bin/vkmark", "glmark2-wayland": "/usr/bin/glmark2-wayland", "llama-bench": "/b/llama-bench"}
    tools = gl.find_tools(have.get, llama_model=str(model), headless=lambda _b: True)
    assert list(tools) == [gl.VKMARK, gl.GLMARK2, gl.LLAMA]
    assert tools[gl.VKMARK].argv[1:] == ("--present-mode", "immediate", "--run-forever", "--winsys", "headless")
    assert "--off-screen" in tools[gl.GLMARK2].argv
    assert gl.pick_tool(gl.AUTO, tools).key == gl.VKMARK
    # llama-bench needs a model file; nothing found disables the mode
    assert gl.LLAMA not in gl.find_tools(have.get, llama_model="", headless=lambda _b: False)
    assert gl.pick_tool(gl.AUTO, gl.find_tools(lambda _n: None)) is None
    lines = gl.doctor_lines(lambda _n: None)
    assert any("disabled" in line for line in lines)


class Proc:
    def __init__(self, code_after=None, code=0):
        self.polls = 0
        self.code_after = code_after
        self.code = code
        self.terminated = False

    def poll(self):
        self.polls += 1
        if self.terminated:
            return -15
        if self.code_after is not None and self.polls > self.code_after:
            return self.code
        return None

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        return -15

    def kill(self):
        self.terminated = True


def test_load_restarts_a_tool_that_ends_cleanly_and_stops_on_request():
    procs = []

    def popen(argv, **_kw):
        procs.append(Proc(code_after=1, code=0) if len(procs) < 2 else Proc())
        return procs[-1]

    load = gl.GpuLoad(["vkmark"], popen=popen)
    load.start()
    for _ in range(100):
        if len(procs) >= 3:
            break
        threading.Event().wait(0.02)
    load.stop()
    assert load.done.is_set() and len(procs) == 3 and procs[-1].terminated
    assert load.result().exit_code is None and load.result().ok


def test_load_reports_a_tool_failure():
    def popen(argv, stderr=None, **_kw):
        stderr.write(b"vkmark: VK_ERROR_DEVICE_LOST\n")
        stderr.flush()
        return Proc(code_after=0, code=2)

    load = gl.GpuLoad(["vkmark"], popen=popen)
    load.start()
    assert load.done.wait(3)
    res = load.result()
    assert res.exit_code == 2 and not res.ok and res.device_lost


def test_mixed_load_alternates_bursts_and_gaps():
    procs = []
    t = {"now": 0.0}

    def clock():
        t["now"] += 10.0
        return t["now"]

    def popen(argv, **_kw):
        procs.append(Proc())
        return procs[-1]

    load = gl.GpuLoad(["glmark2"], mixed=True, popen=popen, clock=clock, heavy_s=15, gaps_s=(0.0,))
    load.start()
    for _ in range(100):
        if len(procs) >= 3:
            break
        threading.Event().wait(0.02)
    load.stop()
    assert len(procs) >= 3 and all(p.terminated for p in procs)


# --- config ------------------------------------------------------------------------------------


def test_config_limits():
    assert igt.IgpuTuneConfig().validate() == []
    assert igt.IgpuTuneConfig().floor == -15 and igt.IgpuTuneConfig().step == 2
    assert any("floor" in e for e in igt.IgpuTuneConfig(floor=-16).validate())
    assert igt.IgpuTuneConfig(floor=-20, allow_below_hard_floor=True).validate() == []
    assert any("floor" in e for e in igt.IgpuTuneConfig(floor=-31, allow_below_hard_floor=True).validate())
    assert any("step" in e for e in igt.IgpuTuneConfig(step=6).validate())
    assert any("step" in e for e in igt.IgpuTuneConfig(step=0).validate())
    assert any("start" in e for e in igt.IgpuTuneConfig(start=2).validate())
    assert any("load" in e for e in igt.IgpuTuneConfig(load="furmark").validate())
    cfg = igt.IgpuTuneConfig.from_json(json.dumps({"step": 3, "unknown": 1}))
    assert cfg.step == 3


# --- the search ---------------------------------------------------------------------------------


def test_clean_search_steps_to_the_floor_and_confirms(tmp_path):
    hw = Hw(tmp_path)
    assert hw.run() == igt.COMPLETED
    st = igt.load_state(hw.path)
    soaks = [v for k, v, r in soaked(st) if k == igt.SOAK]
    assert soaks == [0, -2, -4, -6, -8, -10, -12, -14, -15]
    assert soaked(st)[-1] == (igt.CONFIRM, -15, igt.PASS)
    assert st.result_value == -15
    assert min(hw.zen.values) == -15  # never below the floor
    assert hw.zen.values[-1] == 0
    assert [ld.mixed for ld in hw.loads] == [False] * 9 + [True]  # confirm runs the mixed load


def test_failure_backs_off_two_and_confirms_and_stores_the_result(tmp_path):
    from corecycler.profiles import results

    hw = Hw(tmp_path, script={-10: "kernel"})
    hw.cap = 2400
    assert hw.run() == igt.COMPLETED
    st = igt.load_state(hw.path)
    assert soaked(st)[-2:] == [(igt.SOAK, -10, igt.FAIL), (igt.CONFIRM, -8, igt.PASS)]
    assert "ring timeout" in st.tests[-2]["reason"]
    assert st.result_value == -8 and st.proven_igpu_mhz == 2400
    stored = results.load_store(hw.results)["gpu"]
    assert stored[-1]["offsets"] == {"igpu": -8} and stored[-1]["proven_igpu_mhz"] == 2400
    assert "failed at -10" in stored[-1]["tests"]


def test_auto_clock_records_the_card_max(tmp_path):
    hw = Hw(tmp_path, floor=-2)
    assert hw.run() == igt.COMPLETED
    assert igt.load_state(hw.path).proven_igpu_mhz == 2900


def test_confirm_failure_backs_off_again(tmp_path):
    hw = Hw(tmp_path, script={-10: "kernel", (igt.CONFIRM, -8): "kernel"})
    assert hw.run() == igt.COMPLETED
    st = igt.load_state(hw.path)
    assert soaked(st)[-3:] == [(igt.SOAK, -10, igt.FAIL), (igt.CONFIRM, -8, igt.FAIL), (igt.CONFIRM, -6, igt.PASS)]
    assert st.result_value == -6


def test_failure_at_stock_fails_the_session(tmp_path):
    hw = Hw(tmp_path, script={0: "kernel"})
    assert hw.run() == igt.FAILED
    assert "stock" in igt.load_state(hw.path).note


def test_failure_one_step_from_zero_keeps_zero(tmp_path):
    hw = Hw(tmp_path, script={-2: "kernel"})
    assert hw.run() == igt.COMPLETED
    st = igt.load_state(hw.path)
    assert st.result_value is None and st.result_id is None


def test_custom_step_and_start(tmp_path):
    hw = Hw(tmp_path, start=-4, step=3, floor=-12, script={-10: "kernel"})
    hw.run()
    st = igt.load_state(hw.path)
    assert [v for k, v, _ in soaked(st) if k == igt.SOAK] == [-4, -7, -10]
    assert st.result_value == -8


def test_first_warning_stops_load_writes_zero_and_records(tmp_path):
    hw = Hw(tmp_path, script={-4: "kernel"})
    st = hw.new()
    tuner = hw.tuner_for(st)
    st.next_value = -4
    out = tuner.run_slot(-4, igt.SOAK, 300)
    assert out.verdict == igt.FAIL and "gfx_0.0.0" in out.reason
    load = hw.loads[0]
    assert load.stops[0] is False  # signalled at once, without waiting
    i = hw.zen.values.index(-4)
    assert hw.zen.values[i + 1] == 0  # the warning path wrote 0 straight away
    assert hw.zen.values[-1] == 0 and hw.monitor.stopped


def test_value_is_journaled_before_it_is_written(tmp_path):
    hw = Hw(tmp_path, floor=-4)
    hw.run()
    assert [v for v in hw.zen.values if v] == [-2, -4, -4]
    assert hw.zen.journal_at_write == [-2, -4, -4]
    assert igt.load_state(hw.path).inflight is None


def test_temperature_pauses_without_penalising_the_value(tmp_path):
    hw = Hw(tmp_path, script={-6: "temp"})
    assert hw.run() == igt.PAUSED
    st = igt.load_state(hw.path)
    assert st.next_value == -6 and st.fail_bound is None and "temperature" in st.note.lower()
    assert hw.zen.values[-1] == 0


def test_load_tool_error_pauses_but_device_lost_fails(tmp_path):
    hw = Hw(tmp_path, script={-2: "exit"})
    assert hw.run() == igt.PAUSED
    st = igt.load_state(hw.path)
    assert st.next_value == -2 and "cannot open display" in st.note
    hw2 = Hw(tmp_path / "b", script={-2: "lost"})
    hw2.run()
    assert (igt.SOAK, -2, igt.FAIL) in soaked(igt.load_state(hw2.path))


def test_late_kernel_line_after_the_slot_fails_it(tmp_path):
    hw = Hw(tmp_path, floor=-2)
    hw.scan_hit = gm.GpuWarning(gm.KERNEL, "GPU reset", "amdgpu: GPU reset begin!")
    hw.run()
    assert soaked(igt.load_state(hw.path))[0] == (igt.SOAK, 0, igt.FAIL)


@pytest.mark.parametrize(("act", "status"), [("stop", igt.STOPPED), ("pause", igt.PAUSED)])
def test_stop_and_pause_write_zero_and_keep_the_value(tmp_path, act, status):
    hw = Hw(tmp_path, script={-4: act})
    assert hw.run() == status
    st = igt.load_state(hw.path)
    assert st.next_value == -4 and st.fail_bound is None and st.interrupted["value"] == -4
    assert hw.zen.values[-1] == 0 and hw.zen.values[-2] == 0


def test_an_error_mid_slot_still_writes_zero(tmp_path):
    hw = Hw(tmp_path, script={-2: "boom"})
    assert hw.run() == igt.PAUSED
    st = igt.load_state(hw.path)
    assert "vanished" in st.note and st.inflight is None
    assert hw.zen.values[-1] == 0 and hw.zen.values[-2] == 0


def test_zero_write_failure_pauses(tmp_path):
    hw = Hw(tmp_path)
    hw.zen.fail_zero = True
    assert hw.run() == igt.PAUSED
    assert [v for v in hw.zen.values if v] == []  # nothing is tried when 0 cannot be written first


def test_clock_cap_changed_since_the_start_pauses(tmp_path):
    hw = Hw(tmp_path)
    st = hw.new()
    hw.cap = 2000
    assert hw.tuner_for(st).run() == igt.PAUSED
    assert "capped" in igt.load_state(hw.path).note
    assert [v for v in hw.zen.values if v] == []


# --- crash recovery --------------------------------------------------------------------------------


def _interrupted(hw, value=-10, boot="boot-0", kind=igt.SOAK):
    st = hw.new()
    st.next_value, st.best = value, value + 2
    st.tests = [{"value": value + 2, "kind": igt.SOAK, "verdict": igt.PASS, "reason": "", "seconds": 300}]
    st.inflight = {"value": value, "kind": kind, "started": 999.0, "boot_id": boot}
    igt.save_state(st, hw.path)
    return igt.load_state(hw.path)


def test_resume_after_reboot_counts_the_journaled_value_as_failed(tmp_path):
    hw = Hw(tmp_path)
    st = _interrupted(hw)
    hw.run(st)
    st = igt.load_state(hw.path)
    crash = next(t for t in st.tests if t.get("crash"))
    assert crash["value"] == -10 and "restarted" in crash["reason"]
    assert hw.zen.values[0] == 0  # 0 first, before anything else
    assert hw.zen.values[1] == -8 and st.result_value == -8  # backed off 2 and confirmed


def test_resume_after_a_survived_gpu_reset(tmp_path):
    hw = Hw(tmp_path)
    st = _interrupted(hw, boot="boot-1")
    hw.scan_hit = gm.GpuWarning(gm.KERNEL, "GPU reset", "amdgpu: GPU reset(2) succeeded!")
    tuner = hw.tuner_for(st)
    tuner._recover()
    assert "kernel survived" in st.tests[-1]["reason"] and st.next_value == -8 and st.phase == igt.CONFIRM


def test_resume_after_an_app_or_desktop_crash(tmp_path):
    hw = Hw(tmp_path)
    st = _interrupted(hw, boot="boot-1")
    hw.tuner_for(st)._recover()
    assert "desktop ended" in st.tests[-1]["reason"] and st.next_value == -8


def test_three_crashes_in_a_row_pause(tmp_path):
    hw = Hw(tmp_path)
    st = _interrupted(hw)
    st.crash_streak = 2
    assert hw.run(st) == igt.PAUSED
    st = igt.load_state(hw.path)
    assert "3 crashes" in st.note
    assert [v for v in hw.zen.values if v] == []


def test_a_passing_slot_resets_the_crash_streak(tmp_path):
    hw = Hw(tmp_path)
    st = _interrupted(hw)
    st.crash_streak = 1
    hw.run(st)
    assert igt.load_state(hw.path).crash_streak == 0


# --- proven value, status, resume-from, restore, panic ---------------------------------------------


def _paused_after_fail(hw):
    hw.script = {-10: "kernel", (igt.CONFIRM, -8): "pause"}
    hw.run()
    return igt.load_state(hw.path)


def test_proven_value_and_status_lines(tmp_path):
    hw = Hw(tmp_path)
    st = _paused_after_fail(hw)
    assert igt.proven_value(st) == (-8, "passed a 5 min soak")
    assert igt.failed_values(st) == [-10]
    lines = igt.describe(st)
    assert lines[0].startswith("Proven: -8") and lines[1] == "Failed: -10"
    assert lines[2].startswith("Next: confirm -8 for 20 min")
    st.inflight = {"value": -8}
    assert "counts as failed" in igt.describe(st)[2]
    empty = Hw(tmp_path / "e").new()
    assert igt.proven_value(empty) == (0, "nothing proven yet")


def test_proven_value_ignores_passes_at_or_below_a_failure(tmp_path):
    st = Hw(tmp_path).new()
    st.tests = [
        {"value": -8, "kind": igt.SOAK, "verdict": igt.PASS},
        {"value": -8, "kind": igt.CONFIRM, "verdict": igt.FAIL},
    ]
    st.fail_bound = -8
    assert igt.proven_value(st)[0] == 0


def test_resume_testing_continues_to_the_confirm(tmp_path):
    hw = Hw(tmp_path)
    _paused_after_fail(hw)
    hw.script, hw.pause_flag = {}, False
    assert hw.run(igt.load_state(hw.path)) == igt.COMPLETED
    st = igt.load_state(hw.path)
    assert st.result_value == -8 and soaked(st)[-1] == (igt.CONFIRM, -8, igt.PASS)


def test_resume_from_closer_to_zero_searches_further(tmp_path):
    hw = Hw(tmp_path)
    st = _paused_after_fail(hw)
    line = igt.edit_resume(st, -4)
    assert "known good" in line and st.phase == igt.SEARCH and st.next_value == -6 and st.best == -4


def test_resume_from_deeper_is_confirmed_first(tmp_path):
    hw = Hw(tmp_path)
    st = _paused_after_fail(hw)
    line = igt.edit_resume(st, -12)
    assert "untested" in line and st.phase == igt.CONFIRM and st.next_value == -12


def test_resume_from_rules(tmp_path):
    hw = Hw(tmp_path)
    st = _paused_after_fail(hw)
    assert igt.edit_resume(st, -8) == ""  # the proven value: nothing changes
    with pytest.raises(ValueError):
        igt.edit_resume(st, -16)  # never below the floor
    with pytest.raises(ValueError):
        igt.edit_resume(st, 1)
    st.inflight = {"value": -8}
    with pytest.raises(ValueError):
        igt.edit_resume(st, -4)


def test_resume_from_reopens_a_completed_session(tmp_path):
    hw = Hw(tmp_path, script={-10: "kernel"})
    hw.run()
    st = igt.load_state(hw.path)
    igt.edit_resume(st, -9)
    assert st.status == igt.PAUSED and st.result_id is None and st.next_value == -9 and st.phase == igt.CONFIRM


def test_panic_during_a_slot_counts_it_failed(tmp_path):
    hw = Hw(tmp_path, script={-6: "stop"})
    hw.run()
    line = igt.note_panic(hw.path, now=1_000_010.0)
    st = igt.load_state(hw.path)
    assert "Panic" in line and st.status == igt.STOPPED and st.next_value == -4 and st.phase == igt.CONFIRM
    assert igt.note_panic(hw.path, now=1_000_020.0) == ""  # only once
    # a stop long before the panic is not blamed
    hw2 = Hw(tmp_path / "b", script={-6: "stop"})
    hw2.run()
    assert igt.note_panic(hw2.path, now=1_000_000.0 + 3600) == ""


def test_restore_value_prefers_the_session_then_a_stored_result(tmp_path):
    from corecycler.profiles import results

    hw = Hw(tmp_path)
    assert igt.restore_value(hw.path, hw.results) is None
    results.add_gpu_result("old", 2900, offsets={"igpu": -5}, base=hw.results)
    assert igt.restore_value(hw.path, hw.results) == (-5, "stored GPU result old")
    _paused_after_fail(hw)
    assert igt.restore_value(hw.path, hw.results) == (-8, "iGPU tuning session, passed a 5 min soak")


def test_restore_session_value_writes_proven_never_inflight(tmp_path):
    hw = Hw(tmp_path)
    st = _paused_after_fail(hw)
    st.inflight = {"value": -10}
    zen = Zen()
    ok, text = igt.restore_session_value(st, zen, hw.path)
    assert ok and zen.values == [-8] and "-8" in text
    assert "Restore last known good" in igt.load_state(hw.path).log[-1]
    fresh = Hw(tmp_path / "f").new()
    zen2 = Zen()
    igt.restore_session_value(fresh, zen2, Hw(tmp_path / "f").path)
    assert zen2.values == [0]


def test_new_session_keeps_the_old_state_file(tmp_path):
    hw = Hw(tmp_path)
    hw.new()
    hw.new()
    assert (hw.path.parent / "igpu-tune-1.json").exists() and hw.path.exists()
