"""Steady load generator for canary analysis and chaos experiments.

Sends golden-set questions to a running service at a fixed rate and prints status counts and
latency percentiles, overall and per release (from the response body, so it works through
the canary proxy).

    python scripts/loadgen.py --url http://localhost:8000 --rps 5 --duration 60
    python scripts/loadgen.py --url http://staging:3000 --rps 10 --duration 300 --concurrency 8
"""

import argparse
import collections
import concurrent.futures as cf
import json
import random
import threading
import time
from pathlib import Path

import httpx


def pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    v = sorted(values)
    return v[min(len(v) - 1, round(q / 100 * (len(v) - 1)))]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--url", default="http://localhost:8000")
    ap.add_argument("--golden", type=Path, default=Path("eval/golden.jsonl"))
    ap.add_argument("--rps", type=float, default=5.0)
    ap.add_argument("--duration", type=float, default=60.0, help="seconds")
    ap.add_argument("--concurrency", type=int, default=8)
    ap.add_argument("--timeout", type=float, default=30.0)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--json", action="store_true", help="print the summary as JSON")
    args = ap.parse_args()

    questions = [json.loads(x)["question"] for x in args.golden.read_text().splitlines() if x]
    rng = random.Random(args.seed)
    lock = threading.Lock()
    results: list[tuple[str, int, float]] = []  # (release, status, ms)

    client = httpx.Client(base_url=args.url, timeout=args.timeout)

    def one(question: str) -> None:
        t0 = time.perf_counter()
        try:
            r = client.post("/v1/query", json={"question": question})
            status = r.status_code
            release = r.json().get("release", "?") if status == 200 else "?"
        except httpx.HTTPError:
            status, release = 0, "?"
        with lock:
            results.append((release, status, (time.perf_counter() - t0) * 1000))

    interval = 1.0 / args.rps
    end = time.perf_counter() + args.duration
    next_at = time.perf_counter()
    with cf.ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        while time.perf_counter() < end:
            pool.submit(one, rng.choice(questions))
            next_at += interval
            time.sleep(max(0.0, next_at - time.perf_counter()))
    client.close()

    def summarize(rows):
        lat = [ms for _, s, ms in rows if s == 200]
        return {
            "requests": len(rows),
            "status": dict(collections.Counter(s for _, s, _ in rows)),
            "error_rate": round(sum(s != 200 for _, s, _ in rows) / len(rows), 4) if rows else 0,
            "p50_ms": round(pct(lat, 50), 1),
            "p95_ms": round(pct(lat, 95), 1),
            "p99_ms": round(pct(lat, 99), 1),
        }

    by_release = collections.defaultdict(list)
    for row in results:
        by_release[row[0]].append(row)
    summary = {
        "overall": summarize(results),
        "by_release": {k: summarize(v) for k, v in sorted(by_release.items())},
    }
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        for name, s in [("overall", summary["overall"]), *summary["by_release"].items()]:
            print(f"{name:>24}: {s}")


if __name__ == "__main__":
    main()
