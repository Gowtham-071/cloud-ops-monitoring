"""Auto-Remediation Webhook Service for Prometheus Alertmanager.

Receives Alertmanager JSON webhooks on POST /webhook/alert, applies SRE
safety guards (cooldown + crash-loop retry cap), restarts the target
service when appropriate, verifies recovery via /health, logs every
incident to JSONL + CSV, and exposes self-observability metrics at /metrics.

Supports two restart backends via REMEDIATION_MODE:
- "local"  (default on Windows no-Docker lab): launches/monitors the Python process
- "docker" (used inside docker-compose): restarts the target container via Docker API
"""

from __future__ import annotations

import csv
import datetime as dt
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
from flask import Flask, jsonify, request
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
REPO_ROOT = Path(__file__).resolve().parents[2]
PORT = int(os.getenv("REMEDIATOR_PORT", "5002"))
HOST = os.getenv("REMEDIATOR_HOST", "0.0.0.0")
REMEDIATION_MODE = os.getenv("REMEDIATION_MODE", "local").lower()

TARGET_SERVICE_NAME = os.getenv("TARGET_SERVICE_NAME", "sample_app")
TARGET_HEALTH_URL = os.getenv("TARGET_HEALTH_URL", "http://127.0.0.1:5001/health")
TARGET_SCRIPT = Path(os.getenv("TARGET_SCRIPT", str(REPO_ROOT / "services" / "sample_app" / "app.py")))
TARGET_CONTAINER = os.getenv("TARGET_CONTAINER", "sample_app")
DOCKER_SOCKET_PATH = os.getenv("DOCKER_SOCKET_PATH", "/var/run/docker.sock")

# Safety guards to prevent infinite restart loops and alert storms
COOLDOWN_SECONDS = int(os.getenv("COOLDOWN_SECONDS", "30"))
MAX_RESTARTS_IN_WINDOW = int(os.getenv("MAX_RESTARTS_IN_WINDOW", "3"))
WINDOW_SECONDS = int(os.getenv("WINDOW_SECONDS", "300"))
HEALTH_CHECK_TIMEOUT_S = int(os.getenv("HEALTH_CHECK_TIMEOUT_S", "15"))

# Alerts that are allowed to trigger an automatic restart
AUTO_RESTART_ALERTS = {"SampleAppDown"}

LOG_DIR = Path(os.getenv("LOG_DIR", str(REPO_ROOT / "logs")))
LOG_DIR.mkdir(parents=True, exist_ok=True)
PID_DIR = REPO_ROOT / ".pids"
PID_DIR.mkdir(parents=True, exist_ok=True)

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
    "Total restart triggers ignored because service was inside cooldown window.",
    ["service"],
)
LAST_RECOVERY_SECONDS = Gauge(
    "remediator_last_recovery_duration_seconds",
    "Elapsed seconds for the most recent successful auto-recovery.",
    ["service"],
)
RECOVERY_DURATION = Histogram(
    "remediator_recovery_duration_seconds",
    "Distribution of auto-recovery durations (MTTR).",
    ["service"],
    buckets=(0.5, 1, 2, 5, 10, 20, 30),
)

# ---------------------------------------------------------------------------
# In-memory Guard State (protected by a lock for concurrent webhook POSTs)
# ---------------------------------------------------------------------------
_state_lock = threading.RLock()
_last_restart_time: float = 0.0
_restart_timestamps: deque[float] = deque()
_recent_incidents: deque[dict[str, Any]] = deque(maxlen=50)
_escalated: bool = False


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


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


def _prune_old_restarts(now: float) -> None:
    cutoff = now - WINDOW_SECONDS
    while _restart_timestamps and _restart_timestamps[0] < cutoff:
        _restart_timestamps.popleft()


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
    log_handle = SAMPLE_APP_LOG_FILE.open("a", encoding="utf-8")
    env = os.environ.copy()
    env.setdefault("APP_PORT", "5001")
    creation_flags = 0
    if sys.platform == "win32":
        creation_flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP

    proc = subprocess.Popen(
        [sys.executable, str(TARGET_SCRIPT)],
        cwd=str(REPO_ROOT),
        stdout=log_handle,
        stderr=subprocess.STDOUT,
        env=env,
        creationflags=creation_flags,
    )
    SAMPLE_APP_PID_FILE.write_text(str(proc.pid), encoding="utf-8")
    return True, f"Spawned local process PID={proc.pid}"


