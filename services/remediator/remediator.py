"""Auto-Remediation Webhook Service for Prometheus Alertmanager.

Receives Alertmanager JSON webhooks on POST /webhook/alert and replies at once.
A background worker then applies the safety guards (already healthy, crash-loop
breaker, cooldown), restarts the target, verifies /health, and retries until the
service is healthy or the breaker escalates. Every step is logged to JSONL + CSV,
and self-observability metrics are exposed at /metrics.

Supports two restart backends via REMEDIATION_MODE:
- "local"  (default on Windows no-Docker lab): launches/monitors the Python process
- "docker" (used inside docker-compose): restarts the target container via Docker API
"""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import json
import logging
import os
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any

import requests
from flask import Flask, abort, jsonify, request
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
_HERE = Path(__file__).resolve().parent
# Repo checkout: <root>/services/remediator/remediator.py. Container image: /app/remediator.py.
REPO_ROOT = _HERE.parents[1] if _HERE.parent.name == "services" else _HERE
PORT = int(os.getenv("REMEDIATOR_PORT", "5002"))
HOST = os.getenv("REMEDIATOR_HOST", "127.0.0.1")
REMEDIATION_MODE = os.getenv("REMEDIATION_MODE", "local").lower()

TARGET_SERVICE_NAME = os.getenv("TARGET_SERVICE_NAME", "sample_app")
TARGET_DISPLAY_NAME = os.getenv("TARGET_DISPLAY_NAME", "Sample Order API")
TARGET_HEALTH_URL = os.getenv("TARGET_HEALTH_URL", "http://127.0.0.1:5001/health")
TARGET_SCRIPT = Path(os.getenv("TARGET_SCRIPT", str(REPO_ROOT / "services" / "sample_app" / "app.py")))
TARGET_CONTAINER = os.getenv("TARGET_CONTAINER", "sample_app")
DOCKER_SOCKET_PATH = os.getenv("DOCKER_SOCKET_PATH", "/var/run/docker.sock")

# Safety guards to prevent infinite restart loops and alert storms
COOLDOWN_SECONDS = int(os.getenv("COOLDOWN_SECONDS", "30"))
MAX_RESTARTS_IN_WINDOW = int(os.getenv("MAX_RESTARTS_IN_WINDOW", "3"))
WINDOW_SECONDS = int(os.getenv("WINDOW_SECONDS", "300"))
HEALTH_CHECK_TIMEOUT_S = int(os.getenv("HEALTH_CHECK_TIMEOUT_S", "15"))

# Lab-only: exposes POST /simulate-reset
ENABLE_FAULT_HOOKS = os.getenv("ENABLE_FAULT_HOOKS", "false").lower() == "true"

# Alerts that are allowed to trigger an automatic restart
AUTO_RESTART_ALERTS = {"SampleAppDown"}

LOG_DIR = Path(os.getenv("LOG_DIR", str(REPO_ROOT / "logs")))
LOG_DIR.mkdir(parents=True, exist_ok=True)
PID_DIR = REPO_ROOT / ".pids"

INCIDENTS_JSONL = LOG_DIR / "incidents.jsonl"
INCIDENTS_CSV = LOG_DIR / "incidents.csv"
SAMPLE_APP_PID_FILE = PID_DIR / "sample_app.pid"
SAMPLE_APP_LOG_FILE = LOG_DIR / "sample_app.log"

CSV_FIELDS = [
    "incident_id",
    "timestamp",
    "alert_name",
    "severity",
    "alert_status",
    "action",
    "outcome",
    "attempt_in_window",
    "recovery_duration_s",
    "details",
]

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] remediator: %(message)s",
)
logger = logging.getLogger(__name__)

app = Flask(__name__)

