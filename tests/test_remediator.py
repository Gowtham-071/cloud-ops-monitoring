"""Unit tests for the remediator's guards, retries and incident log. No network or processes."""

import json
import shutil
import threading

import pytest
from conftest import ROOT
from prometheus_client import REGISTRY

SOURCE = ROOT / "services" / "remediator" / "remediator.py"
STARTS_AT = "2026-12-25T10:00:00.123456789Z"


def make_alert(status="firing", name="SampleAppDown", severity="critical", starts_at=STARTS_AT):
    return {
        "status": status,
        "labels": {"alertname": name, "severity": severity, "job": "sample_app"},
        "annotations": {"summary": "Sample Order API is DOWN"},
        "fingerprint": "1207ad8c73e545ca",
        "startsAt": starts_at,
        "endsAt": "2026-12-25T10:00:12.123456789Z" if status == "resolved" else "0001-01-01T00:00:00Z",
    }


class FakeTarget:
    """Stands in for the monitored app, plus a clock that only moves when the code waits."""

    def __init__(self):
        self.now = 1_000_000.0
        self.healthy = False
        self.restart_works = True
        self.restarts = 0

    def restart(self):
        self.restarts += 1
        self.healthy = self.restart_works
        return True, "fake restart"

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def lab(load_service, monkeypatch, tmp_path):
    monkeypatch.setenv("LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("ENABLE_FAULT_HOOKS", "true")
    module = load_service(SOURCE)
    target = FakeTarget()
    monkeypatch.setattr(module, "_is_target_healthy", lambda: target.healthy)
    monkeypatch.setattr(module, "_perform_restart", target.restart)
    monkeypatch.setattr(module.time, "time", lambda: target.now)
    monkeypatch.setattr(module.time, "sleep", target.advance)
    monkeypatch.setattr(module._guard_reset, "wait", target.advance)
    module.target = target
    return module


def logged(lab):
    return [json.loads(line) for line in lab.INCIDENTS_JSONL.read_text().splitlines()]


def outcomes(lab):
    return [row["outcome"] for row in logged(lab)]


def metric(name):
    return REGISTRY.get_sample_value(name, {"service": "sample_app"})


def test_restarts_a_stopped_service(lab):
    lab._remediate(make_alert())
    assert outcomes(lab) == ["RECOVERED"]
    assert lab.target.restarts == 1


def test_healthy_service_is_not_restarted(lab):
    lab.target.healthy = True
    lab._remediate(make_alert())
    assert outcomes(lab) == ["SKIPPED"]
    assert lab.target.restarts == 0


def test_cooldown_delays_the_restart_but_does_not_drop_it(lab):
    lab._remediate(make_alert())
    first_restart = lab._last_restart_time
    lab.target.healthy = False
    lab.target.advance(5)

    lab._remediate(make_alert(starts_at="2026-12-25T10:00:30Z"))

    assert outcomes(lab) == ["RECOVERED", "COOLDOWN", "RECOVERED"]
    assert lab._last_restart_time - first_restart >= lab.COOLDOWN_SECONDS


def test_service_that_recovers_during_cooldown_is_left_alone(lab, monkeypatch):
    lab._remediate(make_alert())
    lab.target.healthy = False
    monkeypatch.setattr(lab._guard_reset, "wait", lambda _s: setattr(lab.target, "healthy", True))

    lab._remediate(make_alert())

    assert outcomes(lab) == ["RECOVERED", "COOLDOWN", "SKIPPED"]
    assert lab.target.restarts == 1


def test_service_that_never_starts_escalates_from_a_single_alert(lab):
    """Regression: this used to retry forever, because old restarts aged out of the window."""
    lab.target.restart_works = False
    lab._remediate(make_alert())

    assert lab.target.restarts == lab.MAX_RESTARTS_IN_WINDOW
    assert outcomes(lab).count("FAILED") == 3
    assert outcomes(lab)[-1] == "ESCALATED"
    assert metric("remediator_breaker_open") == 1
    assert metric("remediator_escalations_total") == 1


def test_repeated_crashes_escalate_on_the_fourth(lab):
    for _ in range(4):
        lab.target.healthy = False
        lab._remediate(make_alert())
        lab.target.advance(40)
    assert lab.target.restarts == 3
    assert outcomes(lab)[-1] == "ESCALATED"


def test_breaker_stays_open_after_the_window_until_service_is_healthy(lab):
    lab.target.restart_works = False
    lab._remediate(make_alert())
    lab.target.advance(lab.WINDOW_SECONDS * 2)

    lab._remediate(make_alert())
    assert lab.target.restarts == 3, "breaker must not quietly re-arm"
    assert metric("remediator_escalations_total") == 1

    # A resolved event while the service is still down must not re-arm it either.
    lab._handle_single_alert(make_alert("resolved"))
    assert lab._breaker_open

    lab.target.healthy = True
    lab._handle_single_alert(make_alert("resolved"))
    assert not lab._breaker_open
    assert metric("remediator_breaker_open") == 0


def test_resolved_closes_the_same_incident_with_recovery_text(lab):
    lab._remediate(make_alert("firing"))
    lab._handle_single_alert(make_alert("resolved"))
    fired, closed = logged(lab)
    assert fired["incident_id"] == closed["incident_id"]
    assert closed["outcome"] == "CLOSED"
    assert closed["details"] == "Sample Order API recovered; alert was firing for 12.0s."


def test_a_later_outage_gets_a_new_incident_id(lab):
    first = lab._incident_id(make_alert())
    second = lab._incident_id(make_alert(starts_at="2026-12-25T11:00:00Z"))
    assert first != second


def test_warning_alerts_are_logged_and_never_restart(lab):
    lab._handle_single_alert(make_alert(name="SampleAppHighLatency", severity="warning"))
    assert outcomes(lab) == ["NOTIFIED"]
    assert lab.target.restarts == 0


def test_webhook_replies_before_the_restart_finishes(lab, monkeypatch):
    """Regression: replying after the health check outlasted Alertmanager's 15s timeout."""
    release = threading.Event()
    finished = threading.Event()

    def slow_remediation(_alert):
        release.wait(5)
        finished.set()

    monkeypatch.setattr(lab, "_remediate", slow_remediation)
    client = lab.app.test_client()

    first = client.post("/webhook/alert", json={"alerts": [make_alert()]})
    duplicate = client.post("/webhook/alert", json={"alerts": [make_alert()]})

    assert not finished.is_set()
    assert first.get_json()["results"][0]["outcome"] == "ACCEPTED"
    assert duplicate.get_json()["results"][0]["outcome"] == "IN_PROGRESS"
    release.set()
    assert finished.wait(5)


def test_counters_are_exported_at_zero_from_startup(lab):
    assert metric("remediator_escalations_total") == 0
    assert metric("remediator_restarts_succeeded_total") == 0


def test_loads_from_the_flat_container_layout(load_service, monkeypatch, tmp_path):
    """Regression: the image copies the script to /app/remediator.py, which crashed on import."""
    monkeypatch.delenv("LOG_DIR", raising=False)
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    shutil.copy(SOURCE, app_dir)
    assert load_service(app_dir / "remediator.py").REPO_ROOT == app_dir
