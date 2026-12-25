"""End-to-end check against a running lab (native or Docker Compose).

Only the app is touched: every alert travels the real path, Prometheus ->
Alertmanager -> webhook. Exits non-zero on the first failed check.

The crash-loop part leaves the lab escalated with sample_app down, because it
proves that the breaker stops restarting it.
"""

from __future__ import annotations

import argparse
import time

import requests


class Lab:
    def __init__(self, host: str, offset: int):
        self.app = f"http://{host}:{5001 + offset}"
        self.remediator = f"http://{host}:{5002 + offset}"
        self.prometheus = f"http://{host}:{9090 + offset}"
        self.alertmanager = f"http://{host}:{9093 + offset}"

    def app_up(self) -> bool:
        try:
            return requests.get(f"{self.app}/health", timeout=1).status_code == 200
        except requests.RequestException:
            return False

    def scraped_up(self) -> bool:
        try:
            resp = requests.get(f"{self.prometheus}/api/v1/query", params={"query": 'up{job="sample_app"} == 1'}, timeout=3)
            return bool(resp.json()["data"]["result"])
        except (requests.RequestException, KeyError, ValueError):
            return False

    def incidents(self, since: float = 0.0) -> list[dict]:
        rows = requests.get(f"{self.remediator}/incidents", timeout=5).json()["incidents"]
        cutoff = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(since))
        return [row for row in reversed(rows) if row["timestamp"] >= cutoff]

    def alert_state(self, name: str) -> str | None:
        for alert in requests.get(f"{self.alertmanager}/api/v2/alerts", timeout=5).json():
            if alert["labels"]["alertname"] == name:
                return alert["status"]["state"]
        return None

    def crash(self) -> float:
        requests.post(f"{self.app}/simulate-crash", timeout=5).raise_for_status()
        wait_for("app to go down", lambda: not self.app_up(), 10, poll=0.1)
        return time.time()


def wait_for(what: str, check, timeout: float, poll: float = 0.5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        result = check()
        if result:
            return result
        time.sleep(poll)
    raise SystemExit(f"FAIL: timed out after {timeout:.0f}s waiting for {what}")


def passed(message: str) -> None:
    print(f"PASS: {message}", flush=True)


def find(rows: list[dict], alert_name: str, outcome: str) -> dict | None:
    return next((r for r in rows if r["alert_name"] == alert_name and r["outcome"] == outcome), None)


def check_heal_and_inhibition(lab: Lab) -> None:
    requests.post(f"{lab.app}/simulate-error?seconds=120", timeout=5).raise_for_status()

    def warning_active():
        requests.get(f"{lab.app}/work", timeout=5)
        return lab.alert_state("SampleAppHighErrorRate") == "active"

    wait_for("SampleAppHighErrorRate to fire", warning_active, 90, poll=0.2)

    start = time.time()
    down_at = lab.crash()
    wait_for(
        "the warning to be suppressed by SampleAppDown",
        lambda: lab.alert_state("SampleAppHighErrorRate") == "suppressed",
        60,
    )
    passed("real SampleAppHighErrorRate was inhibited while SampleAppDown was active")

    wait_for("auto-restart", lab.app_up, 90, poll=0.2)
    outage = time.time() - down_at
    closed = wait_for("resolved event", lambda: find(lab.incidents(start), "SampleAppDown", "CLOSED"), 90)
    healed = find(lab.incidents(start), "SampleAppDown", "RECOVERED")
    if not healed or healed["incident_id"] != closed["incident_id"]:
        raise SystemExit(f"FAIL: firing and resolved do not share an incident: {healed} / {closed}")
    passed(f"{closed['incident_id']} RECOVERED then CLOSED | outage {outage:.1f}s, restart {healed['recovery_duration_s']}s")


def check_crash_loop(lab: Lab) -> None:
    requests.post(f"{lab.remediator}/simulate-reset", timeout=5).raise_for_status()
    for number in range(1, 4):
        wait_for("Prometheus to see the app up", lab.scraped_up, 30)
        start = time.time()
        down_at = lab.crash()
        wait_for(f"restart {number}", lab.app_up, 150, poll=0.2)
        print(f"      crash {number}: outage {time.time() - down_at:.1f}s", flush=True)
        wait_for("resolved event", lambda s=start: find(lab.incidents(s), "SampleAppDown", "CLOSED"), 90)

    wait_for("Prometheus to see the app up", lab.scraped_up, 30)
    start = time.time()
    lab.crash()
    escalated = wait_for("escalation", lambda: find(lab.incidents(start), "SampleAppDown", "ESCALATED"), 90)
    passed(f"{escalated['incident_id']} ESCALATED on crash 4 after 3 restarts")

    wait_for("RemediationEscalated alert", lambda: find(lab.incidents(start), "RemediationEscalated", "NOTIFIED"), 60)
    passed("RemediationEscalated fired in Prometheus and was delivered by Alertmanager")

    time.sleep(35)  # longer than the cooldown, so a restart would have happened by now
    if lab.app_up():
        raise SystemExit("FAIL: app was restarted while the breaker was open")
    passed("breaker held: no restart after escalation")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port-offset", type=int, default=0, help="Added to every default port")
    parser.add_argument(
        "--only",
        choices=["heal", "crash-loop"],
        help="Run one part, e.g. to run both at once against two separate labs",
    )
    args = parser.parse_args()

    lab = Lab(args.host, args.port_offset)
    wait_for("the lab to be healthy", lambda: lab.app_up() and lab.scraped_up(), 90)
    requests.post(f"{lab.remediator}/simulate-reset", timeout=5).raise_for_status()
    if args.only != "crash-loop":
        check_heal_and_inhibition(lab)
    if args.only != "heal":
        check_crash_loop(lab)
    print("All end-to-end checks passed.")


if __name__ == "__main__":
    main()
