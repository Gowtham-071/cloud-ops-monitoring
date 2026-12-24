"""Simple traffic generator to keep Grafana charts active during demos."""

from __future__ import annotations

import argparse
import time

import requests


def main() -> None:
    parser = argparse.ArgumentParser(description="Send periodic GET /work requests to sample_app.")
    parser.add_argument("--url", default="http://127.0.0.1:5001/work", help="Target endpoint URL")
    parser.add_argument("--rps", type=float, default=2.0, help="Approximate requests per second")
    parser.add_argument("--seconds", type=int, default=60, help="How long to run (0 = until Ctrl+C)")
    args = parser.parse_args()

    interval = 1.0 / max(args.rps, 0.1)
    deadline = time.time() + args.seconds if args.seconds > 0 else float("inf")
    sent = 0
    errors = 0

    print(f"Sending traffic to {args.url} at ~{args.rps} req/s...")
    try:
        while time.time() < deadline:
            try:
                resp = requests.get(args.url, timeout=3)
                sent += 1
                if resp.status_code >= 500:
                    errors += 1
                if sent % 10 == 0:
                    print(f"  sent={sent} last_status={resp.status_code} errors={errors}")
            except requests.RequestException as exc:
                errors += 1
                print(f"  request failed: {exc}")
            time.sleep(interval)
    except KeyboardInterrupt:
        pass

    print(f"Done. Total sent={sent}, errors/failed={errors}")


if __name__ == "__main__":
    main()
