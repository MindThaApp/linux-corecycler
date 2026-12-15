"""When the background service quits with an error, the app can say why."""

from types import SimpleNamespace

from corecycler.service_install import TunerService


def _runner(failed=True, journal=""):
    calls = []

    def run(argv, **_kw):
        calls.append(argv)
        if argv[:2] == ["systemctl", "is-failed"]:
            return SimpleNamespace(
                returncode=0 if failed else 1, stdout="failed\n" if failed else "active\n", stderr=""
            )
        if argv[:2] == ["systemctl", "show"]:
            return SimpleNamespace(returncode=0, stdout="abc123\n", stderr="")
        if argv[0] == "journalctl":
            return SimpleNamespace(returncode=0, stdout=journal, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    return run, calls


JOURNAL = (
    "corecycler service: starting a new session for the app\n"
    "2026-12-15 15:25:31,100 INFO corecycler.smu.driver: Loaded CO shadow for this boot: {0: 0}\n"
    "Session Fmax set to 4450 MHz\n"
    "Session power limits 132/145/160 W could not be set: error: value 132W exceeds threshold\n"
    "Cannot start: the session's Fmax, power or iGPU clock settings were not applied.\n"
    "corecycler: engine did not start (status idle) — see log\n"
    "corecycler-tuner.service: Main process exited, code=exited, status=5/NOTINSTALLED\n"
)


def test_failed_run_reports_its_own_reason():
    run, calls = _runner(journal=JOURNAL)
    failure = TunerService(run=run).last_failure()
    assert failure is not None
    rid, text = failure
    assert rid == "abc123"
    assert "could not be set" in text and "Cannot start" in text
    assert "Loaded CO shadow" not in text and "Main process exited" not in text
    assert any("_SYSTEMD_INVOCATION_ID=abc123" in a for c in calls for a in c)


def test_a_clean_stop_reports_nothing():
    run, _ = _runner(failed=False)
    assert TunerService(run=run).last_failure() is None


def test_tab_shows_the_reason_once_when_the_service_quits(monkeypatch):
    from unittest.mock import patch

    from PySide6.QtWidgets import QApplication, QMessageBox

    QApplication.instance() or QApplication([])
    from corecycler.gui import tuner_tab as tt

    shown = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: shown.append(a[2]))
    tab = tt.TunerTab(None, None, None)
    fake = SimpleNamespace(last_failure=lambda: ("run1", "Cannot start: limits were not applied."))
    with patch.object(tt, "TunerService", return_value=fake):
        tab._service_view = True
        tab._leave_service_view()
        assert "stopped" in tab._status_label.text().lower()
        tab._service_view = True
        tab._leave_service_view()  # the same failed run: no second box
    assert len(shown) == 1 and "Cannot start" in shown[0]
