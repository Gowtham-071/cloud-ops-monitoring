# Cloud Ops Monitoring & Auto-Remediation

Self-healing observability and incident-response lab built with **Python (Flask, `psutil`, `prometheus-client`)**, **Prometheus**, **Alertmanager**, and **Grafana**—packaged with both a **native Windows runner** and a **portable `docker-compose.yml` stack**.

Instead of stopping at red dashboards, this project closes the operations loop: **detect → deduplicate/inhibit → guard-check → restart → verify `/health` → log MTTR → escalate on crash loops**.

---

## Demo Video
[Watch the full 55s end-to-end demo (`docs/demo.mp4`)](docs/demo.mp4) — covers the animated architecture flow followed by a real live split-screen Grafana recording (`UP` → crash → red `DOWN` → auto-restart → `UP` with `MTTR: 1.53s` and `CLOSED` logs).

---

## Architecture

![Architecture Diagram](docs/architecture.png)

### End-to-End Flow
1. **Traffic & Metrics:** `sample_app` (`:5001`) handles API calls (`/work`) and exposes custom HTTP, latency, error, CPU, and memory metrics at `/metrics`.
2. **Pull Monitoring:** **Prometheus** (`:9090`) scrapes both `sample_app` and `auto_remediator` every `5s`. If `sample_app` crashes, the failed scrape automatically sets `up{job="sample_app"} == 0`.
3. **Alert Evaluation:** `SampleAppDown` fires after `up == 0` **for `10s`** (avoids false alarms from brief blips). Warning rules (`SampleAppHighErrorRate`, `SampleAppHighLatency`) are log-only—never triggering blind restarts.
4. **Noise Filtering & Routing:** **Alertmanager** (`:9093`) waits `group_wait: 5s`, suppresses secondary warning alerts during a full outage (`inhibit_rules`), and sends an HTTP `POST` webhook to `/webhook/alert` with `send_resolved: true`.
5. **Three Safety Guards (`remediator.py`, `:5002`):**
   - **Already healthy?** Poll `GET /health` — if `HTTP 200`, skip (`SKIPPED`).
   - **Cooldown active?** If last restart was `< 30s` ago, suppress duplicate (`COOLDOWN`).
   - **Crash-loop breaker?** On hitting `3` restarts within `300s`, halt auto-restart, log `ESCALATED`, and increment `remediator_escalations_total` (`RemediationEscalated`).
6. **Restart, Verify & Log:** Launches a fresh process (`subprocess.Popen` in local mode or Docker Engine API via `/var/run/docker.sock` in Docker mode), polls `/health` until `HTTP 200`, records MTTR to `logs/incidents.jsonl` and `logs/incidents.csv`, and **Grafana** (`:3000`) visualizes live recovery via PromQL every `5s`.

---

## Live Screenshots

### Grafana: Healthy → Crash → Auto-Recovered
| Healthy Baseline (`UP`) | Crash Injected (`DOWN`) | Auto-Recovered (`UP`, `MTTR: 1.54s`) |
| :---: | :---: | :---: |
| ![Grafana UP](docs/screenshots/01_grafana_up.png) | ![Grafana DOWN](docs/screenshots/02_grafana_down.png) | ![Grafana Recovered](docs/screenshots/06_grafana_recovered.png) |

### Prometheus & Alertmanager
| Prometheus Scrape Targets (`1/1 up`) | `SampleAppDown` Alert Rule (`PENDING`) |
| :---: | :---: |
| ![Prometheus Targets](docs/screenshots/04_prometheus_targets.png) | ![Prometheus Alerts](docs/screenshots/03_prometheus_alerts.png) |

### Noise Filtering (`inhibit_rules`)
Critical `SampleAppDown` stays **active** while secondary warnings (`SampleAppHighErrorRate`, `SampleAppHighLatency`) are **inhibited** automatically:

![Alertmanager Inhibition](docs/screenshots/05_alertmanager_inhibit.png)

### Incident & Guard Verification Summary
![Incident Log Summary](docs/screenshots/07_incident_log_summary.png)

---

## Verified SRE Test Matrix

| Scenario | Status | Observed Result |
| :--- | :--- | :--- |
| **Normal Auto-Heal** | PASS | `INC-44308C6F` (`firing` → `RECOVERED`, `mttr=1.59s`), `INC-F96D0516` (`resolved` → `CLOSED`) |
| **Cooldown Protection** | PASS | Crash #2 inside `30s` returned `INC-3ED38F4A` (`skip_cooldown` / `COOLDOWN`, `25.3s` remaining) |
| **Crash-Loop Circuit Breaker** | PASS | Restarts 1–3 recovered (`1.54–1.57s`); attempt #4 (`INC-7FC66AE1`) halted auto-restart and logged `ESCALATED` |
| **Noise Filtering** | PASS | `SampleAppDown` stayed `active` (grouped); `HighErrorRate` & `HighLatency` marked `suppressed` (`inhibitedBy`) |
| **Warning Log-Only Policy** | PASS | `SampleAppHighLatency` (`warning`) returned `action=log_only` / `outcome=NOTIFIED` (no blind restart) |

