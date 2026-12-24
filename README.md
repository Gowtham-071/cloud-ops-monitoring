# Monitoring & Auto-Remediation Lab

A self-healing Cloud Ops / SRE lab built with **Python (Flask, psutil, prometheus-client)**, **Prometheus**, **Alertmanager**, and **Grafana**—designed to run **natively on Windows (zero Docker/reboot needed)** and packaged with a portable **`docker-compose.yml` + `Dockerfile`s** for Linux/Docker/cloud VM deployments.

![Architecture Diagram](docs/architecture.svg)

## Why I Built This
Previously, I built a local *System Monitoring Dashboard* (Python, Streamlit, `psutil`) that alerted on-screen using session-based data. This lab takes the next step into **enterprise Cloud Ops / SRE workflows**:
- **Time-series metrics storage** (Prometheus TSDB instead of in-memory state)
- **Multi-service monitoring** (`sample_app` + self-monitoring `auto_remediator`)
- **Deduplicated alert routing** (Alertmanager `group_wait` + `inhibit_rules`)
- **Automated remediation with safety guards** (30s cooldown + crash-loop breaker after 3 restarts in 5 min)
- **Structured incident audit trail** (`logs/incidents.jsonl` + `logs/incidents.csv`)
- **Pre-provisioned live dashboards** (Grafana auto-loads datasource & SRE overview dashboard)

## Architecture Flow
1. `sample_app` (`:5001`) handles API traffic (`/work`) and exposes Prometheus metrics (`/metrics`).
2. **Prometheus** (`:9090`) scrapes `/metrics` every `5s` (pull model). If `sample_app` dies, `up{job="sample_app"}` drops to `0`.
3. `alert_rules.yml` fires **`SampleAppDown`** after `10s`, plus warning rules (`SampleAppHighErrorRate`, `SampleAppHighLatency`) and critical **`RemediationEscalated`**.
4. **Alertmanager** (`:9093`) groups alerts, suppresses secondary warnings during a full outage (`inhibit_rules`), and sends an HTTP `POST` webhook to `/webhook/alert` (`send_resolved: true`).
5. **Auto-Remediator** (`:5002`) evaluates **3 safety guards**:
   - Already healthy? (`HTTP 200` on `/health`) → skip restart
   - Inside `30s` cooldown? → suppress duplicate restart (`COOLDOWN`)
   - Hit `3` restarts in `300s`? → halt auto-restart & escalate to on-call (`ESCALATED`)
6. Otherwise, it restarts `sample_app` (via `subprocess.Popen` in local mode or Docker Engine API in Docker mode), polls `/health` until `HTTP 200`, measures MTTR, and logs the incident to JSONL & CSV.
7. **Grafana** (`:3000`) queries Prometheus with PromQL and visualizes live uptime, req/s, 5xx errors, p95 latency, CPU/RAM, auto-restarts, and MTTR.

## Quick Start

### Option A: Native Windows Lab (No Docker Required)
1. Install Python dependencies:
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```
2. Place portable Windows binaries for `prometheus`, `alertmanager`, and `grafana` inside `.runtime/` (git-ignored).
3. Start all 5 services:
   ```powershell
   .\scripts\start_lab.ps1
   ```
4. Run the live crash & auto-recovery demo:
   ```powershell
   .\scripts\demo_crash.ps1
   ```
5. Stop all services cleanly:
   ```powershell
   .\scripts\stop_lab.ps1
   ```

### Option B: Docker Compose (Linux / Mac / Windows + Docker Desktop)
```bash
docker compose up -d --build
```
*(In Docker mode, `sample_app` intentionally sets `restart: "no"` so the Prometheus → Alertmanager → Webhook remediation pipeline visibly performs the restart via `/var/run/docker.sock`.)*

## Endpoints
| Service | URL | Purpose |
| :--- | :--- | :--- |
| Sample Order API | `http://127.0.0.1:5001/health` | Health, `/work`, `/metrics`, fault simulation |
| Auto-Remediator | `http://127.0.0.1:5002/status` | Guard state, `/incidents`, `/metrics`, `/webhook/alert` |
| Prometheus | `http://127.0.0.1:9090/alerts` | Targets, PromQL explorer, firing alerts |
| Alertmanager | `http://127.0.0.1:9093` | Alert groups, silences, inhibition |
| Grafana | `http://127.0.0.1:3000` | Auto-provisioned SRE dashboard (`admin` / `admin`) |

## Fault Simulation Endpoints
- `POST http://127.0.0.1:5001/simulate-crash` — exits process (`exit 1`) to trigger real auto-recovery
- `POST http://127.0.0.1:5001/simulate-error?seconds=45` — returns HTTP `500` on `/work` (warning log-only alert)
- `POST http://127.0.0.1:5001/simulate-latency?seconds=45` — adds 650–1100ms delay on `/work` (warning log-only alert)
- `POST http://127.0.0.1:5002/simulate-reset` — resets cooldown & crash-loop breaker for clean demos

## Verified Test Results
| Test | Status | Observed Result |
| :--- | :--- | :--- |
| Normal Auto-Heal | PASS | `INC-44308C6F` (`RECOVERED`, `mttr=1.59s`, ~8s total outage) + `INC-F96D0516` (`CLOSED`) |
| Cooldown Protection | PASS | `INC-3ED38F4A` (`skip_cooldown` / `COOLDOWN`, suppressed duplicate restart with `25.3s` left) |
| Circuit Breaker / Escalation | PASS | Restarts 1–3 recovered; attempt #4 (`INC-7FC66AE1`) halted auto-restart and logged `ESCALATED` |
| Noise Filtering (Group + Inhibit) | PASS | `SampleAppDown` active in 1 group; secondary warning alerts suppressed (`inhibitedBy`) |

*Bug caught during testing:* Replaced `threading.Lock()` with `threading.RLock()` in `services/remediator/remediator.py` after guard-branch logging caused a self-deadlock during Test 2.

## Architecture
- Static architecture diagram: [docs/architecture.svg](docs/architecture.svg)
