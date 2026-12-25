"""Sample business web service exposing Prometheus metrics and demo fault hooks.

Designed for the Monitoring & Auto-Remediation Lab:
- Serves normal endpoints (/, /health, /work)
- Exposes Prometheus metrics at /metrics (scraped every 5s)
- Provides POST /simulate-error, /simulate-latency and /simulate-crash when
  ENABLE_FAULT_HOOKS=true (lab only)
"""

from __future__ import annotations

import logging
import os
import random
import threading
import time

import psutil
from flask import Flask, abort, jsonify, request
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

# ---------------------------------------------------------------------------
# Configuration (overridable via environment variables)
# ---------------------------------------------------------------------------
APP_NAME = os.getenv("APP_NAME", "sample-order-api")
APP_PORT = int(os.getenv("APP_PORT", "5001"))
APP_HOST = os.getenv("APP_HOST", "127.0.0.1")
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
# Lab-only chaos endpoints. Off unless explicitly enabled, so a real deployment never exposes them.
ENABLE_FAULT_HOOKS = os.getenv("ENABLE_FAULT_HOOKS", "false").lower() == "true"

logging.basicConfig(
    level=LOG_LEVEL,
    format="%(asctime)s [%(levelname)s] sample_app: %(message)s",
)
logger = logging.getLogger(__name__)

app = Flask(__name__)

# ---------------------------------------------------------------------------
# Prometheus Metrics
# ---------------------------------------------------------------------------
REQUEST_COUNT = Counter(
    "app_requests_total",
    "Total HTTP requests handled by the sample service.",
    ["method", "endpoint", "status"],
)
ERROR_COUNT = Counter(
    "app_errors_total",
    "Total HTTP 5xx server errors returned by the sample service.",
    ["endpoint"],
)
REQUEST_LATENCY = Histogram(
    "app_request_duration_seconds",
    "HTTP request processing time in seconds.",
    ["endpoint"],
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5),
)
CPU_USAGE = Gauge(
    "app_cpu_percent",
    "Process CPU usage percentage sampled via psutil.",
)
MEMORY_USAGE = Gauge(
    "app_memory_percent",
    "Host memory usage percentage sampled via psutil.",
)
APP_START_TIME = Gauge(
    "app_start_time_seconds",
    "Unix timestamp when this service process started.",
)
APP_START_TIME.set(time.time())

_process = psutil.Process(os.getpid())
_fault_lock = threading.Lock()
_error_mode_until = 0.0
_latency_mode_until = 0.0


def _refresh_system_metrics() -> None:
    """Update CPU and memory gauges immediately before Prometheus scrapes."""
    try:
        CPU_USAGE.set(_process.cpu_percent(interval=None))
        MEMORY_USAGE.set(psutil.virtual_memory().percent)
    except Exception as exc:  # pragma: no cover - defensive guard
        logger.warning("Failed to refresh psutil metrics: %s", exc)


@app.before_request
def _before_request() -> None:
    if request.path.startswith("/simulate-") and not ENABLE_FAULT_HOOKS:
        abort(404)
    request._start_time = time.perf_counter()  # type: ignore[attr-defined]


@app.after_request
def _after_request(response):
    endpoint = request.path
    if endpoint != "/metrics":
        elapsed = max(0.0, time.perf_counter() - getattr(request, "_start_time", time.perf_counter()))
        REQUEST_COUNT.labels(request.method, endpoint, str(response.status_code)).inc()
        REQUEST_LATENCY.labels(endpoint).observe(elapsed)
        if response.status_code >= 500:
            ERROR_COUNT.labels(endpoint).inc()
    return response


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
@app.route("/", methods=["GET"])
def index():
    return jsonify(
        {
            "service": APP_NAME,
            "pid": os.getpid(),
            "status": "running",
            "endpoints": ["/health", "/work", "/metrics", "/simulate-error", "/simulate-latency", "/simulate-crash"],
        }
    )


@app.route("/health", methods=["GET"])
def health():
    return jsonify(
        {
            "status": "healthy",
            "service": APP_NAME,
            "pid": os.getpid(),
            "timestamp": time.time(),
        }
    )


@app.route("/work", methods=["GET"])
def work():
    """Simulates a normal business API call with optional injected faults."""
    now = time.time()
    with _fault_lock:
        inject_error = now < _error_mode_until
        inject_latency = now < _latency_mode_until

    if inject_latency:
        time.sleep(random.uniform(0.65, 1.1))
    else:
        time.sleep(random.uniform(0.02, 0.08))

    if inject_error:
        logger.error("Injected 500 error returned by /work")
        return jsonify({"status": "error", "detail": "simulated downstream failure"}), 500

    return jsonify(
        {
            "status": "ok",
            "order_id": random.randint(10000, 99999),
            "message": "processed successfully",
        }
    )


@app.route("/metrics", methods=["GET"])
def metrics():
    _refresh_system_metrics()
    return generate_latest(), 200, {"Content-Type": CONTENT_TYPE_LATEST}


@app.route("/simulate-error", methods=["POST"])
def simulate_error():
    """Makes /work return HTTP 500 for N seconds (default: 45s)."""
    duration = int(request.args.get("seconds", "45"))
    duration = max(5, min(duration, 300))
    with _fault_lock:
        global _error_mode_until
        _error_mode_until = time.time() + duration
    logger.warning("Error simulation enabled for %ds", duration)
    return jsonify({"status": "error_mode_enabled", "duration_seconds": duration})


@app.route("/simulate-latency", methods=["POST"])
def simulate_latency():
    """Makes /work respond slowly (>650ms) for N seconds (default: 45s)."""
    duration = int(request.args.get("seconds", "45"))
    duration = max(5, min(duration, 300))
    with _fault_lock:
        global _latency_mode_until
        _latency_mode_until = time.time() + duration
    logger.warning("Latency simulation enabled for %ds", duration)
    return jsonify({"status": "latency_mode_enabled", "duration_seconds": duration})


@app.route("/simulate-crash", methods=["POST"])
def simulate_crash():
    """Terminates the process shortly after sending the HTTP response."""
    logger.critical("Simulated crash requested! Exiting process PID=%d", os.getpid())

    def _exit_soon() -> None:
        time.sleep(0.35)
        os._exit(1)

    threading.Thread(target=_exit_soon, daemon=True).start()
    return jsonify({"status": "crashing", "pid": os.getpid()}), 200


if __name__ == "__main__":
    logger.info("Starting %s on %s:%d (PID=%d)", APP_NAME, APP_HOST, APP_PORT, os.getpid())
    app.run(host=APP_HOST, port=APP_PORT, threaded=True)