# ---------------------------------------------------------------------------
# Prometheus Metrics (monitoring the monitor!)
# ---------------------------------------------------------------------------
ALERTS_RECEIVED = Counter(
    "remediator_alerts_received_total",
    "Total webhook alerts received from Alertmanager.",
    ["alert_name", "severity", "status"],
)
RESTARTS_ATTEMPTED = Counter(
    "remediator_restarts_attempted_total",
    "Total automatic service restarts attempted.",
    ["service"],
)
RESTARTS_SUCCEEDED = Counter(
    "remediator_restarts_succeeded_total",
    "Total automatic service restarts verified healthy.",
    ["service"],
)
RESTARTS_FAILED = Counter(
    "remediator_restarts_failed_total",
    "Total automatic service restarts that failed health verification.",
    ["service"],
)
ESCALATIONS_TOTAL = Counter(
    "remediator_escalations_total",
    "Total times crash-loop guard stopped auto-restarts and escalated.",
    ["service"],
)
COOLDOWN_SKIPS = Counter(
    "remediator_cooldown_skips_total",
    "Total times a restart was held back until the cooldown ended.",
    ["service"],
)
LAST_RECOVERY_SECONDS = Gauge(
    "remediator_last_recovery_duration_seconds",
    "Restart-to-healthy seconds for the most recent successful restart (excludes detection time).",
    ["service"],
)
RECOVERY_DURATION = Histogram(
    "remediator_recovery_duration_seconds",
    "Distribution of restart-to-healthy durations (excludes detection time).",
    ["service"],
    buckets=(0.5, 1, 2, 5, 10, 20, 30),
)
BREAKER_OPEN = Gauge(
    "remediator_breaker_open",
    "1 while the crash-loop breaker is open and a human is needed, else 0.",
    ["service"],
)
# Export every series at 0 from startup, so the first increment is visible to rate()/increase().
for _metric in (
    RESTARTS_ATTEMPTED,
    RESTARTS_SUCCEEDED,
    RESTARTS_FAILED,
    ESCALATIONS_TOTAL,
    COOLDOWN_SKIPS,
    BREAKER_OPEN,
):
    _metric.labels(TARGET_SERVICE_NAME)

# ---------------------------------------------------------------------------
# In-memory Guard State (every read and write goes through _state_lock)
# ---------------------------------------------------------------------------
_state_lock = threading.RLock()
_guard_reset = threading.Event()  # wakes a worker that is waiting out a cooldown
_last_restart_time: float = 0.0
_restart_timestamps: deque[float] = deque()
_recent_incidents: deque[dict[str, Any]] = deque(maxlen=50)
_breaker_open: bool = False
_remediation_running: bool = False


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _incident_id(alert: dict[str, Any]) -> str:
    """Derive a stable ID so firing and resolved events share one incident.

    Alertmanager keeps fingerprint + startsAt constant for the life of an alert,
    so hashing them needs no stored state and survives a remediator restart.
    """
    starts_at = alert.get("startsAt")
    if not starts_at:
        return f"INC-{uuid.uuid4().hex[:8].upper()}"
    fingerprint = alert.get("fingerprint") or json.dumps(alert.get("labels", {}), sort_keys=True)
    digest = hashlib.sha256(f"{fingerprint}|{starts_at}".encode()).hexdigest()
    return f"INC-{digest[:8].upper()}"


def _firing_duration_s(alert: dict[str, Any]) -> float | None:
    try:
        started = dt.datetime.fromisoformat(alert["startsAt"])
        ended = dt.datetime.fromisoformat(alert["endsAt"])
        return round((ended - started).total_seconds(), 1)
    except (KeyError, TypeError, ValueError):
        return None


def _append_incident(record: dict[str, Any]) -> None:
    """Persist incident record to both JSONL (structured) and CSV (spreadsheet-friendly)."""
    with _state_lock:
        _recent_incidents.appendleft(record)

        with INCIDENTS_JSONL.open("a", encoding="utf-8") as jf:
            jf.write(json.dumps(record) + "\n")

        write_header = not INCIDENTS_CSV.exists() or INCIDENTS_CSV.stat().st_size == 0
        with INCIDENTS_CSV.open("a", newline="", encoding="utf-8") as cf:
            writer = csv.DictWriter(cf, fieldnames=CSV_FIELDS)
            if write_header:
                writer.writeheader()
            writer.writerow({field: record.get(field, "") for field in CSV_FIELDS})


