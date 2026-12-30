#!/usr/bin/env python3
"""Canary release with automatic rollback. Run from the stack root on the staging VM:

    python3 deploy/canary.py --tag <image tag> [--steps 25,50,100] [--step-seconds 180]

Starts the canary, shifts traffic step by step, and checks Prometheus after each step. Any
failed check rolls back to stable; passing every step promotes the canary to stable.
Exit code: 0 promoted, 1 rolled back, 2 usage or setup error. Standard library only, because
the VM has no pip.
"""

import argparse
import json
import math
import os
import random
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DEPLOY = Path(__file__).resolve().parent
COMPOSE = ["docker", "compose", "-f", str(DEPLOY / "docker-compose.staging.yml")]
SET_WEIGHTS = str(DEPLOY / "proxy" / "set-weights.sh")
ENV_FILE = DEPLOY / ".env"
# in-scope questions used as test traffic unless --questions is given
QUESTIONS = [
    "What is a Pod in Kubernetes?",
    "How does a Deployment roll out a new version?",
    "What is the difference between a Deployment and a StatefulSet?",
    "How do I expose an application with a Service?",
    "What does a ConfigMap store?",
    "How are Secrets different from ConfigMaps?",
    "What is a liveness probe used for?",
    "How do resource requests and limits work?",
    "What is a Namespace used for?",
    "How does a PersistentVolumeClaim get storage?",
]
PROXY = "http://127.0.0.1:3000"


class SetupError(Exception):
    pass