def _restart_docker_container() -> tuple[bool, str]:
    """Restarts a container via Docker Engine Unix socket (no docker CLI needed)."""
    import http.client
    import socket

    class _UnixSocketHTTPConnection(http.client.HTTPConnection):
        def connect(self) -> None:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.connect(DOCKER_SOCKET_PATH)
            self.sock = sock

    conn = _UnixSocketHTTPConnection("localhost")
    conn.request("POST", f"/containers/{TARGET_CONTAINER}/restart")
    resp = conn.getresponse()
    body = resp.read().decode("utf-8", errors="ignore")
    conn.close()

    if resp.status in (204, 200):
        return True, f"Docker API restarted container '{TARGET_CONTAINER}'"
    return False, f"Docker API restart failed (HTTP {resp.status}): {body[:160]}"


def _perform_restart() -> tuple[bool, str]:
    if REMEDIATION_MODE == "docker":
        return _restart_docker_container()
    return _restart_local_service()


def _handle_single_alert(alert: dict[str, Any]) -> dict[str, Any]:
    global _last_restart_time, _escalated

    labels = alert.get("labels", {})
    annotations = alert.get("annotations", {})
    alert_name = labels.get("alertname", "UnknownAlert")
    severity = labels.get("severity", "info")
    status = alert.get("status", "unknown")
    incident_id = f"INC-{uuid.uuid4().hex[:8].upper()}"

    ALERTS_RECEIVED.labels(alert_name, severity, status).inc()
    logger.info("Alert received: %s | severity=%s | status=%s", alert_name, severity, status)

    # Resolved notification: record recovery closure and return.
    if status == "resolved":
        record = {
            "incident_id": incident_id,
            "timestamp": _utc_now_iso(),
            "alert_name": alert_name,
            "severity": severity,
            "alert_status": status,
            "action": "log_resolved",
            "outcome": "CLOSED",
            "attempt_in_window": len(_restart_timestamps),
            "recovery_duration_s": "",
            "details": annotations.get("summary", "Alert condition cleared."),
        }
        _append_incident(record)
        return record

    # Non-restartable warning alerts are logged only (never blindly restart slow apps).
    if alert_name not in AUTO_RESTART_ALERTS:
        record = {
            "incident_id": incident_id,
            "timestamp": _utc_now_iso(),
            "alert_name": alert_name,
            "severity": severity,
            "alert_status": status,
            "action": "log_only",
            "outcome": "NOTIFIED",
            "attempt_in_window": len(_restart_timestamps),
            "recovery_duration_s": "",
            "details": annotations.get("summary", "Logged without auto-restart."),
        }
        _append_incident(record)
        return record

    # Critical down alert -> evaluate safety guards before restarting.
    now = time.time()
    with _state_lock:
        _prune_old_restarts(now)

        # Guard 1: already healthy? (race condition where app recovered just before webhook)
        if _is_target_healthy():
            record = {
                "incident_id": incident_id,
                "timestamp": _utc_now_iso(),
                "alert_name": alert_name,
                "severity": severity,
                "alert_status": status,
                "action": "skip_already_healthy",
                "outcome": "SKIPPED",
                "attempt_in_window": len(_restart_timestamps),
                "recovery_duration_s": 0.0,
                "details": "Health endpoint responded HTTP 200; restart not needed.",
            }
            _append_incident(record)
            return record

        # Guard 2: cooldown window prevents duplicate restarts during startup.
        elapsed_since_last = now - _last_restart_time
        if _last_restart_time > 0 and elapsed_since_last < COOLDOWN_SECONDS:
            COOLDOWN_SKIPS.labels(TARGET_SERVICE_NAME).inc()
            remaining = round(COOLDOWN_SECONDS - elapsed_since_last, 1)
            record = {
                "incident_id": incident_id,
                "timestamp": _utc_now_iso(),
                "alert_name": alert_name,
                "severity": severity,
                "alert_status": status,
                "action": "skip_cooldown",
                "outcome": "COOLDOWN",
                "attempt_in_window": len(_restart_timestamps),
                "recovery_duration_s": "",
                "details": f"Suppressed duplicate restart ({remaining}s remaining in cooldown).",
            }
            _append_incident(record)
            return record

        # Guard 3: crash-loop breaker stops infinite restart loops and escalates.
        if len(_restart_timestamps) >= MAX_RESTARTS_IN_WINDOW:
            _escalated = True
            ESCALATIONS_TOTAL.labels(TARGET_SERVICE_NAME).inc()
            record = {
                "incident_id": incident_id,
                "timestamp": _utc_now_iso(),
                "alert_name": alert_name,
                "severity": severity,
                "alert_status": status,
                "action": "escalate_human",
                "outcome": "ESCALATED",
                "attempt_in_window": len(_restart_timestamps),
                "recovery_duration_s": "",
                "details": (
                    f"Crash-loop guard tripped: {MAX_RESTARTS_IN_WINDOW} restarts "
                    f"within {WINDOW_SECONDS}s. Stopping auto-restart; human investigation required."
                ),
            }
            logger.critical("%s ESCALATED: %s", incident_id, record["details"])
            _append_incident(record)
            return record

        # Guards passed: reserve restart slot.
        _last_restart_time = now
        _restart_timestamps.append(now)
        attempt_num = len(_restart_timestamps)

    # Execute restart & verify health outside the lock so /metrics stays responsive.
    started_at = time.perf_counter()
    RESTARTS_ATTEMPTED.labels(TARGET_SERVICE_NAME).inc()
    logger.warning(
        "%s Triggering auto-restart (attempt %d/%d in %ds window, mode=%s)",
        incident_id,
        attempt_num,
        MAX_RESTARTS_IN_WINDOW,
        WINDOW_SECONDS,
        REMEDIATION_MODE,
    )

    try:
        restarted, restart_msg = _perform_restart()
        healthy = restarted and _wait_for_health()
    except Exception as exc:
        restarted = False
        healthy = False
        restart_msg = f"Exception during restart: {exc}"

    duration_s = round(time.perf_counter() - started_at, 2)

    if healthy:
        RESTARTS_SUCCEEDED.labels(TARGET_SERVICE_NAME).inc()
        LAST_RECOVERY_SECONDS.labels(TARGET_SERVICE_NAME).set(duration_s)
        RECOVERY_DURATION.labels(TARGET_SERVICE_NAME).observe(duration_s)
        outcome = "RECOVERED"
        details = f"{restart_msg}. Verified /health returned HTTP 200 in {duration_s}s."
        logger.info("%s %s", incident_id, details)
    else:
        RESTARTS_FAILED.labels(TARGET_SERVICE_NAME).inc()
        outcome = "FAILED"
        details = f"{restart_msg}. Service failed health check after {HEALTH_CHECK_TIMEOUT_S}s."
        logger.error("%s %s", incident_id, details)

    record = {
        "incident_id": incident_id,
        "timestamp": _utc_now_iso(),
        "alert_name": alert_name,
        "severity": severity,
        "alert_status": status,
        "action": "auto_restart",
        "outcome": outcome,
        "attempt_in_window": attempt_num,
        "recovery_duration_s": duration_s,
        "details": details,
    }
    _append_incident(record)
    return record


