# Cloud Ops Monitoring & Auto-Remediation

[![CI](https://github.com/Gowtham-071/cloud-ops-monitoring/actions/workflows/ci.yml/badge.svg)](https://github.com/Gowtham-071/cloud-ops-monitoring/actions/workflows/ci.yml)

A self-healing monitoring lab built with **Python (Flask, `psutil`, `prometheus-client`)**, **Prometheus**, **Alertmanager** and **Grafana**. When a service stops, the lab detects it, restarts it, checks that it is healthy, and logs the incident. If restarts keep failing, it stops trying and escalates.

**How it runs:** either as native Windows processes or fully in Docker Compose. The video and screenshots below show the **native Windows** mode, which is why the logs mention a local process PID. In Docker mode the webhook restarts the container through the Docker API instead.

---

## Demo Video
How it works, then a live crash and recovery (60 seconds, with sound and captions). The recovery plays at 2× speed.

https://github.com/user-attachments/assets/0b6be7be-7856-473a-adfb-ad41b503f06b

---

## Architecture

![Architecture Diagram](docs/architecture.png)

### End-to-End Flow
1. **Metrics:** `sample_app` (`:5001`) serves `/work` and exposes request, latency, error, CPU and memory metrics at `/metrics`.
2. **Detection:** Prometheus (`:9090`) scrapes every `5s`. When the app is down, `up{job="sample_app"}` becomes `0`, and `SampleAppDown` fires after `10s` of failed scrapes.
3. **Routing:** Alertmanager (`:9093`) groups alerts for `5s`, inhibits error-rate and latency warnings while the app is down, and POSTs to `/webhook/alert`.
4. **Remediation:** the webhook (`:5002`) replies immediately, and a background worker applies three guards:
   - **Already healthy?** `GET /health` returns `200`: do nothing (`SKIPPED`).
   - **Crash loop?** `3` restarts within `300s`: stop, open the breaker and escalate (`ESCALATED`). It stays open until the service is healthy again.
   - **Cooldown?** Last restart was under `30s` ago: wait for the rest of the cooldown, then check again (`COOLDOWN`).
5. **Restart and verify:** restart the app, poll `/health` for up to `15s`, and retry through the same guards if it is still down.
6. **Audit:** every step goes to `logs/incidents.jsonl` and `logs/incidents.csv`. An outage keeps one incident ID from `firing` to `resolved`, derived from Alertmanager's `fingerprint` + `startsAt`.

Warning alerts are only logged. They never trigger a restart.

---

## How Long Is an Outage?

| Phase | Typical time | Why |
| :--- | :--- | :--- |
| Detection (crash → webhook) | ~16–26s | `5s` scrape + `10s` alert `for` + `5s` grouping |
| Restart (webhook → `/health` 200) | ~1.5–3s | Process start and health polling |
| **Total downtime** | **~18–29s** | Measured over several native Windows runs |

`recovery_duration_s` in the logs, and "Last Restart Time" in Grafana, cover **only the restart phase**. The "Downtime" panel includes detection. Detection dominates on purpose: a shorter `for` recovers faster but reacts to brief blips.

---

## Live Screenshots

| Healthy | Down | Recovered |
| :---: | :---: | :---: |
| ![Grafana up](docs/screenshots/01_grafana_up.png) | ![Grafana down](docs/screenshots/02_grafana_down.png) | ![Grafana recovered](docs/screenshots/06_grafana_recovered.png) |

| Prometheus targets | `SampleAppDown` alert |
| :---: | :---: |
| ![Prometheus targets](docs/screenshots/04_prometheus_targets.png) | ![Prometheus alerts](docs/screenshots/03_prometheus_alerts.png) |

**Inhibition:** the error-rate and latency warnings are inhibited while `SampleAppDown` is active. These alerts were raised by the real Prometheus rules.

![Alertmanager inhibition](docs/screenshots/05_alertmanager_inhibit.png)

**Crash-loop escalation:** after three restarts, the fourth crash opens the breaker and the app stays down for a human to fix.

![Grafana escalation](docs/screenshots/08_grafana_escalated.png)

### Sample incident log
Real rows from `logs/incidents.jsonl`. Both events belong to the same incident:

```jsonl
{"incident_id": "INC-54686849", "timestamp": "2026-12-25T07:21:52.614806+00:00", "alert_name": "SampleAppDown", "severity": "critical", "alert_status": "firing", "action": "auto_restart", "outcome": "RECOVERED", "attempt_in_window": 1, "recovery_duration_s": 2.07, "details": "Spawned local process PID=10484. Verified /health returned HTTP 200 in 2.07s."}
{"incident_id": "INC-54686849", "timestamp": "2026-12-25T07:22:03.551086+00:00", "alert_name": "SampleAppDown", "severity": "critical", "alert_status": "resolved", "action": "log_resolved", "outcome": "CLOSED", "attempt_in_window": 1, "recovery_duration_s": "", "details": "Sample Order API recovered; alert was firing for 10.0s."}
```

---

## Tests

| Layer | What it covers | Command |
| :--- | :--- | :--- |
| Unit (`pytest`) | Guards, retries, escalation, incident IDs, webhook response, container layout, fault hooks off by default | `pytest` |
| Alert rules (`promtool`) | Alert timing, `job` label needed for inhibition, escalation alert | `promtool test rules tests/alert_rules_test.yml` |
| End to end | Crashes the running app and checks heal, inhibition and escalation through the real pipeline | `python scripts/e2e_check.py` |

CI runs all three, plus `ruff`, on every push. Its end-to-end job uses the Docker Compose stack.

### Bugs found by testing
- **Deadlock:** guard branches logged an incident while already holding a non-reentrant `threading.Lock()`. Fixed with `RLock()`.
- **Endless retries:** retries relied on Alertmanager's repeat interval, about every `150s`, so three restarts never fell inside the `300s` window and a permanently broken app never escalated. The worker now owns its retries.
- **Inhibition never matched:** `sum(...)` in the warning rules dropped the `job` label that `inhibit_rules` compares. Hand-made test alerts had hidden this; the end-to-end test now uses alerts from the real rules.
- **Missed first escalation:** a counter that first appears at `1` shows no `increase()`. The alert now follows a `remediator_breaker_open` gauge.
- **Webhook timeout:** a failing health check outlasted Alertmanager's notification timeout and caused duplicate deliveries. The webhook now replies at once.

---

## Quick Start

### Option A: Native Windows (no Docker)
1. Create a virtual environment and install dependencies:
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```
2. Download the Windows builds of [Prometheus](https://prometheus.io/download/#prometheus), [Alertmanager](https://prometheus.io/download/#alertmanager) and [Grafana](https://grafana.com/grafana/download?platform=windows), and extract them into `.runtime/` (git-ignored). Tested with Prometheus `3.17.0`, Alertmanager `0.35.1` and Grafana `13.4.1`.
3. Start all five services:
   ```powershell
   .\scripts\start_lab.ps1
   ```
4. Crash the app and watch it recover:
   ```powershell
   .\scripts\demo_crash.ps1
   ```
5. *(Optional)* Generate traffic for the Grafana charts:
   ```powershell
   .\.venv\Scripts\python.exe .\scripts\generate_traffic.py --rps 2 --seconds 60
   ```
6. Stop everything:
   ```powershell
   .\scripts\stop_lab.ps1
   ```

### Option B: Docker Compose
```bash
docker compose up -d --build
```
`sample_app` sets `restart: "no"` on purpose, so that this pipeline performs the restart rather than Docker.

---

## Endpoints

| Service | URL | Purpose |
| :--- | :--- | :--- |
| Sample Order API | `http://127.0.0.1:5001/health` | Health, `/work`, `/metrics` |
| Auto-Remediator | `http://127.0.0.1:5002/status` | Guard state, `/incidents`, `/metrics`, `/webhook/alert` |
| Prometheus | `http://127.0.0.1:9090/alerts` | Targets, queries, alert state |
| Alertmanager | `http://127.0.0.1:9093` | Alert groups, inhibition, silences |
| Grafana | `http://127.0.0.1:3000` | Provisioned dashboard (`admin` / `admin`) |

All ports are published on `127.0.0.1` only.

**Fault hooks (lab only).** These exist for chaos testing. They accept `POST` only and return `404` unless `ENABLE_FAULT_HOOKS=true`, which the lab scripts and Compose file set:
- `/simulate-crash` (`:5001`): exits the process
- `/simulate-error?seconds=45` (`:5001`): `/work` returns HTTP `500`
- `/simulate-latency?seconds=45` (`:5001`): `/work` takes 650–1100 ms
- `/simulate-reset` (`:5002`): clears the cooldown and breaker

---

## Repository Structure
```text
cloud-ops-monitoring/
├── .github/workflows/ci.yml   # Lint, unit, rule and Docker end-to-end tests
├── config/                    # Prometheus, Alertmanager and Grafana (native + Docker)
├── docs/                      # Architecture diagram, demo video, screenshots
├── scripts/                   # Start, stop, crash demo, traffic, end-to-end check
├── services/
│   ├── remediator/            # Webhook, guards, incident log, self-metrics
│   └── sample_app/            # Monitored Flask service with fault hooks
├── tests/                     # pytest and promtool tests
├── docker-compose.yml
├── requirements.txt
└── requirements-dev.txt
```

## Known Limits
- **Escalation reaches nobody yet.** It is logged and raises `RemediationEscalated`, but Slack, email or PagerDuty is not connected.
- **Native mode starts a new process but does not kill a hung one.** It handles a stopped service; Docker mode restarts the container either way.
- **Guard state is in memory**, so restarting the remediator clears it. Redis or SQLite would persist it.
- **The webhook has no authentication.** Production needs a token or HMAC check.
- **Docker mode mounts the Docker socket**, which is close to root access. Use a restricted socket proxy in production.
- **Flask's development server** is used. Production needs Gunicorn or Waitress, plus log rotation.

## License
[MIT](LICENSE)