def _record_event(
    alert: dict[str, Any],
    action: str,
    outcome: str,
    details: str,
    duration_s: float | str = "",
) -> dict[str, Any]:
    labels = alert.get("labels", {})
    with _state_lock:
        record = {
            "incident_id": _incident_id(alert),
            "timestamp": _utc_now_iso(),
            "alert_name": labels.get("alertname", "UnknownAlert"),
            "severity": labels.get("severity", "info"),
            "alert_status": alert.get("status", "unknown"),
            "action": action,
            "outcome": outcome,
            "attempt_in_window": len(_restart_timestamps),
            "recovery_duration_s": duration_s,
            "details": details,
        }
        _append_incident(record)
    logger.info("%s %s: %s", record["incident_id"], outcome, details)
    return record


def _prune_old_restarts(now: float) -> None:
    cutoff = now - WINDOW_SECONDS
    while _restart_timestamps and _restart_timestamps[0] < cutoff:
        _restart_timestamps.popleft()


def _close_breaker() -> None:
    """Re-arm auto-restart. Only called once the target is healthy, or on manual reset."""
    global _breaker_open
    with _state_lock:
        if _breaker_open:
            _breaker_open = False
            _restart_timestamps.clear()
            BREAKER_OPEN.labels(TARGET_SERVICE_NAME).set(0)


def _is_target_healthy() -> bool:
    try:
        resp = requests.get(TARGET_HEALTH_URL, timeout=2.5)
        return resp.status_code == 200
    except requests.RequestException:
        return False


def _wait_for_health(timeout_s: int = HEALTH_CHECK_TIMEOUT_S) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if _is_target_healthy():
            return True
        time.sleep(0.5)
    return False


def _restart_local_service() -> tuple[bool, str]:
    """Starts the target Python app process detached from this webhook server."""
    env = os.environ.copy()
    env.setdefault("APP_PORT", "5001")
    creation_flags = 0
    if sys.platform == "win32":
        creation_flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP

    # The child inherits its own copy of the handle, so the parent can close this one.
    with SAMPLE_APP_LOG_FILE.open("a", encoding="utf-8") as log_handle:
        proc = subprocess.Popen(
            [sys.executable, str(TARGET_SCRIPT)],
            cwd=str(REPO_ROOT),
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            env=env,
            creationflags=creation_flags,
        )
    PID_DIR.mkdir(parents=True, exist_ok=True)
    SAMPLE_APP_PID_FILE.write_text(str(proc.pid), encoding="utf-8")
    return True, f"Spawned local process PID={proc.pid}"


def _restart_docker_container() -> tuple[bool, str]:
    """Restarts a container via Docker Engine Unix socket (no docker CLI needed)."""
    import http.client
    import socket

    class _UnixSocketHTTPConnection(http.client.HTTPConnection):
        def connect(self) -> None:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(self.timeout)
            sock.connect(DOCKER_SOCKET_PATH)
            self.sock = sock

    conn = _UnixSocketHTTPConnection("localhost", timeout=30)
    try:
        conn.request("POST", f"/containers/{TARGET_CONTAINER}/restart")
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", errors="ignore")
    finally:
        conn.close()

    if resp.status in (204, 200):
        return True, f"Docker API restarted container '{TARGET_CONTAINER}'"
    return False, f"Docker API restart failed (HTTP {resp.status}): {body[:160]}"


def _perform_restart() -> tuple[bool, str]:
    if REMEDIATION_MODE == "docker":
        return _restart_docker_container()
    return _restart_local_service()


def _attempt_restart(alert: dict[str, Any], attempt_num: int) -> bool:
    """Runs one restart, verifies /health, and logs the outcome."""
    started_at = time.perf_counter()
    RESTARTS_ATTEMPTED.labels(TARGET_SERVICE_NAME).inc()
    logger.warning(
        "%s Triggering auto-restart (attempt %d/%d in %ds window, mode=%s)",
        _incident_id(alert),
        attempt_num,
        MAX_RESTARTS_IN_WINDOW,
        WINDOW_SECONDS,
        REMEDIATION_MODE,
    )

    try:
        restarted, restart_msg = _perform_restart()
        healthy = restarted and _wait_for_health()
    except Exception as exc:
        healthy = False
        restart_msg = f"Exception during restart: {exc}"

    duration_s = round(time.perf_counter() - started_at, 2)

    if healthy:
        RESTARTS_SUCCEEDED.labels(TARGET_SERVICE_NAME).inc()
        LAST_RECOVERY_SECONDS.labels(TARGET_SERVICE_NAME).set(duration_s)
        RECOVERY_DURATION.labels(TARGET_SERVICE_NAME).observe(duration_s)
        details = f"{restart_msg}. Verified /health returned HTTP 200 in {duration_s}s."
        _record_event(alert, "auto_restart", "RECOVERED", details, duration_s)
    else:
        RESTARTS_FAILED.labels(TARGET_SERVICE_NAME).inc()
        details = f"{restart_msg}. Service still unhealthy after {duration_s}s."
        _record_event(alert, "auto_restart", "FAILED", details, duration_s)
    return healthy


