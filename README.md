# Self-Healing Cloud Ops Monitoring

[![CI](https://github.com/Gowtham-071/cloud-ops-monitoring/actions/workflows/ci.yml/badge.svg)](https://github.com/Gowtham-071/cloud-ops-monitoring/actions/workflows/ci.yml)

A monitoring lab that detects when a service stops, restarts it automatically, checks that it is healthy, and logs the incident. If the service keeps crashing, it stops restarting and raises an alert instead.

---

## Demo

https://github.com/user-attachments/assets/0b6be7be-7856-473a-adfb-ad41b503f06b

---

## Architecture

![Architecture Diagram](docs/architecture.png)

1. **Prometheus** checks the service every 5 seconds and raises an alert if it stays down for 10 seconds.
2. **Alertmanager** filters out related warnings and calls the Python webhook.
3. **The webhook** restarts the service and confirms it is healthy.
4. **Grafana** shows everything live.

The service is usually back in about **18–29 seconds**, and most of that time is detection.

---

## Key Features

- **Automatic recovery** with a health check after every restart
- **Crash-loop protection:** stops after 3 restarts in 5 minutes
- **Cooldown:** waits 30 seconds between restarts
- **Noise filtering:** hides secondary warnings during an outage
- **Incident log** in JSON and CSV, with one ID per incident

---

## Screenshots

<table>
  <tr>
    <td width="50%" align="center"><b>Service Up</b><br><img src="docs/screenshots/01_grafana_up.png" alt="Service Up" width="100%"></td>
    <td width="50%" align="center"><b>Service Down</b><br><img src="docs/screenshots/02_grafana_down.png" alt="Service Down" width="100%"></td>
  </tr>
  <tr>
    <td width="50%" align="center"><b>Recovered Automatically</b><br><img src="docs/screenshots/06_grafana_recovered.png" alt="Recovered Automatically" width="100%"></td>
    <td width="50%" align="center"><b>Stopped After Repeated Crashes</b><br><img src="docs/screenshots/08_grafana_escalated.png" alt="Stopped After Repeated Crashes" width="100%"></td>
  </tr>
</table>

---

## Tech Stack

Python (Flask) · Prometheus · Alertmanager · Grafana · Docker Compose · GitHub Actions

---

## How to Run

### With Docker
```bash
docker compose up -d --build
```

### On Windows
Extract [Prometheus](https://prometheus.io/download/#prometheus), [Alertmanager](https://prometheus.io/download/#alertmanager) and [Grafana](https://grafana.com/grafana/download?platform=windows) into a `.runtime` folder, then run:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\scripts\start_lab.ps1
.\scripts\demo_crash.ps1
```

Open Grafana at `http://127.0.0.1:3000` (login: `admin` / `admin`) to watch it recover. Run `.\scripts\stop_lab.ps1` to stop everything.

---

## Future Improvements

- Send alerts to Slack or email
- Add authentication to the webhook
- Keep the restart history after the webhook itself restarts

---

## Author

**Chanchala Sai Gowtham**

- **GitHub:** https://github.com/Gowtham-071
- **LinkedIn:** https://linkedin.com/in/chanchala-sai-gowtham-a06314322