# ---------------------------------------------------------------------------
# HTTP Routes
# ---------------------------------------------------------------------------
@app.route("/health", methods=["GET"])
def health():
    return jsonify(
        {
            "status": "healthy",
            "service": "auto-remediator",
            "mode": REMEDIATION_MODE,
            "target_health_url": TARGET_HEALTH_URL,
            "escalated": _escalated,
        }
    )


@app.route("/status", methods=["GET"])
def status():
    now = time.time()
    with _state_lock:
        _prune_old_restarts(now)
        attempts = len(_restart_timestamps)
        cooldown_remaining = max(0.0, round(COOLDOWN_SECONDS - (now - _last_restart_time), 1)) if _last_restart_time else 0.0
    return jsonify(
        {
            "service": TARGET_SERVICE_NAME,
            "mode": REMEDIATION_MODE,
            "target_healthy": _is_target_healthy(),
            "restarts_in_window": attempts,
            "max_restarts_in_window": MAX_RESTARTS_IN_WINDOW,
            "window_seconds": WINDOW_SECONDS,
            "cooldown_seconds": COOLDOWN_SECONDS,
            "cooldown_remaining_s": cooldown_remaining,
            "escalated": _escalated,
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
    global _last_restart_time, _escalated
    with _state_lock:
        _last_restart_time = 0.0
        _restart_timestamps.clear()
        _escalated = False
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