def _remediate(alert: dict[str, Any]) -> None:
    """Drives one outage to an end state: healthy again, or escalated to a human.

    Retries are owned here rather than left to Alertmanager's repeat_interval,
    which is too slow to ever reach the restart cap inside the window.
    """
    global _last_restart_time, _breaker_open

    while True:
        # Guard 1: already healthy? (recovered before the webhook, or during a cooldown)
        if _is_target_healthy():
            _close_breaker()
            _record_event(
                alert,
                "skip_already_healthy",
                "SKIPPED",
                "Health endpoint responded HTTP 200; restart not needed.",
                0.0,
            )
            return

        with _state_lock:
            now = time.time()
            _prune_old_restarts(now)

            # Guard 2: crash-loop breaker. Stays open until the service is healthy again.
            if _breaker_open:
                _record_event(
                    alert,
                    "skip_breaker_open",
                    "ESCALATED",
                    "Breaker still open; waiting for human intervention.",
                )
                return
            if len(_restart_timestamps) >= MAX_RESTARTS_IN_WINDOW:
                _breaker_open = True
                BREAKER_OPEN.labels(TARGET_SERVICE_NAME).set(1)
                ESCALATIONS_TOTAL.labels(TARGET_SERVICE_NAME).inc()
                details = (
                    f"Crash-loop guard tripped: {MAX_RESTARTS_IN_WINDOW} restarts "
                    f"within {WINDOW_SECONDS}s. Stopping auto-restart; human investigation required."
                )
                logger.critical("%s ESCALATED", _incident_id(alert))
                _record_event(alert, "escalate_human", "ESCALATED", details)
                return

            # Guard 3: cooldown spaces restarts out. The alert is delayed, never dropped.
            cooldown_left = _last_restart_time + COOLDOWN_SECONDS - now if _last_restart_time else 0.0
            if cooldown_left > 0:
                COOLDOWN_SKIPS.labels(TARGET_SERVICE_NAME).inc()
                _guard_reset.clear()
                _record_event(
                    alert,
                    "wait_cooldown",
                    "COOLDOWN",
                    f"Restart held back; re-checking in {cooldown_left:.1f}s when cooldown ends.",
                )
            else:
                _last_restart_time = now
                _restart_timestamps.append(now)
                attempt_num = len(_restart_timestamps)

        if cooldown_left > 0:
            _guard_reset.wait(cooldown_left)
        elif _attempt_restart(alert, attempt_num):
            return


def _run_remediation(alert: dict[str, Any]) -> None:
    global _remediation_running
    try:
        _remediate(alert)
    except Exception:
        logger.exception("%s Remediation worker crashed", _incident_id(alert))
    finally:
        with _state_lock:
            _remediation_running = False


def _start_remediation(alert: dict[str, Any]) -> bool:
    """Starts the worker unless one is already handling the outage."""
    global _remediation_running
    with _state_lock:
        if _remediation_running:
            return False
        _remediation_running = True
    threading.Thread(target=_run_remediation, args=(alert,), daemon=True).start()
    return True