> **Bug caught & fixed during testing:** Running the cooldown test uncovered a self-deadlock in `services/remediator/remediator.py` — `_state_lock` used a non-reentrant `threading.Lock()` while guard branches called `_append_incident()`, which also acquired the same lock. Switching to `threading.RLock()` resolved all guard paths cleanly.

---

## Quick Start

### Option A: Native Windows (No Docker Required)
1. Create a virtual environment and install Python dependencies:
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```
2. Place portable Windows binaries for `prometheus`, `alertmanager`, and `grafana` inside `.runtime/` (git-ignored).
3. Start all 5 services:
   ```powershell
   .\scripts\start_lab.ps1
   ```
4. Trigger a live crash and watch automatic recovery:
   ```powershell
   .\scripts\demo_crash.ps1
   ```
5. *(Optional)* Generate steady traffic while watching Grafana:
   ```powershell
   .\.venv\Scripts\python.exe .\scripts\generate_traffic.py --rps 2 --seconds 60
   ```
6. Stop all services cleanly:
   ```powershell
   .\scripts\stop_lab.ps1
   ```

### Option B: Docker Compose (Linux / macOS / Windows + Docker Desktop)
```bash
docker compose up -d --build
```
> `sample_app` intentionally sets `restart: "no"` in Compose so Prometheus → Alertmanager → Webhook visibly handles the restart via `/var/run/docker.sock`.

---

## Endpoints & Fault Hooks

| Service | URL | Purpose |
| :--- | :--- | :--- |
| Sample Order API | `http://127.0.0.1:5001/health` | Health, `/work`, `/metrics`, fault simulation |
| Auto-Remediator | `http://127.0.0.1:5002/status` | Guard state, `/incidents`, `/metrics`, `/webhook/alert` |
| Prometheus | `http://127.0.0.1:9090/alerts` | Targets, PromQL explorer, alert evaluation |
| Alertmanager | `http://127.0.0.1:9093` | Alert groups, inhibition, silences |
| Grafana | `http://127.0.0.1:3000` | Auto-provisioned dashboard (`admin` / `admin`) |

Fault-simulation endpoints:
- `POST /simulate-crash` (`:5001`) — terminates process (`exit 1`) to test auto-recovery
- `POST /simulate-error?seconds=45` (`:5001`) — returns HTTP `500` on `/work` (warning log-only alert)
- `POST /simulate-latency?seconds=45` (`:5001`) — injects 650–1100 ms delay on `/work` (warning log-only alert)
- `POST /simulate-reset` (`:5002`) — resets cooldown and escalation breaker between demo runs

---

## Repository Structure
```text
cloud-ops-monitoring/
├── config/
│   ├── alertmanager/       # Local & Docker routing, grouping, inhibit_rules
│   ├── grafana/            # Auto-provisioned datasource & dashboard JSON
│   └── prometheus/         # Local & Docker scrape configs + alert_rules.yml
├── docs/
│   ├── architecture.png    # Focused architecture diagram
│   ├── demo.mp4            # 55s architecture walkthrough + live UP/DOWN/UP recording
│   └── screenshots/        # Live Grafana, Prometheus, Alertmanager & log captures
├── scripts/                # start_lab.ps1, stop_lab.ps1, demo_crash.ps1, generate_traffic.py
├── services/
│   ├── remediator/         # Flask webhook with 3 safety guards, self-metrics & Dockerfile
│   └── sample_app/         # Instrumented Flask service, psutil gauges & Dockerfile
├── docker-compose.yml
├── requirements.txt
└── README.md
```

## Production Hardening Notes (Known Lab Trade-offs)
- **Escalation channel:** Logs `ESCALATED` and triggers `RemediationEscalated` in Prometheus; not yet wired to Slack/email/PagerDuty.
- **Docker socket access:** Production deployments should place a restricted **Docker Socket Proxy** in front of `/var/run/docker.sock` rather than mounting the socket directly.
- **Webhook security & state:** Add HMAC/bearer auth and store cooldown/restart counters in Redis or SQLite so state survives remediator restarts.
- **WSGI server & retention:** Replace Flask's dev server with Gunicorn/Waitress and add log rotation alongside Prometheus's `24h` TSDB retention.