def run(cmd, env=None):
    result = subprocess.run(cmd, env=env, capture_output=True, text=True)
    if result.returncode != 0:
        raise SetupError(f"{' '.join(cmd[-4:])} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def compose(*args, env=None):
    return run(COMPOSE + list(args), env=env)


def set_weights(stable, canary):
    run([SET_WEIGHTS, str(stable), str(canary)])


def wait_healthy(service, timeout):
    # docker's own health check decides, the same one compose uses for depends_on
    deadline = time.time() + timeout
    while time.time() < deadline:
        cid = compose("ps", "-q", service)
        if cid:
            fmt = "{{.State.Health.Status}}"
            if run(["docker", "inspect", "-f", fmt, cid]) == "healthy":
                return
        time.sleep(3)
    raise SetupError(f"{service} not healthy after {timeout}s")


def remove_canary():
    compose("--profile", "canary", "rm", "-sf", "app-canary")


class Traffic:
    """Light background load through the proxy; counts which release answered."""

    def __init__(self, rps, questions):
        self.questions = questions
        self.interval = 1 / rps
        self.counts = {}
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.loop, daemon=True)

    def one(self):
        body = json.dumps({"question": random.choice(self.questions)}).encode()
        req = urllib.request.Request(
            f"{PROXY}/v1/query", body, {"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                release = json.load(resp).get("release", "?")
        except (urllib.error.URLError, OSError, ValueError):
            release = "error"
        with self.lock:
            self.counts[release] = self.counts.get(release, 0) + 1

    def loop(self):
        while not self.stop.is_set():
            # one thread per request, so a slow canary does not slow the rate down
            threading.Thread(target=self.one, daemon=True).start()
            self.stop.wait(self.interval)


def prom_value(prom, query):
    """First value of an instant query, or None when there is no data (or NaN)."""
    url = f"{prom}/api/v1/query?" + urllib.parse.urlencode({"query": query})
    with urllib.request.urlopen(url, timeout=10) as resp:
        data = json.load(resp)["data"]["result"]
    if not data:
        return None
    value = float(data[0]["value"][1])
    return None if math.isnan(value) else value


def p95_query(variant, window):
    bucket = "docsqa_request_latency_seconds_bucket"
    rate = f'rate({bucket}{{variant="{variant}"}}[{window}])'
    return f"histogram_quantile(0.95, sum by (le) ({rate}))"


def check_gates(prom, window, args):
    """Return (gate, value, limit) for the first failed gate, or None when all pass."""
    w = f"{window}s"
    sel = 'docsqa_requests_total{variant="canary"}'
    err = 'docsqa_requests_total{variant="canary",status=~"5..",outcome!="shed"}'

    up = prom_value(prom, 'up{instance="app-canary:8000"}')
    if up != 1:
        return "canary up", up, 1

    # no data is a failure: a canary that got no traffic proves nothing
    count = prom_value(prom, f"sum(increase({sel}[{w}]))")
    if count is None or count < args.min_requests:
        return "request count", count, args.min_requests

    rate = prom_value(prom, f"sum(rate({err}[{w}])) / sum(rate({sel}[{w}]))") or 0
    if rate > args.max_error_rate:
        return "error rate", rate, args.max_error_rate

    # A rate-limited or failing LLM is served by the extractive fallback: fast and never a 5xx,
    # so only this counter shows it. Share of all canary requests (0 when the LLM is off).
    fb = 'docsqa_llm_fallback_total{variant="canary"}'
    # increase() extrapolates each series on its own, so a share can read slightly over 1
    fallback = min(1.0, (prom_value(prom, f"sum(increase({fb}[{w}]))") or 0) / count)
    if fallback > args.max_fallback_rate:
        return "llm fallback rate", fallback, args.max_fallback_rate

    # An answer that cites nothing is fast and a 200, so latency and errors miss it (the
    # drop-citations chaos run reached stable). Abstentions are not counted as missing.
    nc = 'docsqa_citations_missing_total{variant="canary"}'
    uncited = min(1.0, (prom_value(prom, f"sum(increase({nc}[{w}]))") or 0) / count)
    if uncited > args.max_uncited_rate:
        return "missing citations", uncited, args.max_uncited_rate

    canary_p95 = prom_value(prom, p95_query("canary", w))
    stable_p95 = prom_value(prom, p95_query("stable", w))
    # compare with stable in the same window, so a slow VM slows both and cancels out
    limit = args.max_p95 if stable_p95 is None else stable_p95 + args.max_extra_latency
    print(
        f"  checks: requests {count:.0f}, error rate {rate:.3f}, fallback {fallback:.3f}, "
        f"uncited {uncited:.3f}, "
        f"p95 {canary_p95}, "
        f"stable p95 {stable_p95}, p95 limit {limit:.2f}",
        flush=True,
    )
    if canary_p95 is None or canary_p95 > limit:
        return "p95 latency", canary_p95, limit
    return None


def start_stable():
    # the shell env wins over .env, so drop any stale value and let compose read .env
    env = {k: v for k, v in os.environ.items() if k != "STABLE_TAG"}
    compose("up", "-d", "app-stable", env=env)
    wait_healthy("app-stable", 300)


def promote(tag):
    original = ENV_FILE.read_text()
    line = f"STABLE_TAG={tag}"
    if re.search(r"^STABLE_TAG=.*$", original, re.M):
        text = re.sub(r"^STABLE_TAG=.*$", line, original, flags=re.M)
    else:
        text = original + f"\n{line}\n"
    ENV_FILE.write_text(text)  # same inode, so the 0600 mode is kept
    try:
        start_stable()
    except SetupError:
        # all traffic is on the healthy canary: put the old stable back before rolling back
        ENV_FILE.write_text(original)
        start_stable()
        raise
    set_weights(100, 0)
    remove_canary()


def parse_args():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--tag", required=True, help="canary image tag (docsqa:<tag>)")
    ap.add_argument("--steps", default="25,50,100", help="canary traffic percent per step")
    ap.add_argument("--step-seconds", type=int, default=180)
    ap.add_argument("--prom", default="http://127.0.0.1:9090")
    # low on purpose: the 2 vCPU VM needs ~3.3s per query and saturates near 0.5 req/s
    ap.add_argument("--rps", type=float, default=0.2, help="test traffic through the proxy")
    ap.add_argument("--questions", type=Path, help="JSONL file with a question field per line")
    ap.add_argument("--health-timeout", type=int, default=300)
    ap.add_argument("--min-requests", type=int, default=5)
    ap.add_argument("--max-error-rate", type=float, default=0.02)
    # ~9 requests at the 25% step: 0.2 lets one fallback through and fails on two
    ap.add_argument("--max-fallback-rate", type=float, default=0.2, help="LLM fallback share")
    # Gemini leaves ~2.5% of answers uncited; 0.25 lets two of ~9 through at 25%, fails on three
    ap.add_argument("--max-uncited-rate", type=float, default=0.25, help="uncited answer share")
    ap.add_argument("--max-extra-latency", type=float, default=2.0, help="seconds over stable p95")
    ap.add_argument("--max-p95", type=float, default=6.0, help="seconds, if stable has no data")
    ap.add_argument("--fault-error-rate", help="demo a bad canary: share of 5xx, 0 to 1")
    ap.add_argument("--fault-latency-ms", help="demo a bad canary: extra delay per request")
    args = ap.parse_args()
    try:
        args.steps = [int(s) for s in args.steps.split(",")]
    except ValueError:
        ap.error("--steps must be comma separated integers")
    if any(not 0 < s <= 100 for s in args.steps) or args.steps[-1] != 100:
        ap.error("--steps must be percents in 1-100 ending with 100")
    return args


def run_canary(args, questions, result):
    """Start the canary and step through the traffic shifts. Fills in result."""
    env = dict(os.environ, CANARY_TAG=args.tag)
    if args.fault_error_rate is not None:
        env["FAULT_ERROR_RATE"] = args.fault_error_rate
    if args.fault_latency_ms is not None:
        env["FAULT_LATENCY_MS"] = args.fault_latency_ms
    compose("--profile", "canary", "up", "-d", "app-canary", env=env)
    wait_healthy("app-canary", args.health_timeout)

    traffic = Traffic(args.rps, questions)
    result["counts"] = traffic.counts
    traffic.thread.start()
    started = time.time()
    try:
        for weight in args.steps:
            print(f"step: canary at {weight}%", flush=True)
            set_weights(100 - weight, weight)
            time.sleep(args.step_seconds)
            result["failed"] = check_gates(args.prom, args.step_seconds, args)
            result["elapsed"] = time.time() - started
            if result["failed"]:
                break
    finally:
        traffic.stop.set()


def main():
    args = parse_args()
    if not ENV_FILE.exists():
        print("setup error: deploy/.env is missing", file=sys.stderr)
        return 2
    questions = QUESTIONS
    if args.questions:
        try:
            lines = args.questions.read_text().splitlines()
            questions = [json.loads(x)["question"] for x in lines if x]
        except (OSError, ValueError, KeyError) as exc:
            print(f"setup error: cannot read questions: {exc}", file=sys.stderr)
            return 2
    result = {"failed": None, "elapsed": 0, "counts": {}}
    try:
        run_canary(args, questions, result)
    except KeyboardInterrupt:
        result["failed"] = ("interrupted", "-", "-")
    except Exception as exc:
        # broad on purpose: any failure must reach the rollback below, which is always safe
        result["failed"] = ("setup", repr(exc), "ok")
    if result["failed"] is None:
        try:
            promote(args.tag)
        except Exception as exc:  # broad on purpose, same reason as above
            result["failed"] = ("promote", repr(exc), "ok")
    if result["failed"] is not None:
        # weights first: a proxy restart with a weighted but dead canary would take stable down
        try:
            set_weights(100, 0)
            remove_canary()
        except SetupError as exc:
            print(
                f"rollback failed ({exc}). Run deploy/proxy/set-weights.sh 100 0, then "
                "docker compose --profile canary rm -sf app-canary",
                file=sys.stderr,
            )
            return 2

    counts = result["counts"]
    total = sum(counts.values())
    share = counts.get(args.tag, 0) / total if total else 0
    if result["failed"] is None:
        print(f"result: promoted {args.tag} to stable (canary got {share:.0%} of requests)")
        return 0
    gate, value, limit = result["failed"]
    print(f"result: rolled back {args.tag}")
    print(f"gate: {gate}, value {value}, limit {limit}")
    print(f"time to detect: {result['elapsed']:.0f}s, canary got {share:.0%} of {total} requests")
    return 1


if __name__ == "__main__":
    sys.exit(main())