def _handle_single_alert(alert: dict[str, Any]) -> dict[str, Any]:
    labels = alert.get("labels", {})
    annotations = alert.get("annotations", {})
    alert_name = labels.get("alertname", "UnknownAlert")
    severity = labels.get("severity", "info")
    status = alert.get("status", "unknown")

    ALERTS_RECEIVED.labels(alert_name, severity, status).inc()
    logger.info("Alert received: %s | severity=%s | status=%s", alert_name, severity, status)

    # Resolved notification: close the incident opened by the matching firing event.
    if status == "resolved":
        if alert_name in AUTO_RESTART_ALERTS:
            if _is_target_healthy():
                _close_breaker()
            details = f"{TARGET_DISPLAY_NAME} recovered"
        else:
            details = f"{alert_name} cleared"
        duration = _firing_duration_s(alert)
        if duration is not None:
            details += f"; alert was firing for {duration}s"
        return _record_event(alert, "log_resolved", "CLOSED", f"{details}.")

    # Non-restartable warning alerts are logged only (never blindly restart slow apps).
    if alert_name not in AUTO_RESTART_ALERTS:
        return _record_event(
            alert,
            "log_only",
            "NOTIFIED",
            annotations.get("summary", "Logged without auto-restart."),
        )

    # Critical down alert: hand off so Alertmanager gets its reply well inside its timeout.
    started = _start_remediation(alert)
    return {
        "incident_id": _incident_id(alert),
        "alert_name": alert_name,
        "alert_status": status,
        "outcome": "ACCEPTED" if started else "IN_PROGRESS",
    }


# ---------------------------------------------------------------------------
# HTTP Routes
# ---------------------------------------------------------------------------
@app.route("/health", methods=["GET"])
def health():
    with _state_lock:
        escalated = _breaker_open
    return jsonify(
        {
            "status": "healthy",
            "service": "auto-remediator",
            "mode": REMEDIATION_MODE,
            "target_health_url": TARGET_HEALTH_URL,
            "escalated": escalated,
        }
    )


@app.route("/status", methods=["GET"])
def status():
    now = time.time()
    with _state_lock:
        _prune_old_restarts(now)
        attempts = len(_restart_timestamps)
        cooldown_remaining = max(0.0, round(COOLDOWN_SECONDS - (now - _last_restart_time), 1)) if _last_restart_time else 0.0
        escalated = _breaker_open
        running = _remediation_running
    return jsonify(
        {
            "service": TARGET_SERVICE_NAME,
            "mode": REMEDIATION_MODE,
            "target_healthy": _is_target_healthy(),
            "remediation_running": running,
            "restarts_in_window": attempts,
            "max_restarts_in_window": MAX_RESTARTS_IN_WINDOW,
            "window_seconds": WINDOW_SECONDS,
            "cooldown_seconds": COOLDOWN_SECONDS,
            "cooldown_remaining_s": cooldown_remaining,
            "escalated": escalated,
            "incident_log_jsonl": str(INCIDENTS_JSONL),
            "incident_log_csv": str(INCIDENTS_CSV),
        }
    )


@app.route("/incidents", methods=["GET"])
def incidents():
    with _state_lock:
        items = list(_recent_incidents)
    return jsonify({"count": len(items), "incidents": items})


@app.route("/webhook/alert", methods=["POST"])
def webhook_alert():
    payload = request.get_json(silent=True) or {}
    alerts = payload.get("alerts", [])
    if not alerts:
        return jsonify({"status": "ignored", "reason": "no alerts in payload"}), 400

    results = [_handle_single_alert(alert) for alert in alerts]
    return jsonify({"status": "processed", "results": results}), 200


@app.route("/simulate-reset", methods=["POST"])
def simulate_reset():
    """Resets cooldown and escalation breaker for clean re-runs during demos."""
    global _last_restart_time
    if not ENABLE_FAULT_HOOKS:
        abort(404)
    with _state_lock:
        _last_restart_time = 0.0
        _restart_timestamps.clear()
        _close_breaker()
        _guard_reset.set()
    logger.info("Guard state reset via /simulate-reset")
    return jsonify({"status": "reset_complete"})


@app.route("/metrics", methods=["GET"])
def metrics():
    return generate_latest(), 200, {"Content-Type": CONTENT_TYPE_LATEST}


if __name__ == "__main__":
    logger.info(
        "Starting Auto-Remediator on %s:%d (mode=%s, target=%s, cooldown=%ds, max=%d/%ds)",
        HOST,
        PORT,
        REMEDIATION_MODE,
        TARGET_HEALTH_URL,
        COOLDOWN_SECONDS,
        MAX_RESTARTS_IN_WINDOW,
        WINDOW_SECONDS,
    )
    app.run(host=HOST, port=PORT, threaded=True)
