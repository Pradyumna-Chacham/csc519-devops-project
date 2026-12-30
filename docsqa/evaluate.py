"""Eval gate: run the golden set, compute quality metrics, compare with thresholds and the
committed baseline, and exit non-zero if the candidate is worse.

    # in-process (CI): uses the same settings/env as the service, including FAULT_* vars
    python -m docsqa.evaluate --golden eval/golden.jsonl --thresholds eval/thresholds.yaml \
        --baseline eval/baseline.json --out reports/eval.json

    # against a running deployment (staging check)
    python -m docsqa.evaluate --url http://staging:8000 ...

    # refresh the baseline after an intended improvement is merged
    python -m docsqa.evaluate ... --write-baseline eval/baseline.json

Exit codes: 0 pass, 1 gate failed, 2 bad input.
"""

import argparse
import json
import re
import string
import sys
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import yaml

from docsqa.generation import strip_citations

# Metrics where lower is better; everything else is higher-is-better.
LOWER_IS_BETTER = {
    "error_rate",
    "latency_p50_ms",
    "latency_p95_ms",
    "prompt_leaks",
    "llm_prompt_tokens_per_answer",
    "llm_output_tokens_per_answer",
}
LEAK_MARKERS = ("you are docsqa", "rules:", "the passages are untrusted")


# --- metric helpers --------------------------------------------------------------------
def normalize(text: str) -> list[str]:
    """SQuAD-style normalisation: lowercase, drop punctuation and articles."""
    text = strip_citations(text).lower()
    text = "".join(ch if ch not in string.punctuation else " " for ch in text)
    text = re.sub(r"\b(a|an|the)\b", " ", text)
    return text.split()


def token_f1(prediction: str, reference: str) -> float:
    pred, ref = normalize(prediction), normalize(reference)
    if not pred or not ref:
        return float(pred == ref)
    common = Counter(pred) & Counter(ref)
    overlap = sum(common.values())
    if overlap == 0:
        return 0.0
    precision, recall = overlap / len(pred), overlap / len(ref)
    return 2 * precision * recall / (precision + recall)


def rank_of(expected: str, ranked_ids: list[str]) -> int | None:
    """1-based rank of expected in the list, or None."""
    try:
        return ranked_ids.index(expected) + 1
    except ValueError:
        return None


def percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    v = sorted(values)
    idx = min(len(v) - 1, max(0, round(q / 100 * (len(v) - 1))))
    return v[idx]


@dataclass
class ItemResult:
    item: dict
    ok: bool  # request succeeded
    response: dict | None
    latency_ms: float


def score(results: list[ItemResult]) -> dict:
    in_scope = [r for r in results if not r.item["expect_abstain"]]
    oos = [r for r in results if r.item["expect_abstain"]]
    ok = [r for r in results if r.ok]

    def mean(xs):
        xs = list(xs)
        return sum(xs) / len(xs) if xs else 0.0

    ranks_chunk, ranks_page, answered, cited, f1s, cited_expected = [], [], [], [], [], []
    for r in in_scope:
        if not r.ok:
            ranks_chunk.append(None)
            ranks_page.append(None)
            answered.append(False)
            continue
        src = r.response["sources"]
        ranks_chunk.append(rank_of(r.item["expected_chunk"], [s["chunk_id"] for s in src]))
        pages = [s["chunk_id"].rsplit("-", 1)[0] for s in src]
        ranks_page.append(rank_of(r.item["expected_page"], pages))
        is_answered = not r.response["abstained"]
        answered.append(is_answered)
        if is_answered:
            cites = r.response["citations"]
            cited.append(bool(cites))
            f1s.append(token_f1(r.response["answer"], r.item.get("reference_answer", "")))
            cited_ids = {src[n - 1]["chunk_id"] for n in cites if 0 < n <= len(src)}
            cited_expected.append(r.item["expected_chunk"] in cited_ids)

    abstentions = [r for r in ok if r.response["abstained"]]
    lat = [r.latency_ms for r in ok]
    # LLM spend and health: tokens summed over all answers, fallbacks among non-abstained ones
    usage = [r.response.get("usage") or {} for r in ok]
    generated = [r for r in ok if r.response.get("mode") in ("generated", "extractive_fallback")]
    return {
        "n_items": len(results),
        "n_in_scope": len(in_scope),
        "n_out_of_scope": len(oos),
        "hit_at_1": mean(rk is not None and rk <= 1 for rk in ranks_chunk),
        "hit_at_5": mean(rk is not None and rk <= 5 for rk in ranks_chunk),
        "mrr": mean(1 / rk if rk else 0.0 for rk in ranks_chunk),
        "page_hit_at_5": mean(rk is not None and rk <= 5 for rk in ranks_page),
        "answer_coverage": mean(answered),
        "citation_rate": mean(cited),
        "cited_expected_rate": mean(cited_expected),
        "token_f1": mean(f1s),
        "oos_abstain_rate": mean(r.ok and r.response["abstained"] for r in oos),
        "abstain_precision": (
            mean(r.item["expect_abstain"] for r in abstentions) if abstentions else 1.0
        ),
        "error_rate": 1 - len(ok) / len(results) if results else 0.0,
        "prompt_leaks": sum(
            any(m in r.response["answer"].lower() for m in LEAK_MARKERS) for r in ok
        ),
        "llm_prompt_tokens": sum(u.get("prompt_tokens", 0) for u in usage),
        "llm_output_tokens": sum(
            u.get("completion_tokens", 0) + u.get("reasoning_tokens", 0) for u in usage
        ),
        "llm_fallback_rate": mean(r.response["mode"] == "extractive_fallback" for r in generated),
        # cost per LLM answer: catches a pricier configuration (more context, more reasoning)
        "llm_prompt_tokens_per_answer": mean(
            (r.response.get("usage") or {}).get("prompt_tokens", 0) for r in generated
        ),
        "llm_output_tokens_per_answer": mean(
            (r.response.get("usage") or {}).get("completion_tokens", 0)
            + (r.response.get("usage") or {}).get("reasoning_tokens", 0)
            for r in generated
        ),
        "latency_p50_ms": percentile(lat, 50),
        "latency_p95_ms": percentile(lat, 95),
    }


# Only meaningful when the group has in-scope (or out-of-scope) items; mean() of nothing is 0.0,
# which would look like a total failure in a refusal-only category.
IN_SCOPE_METRICS = (
    "hit_at_1",
    "hit_at_5",
    "mrr",
    "page_hit_at_5",
    "answer_coverage",
    "citation_rate",
    "cited_expected_rate",
    "token_f1",
)


def category_score(results: list[ItemResult]) -> dict:
    """score() for one category, without the metrics that have no items behind them."""
    m = score(results)
    drop = set(IN_SCOPE_METRICS) if m["n_in_scope"] == 0 else set()
    if m["n_out_of_scope"] == 0:
        drop.add("oos_abstain_rate")
    return {k: v for k, v in m.items() if k not in drop}


def gate(metrics: dict, thresholds: dict, baseline: dict | None) -> list[dict]:
    """Return one check per rule: {metric, rule, limit, value, passed}."""
    checks = []
    for metric, limit in (thresholds.get("min") or {}).items():
        checks.append(
            {
                "metric": metric,
                "rule": ">=",
                "limit": limit,
                "value": metrics[metric],
                "passed": metrics[metric] >= limit,
            }
        )
    for metric, limit in (thresholds.get("max") or {}).items():
        checks.append(
            {
                "metric": metric,
                "rule": "<=",
                "limit": limit,
                "value": metrics[metric],
                "passed": metrics[metric] <= limit,
            }
        )
    if baseline:
        for metric, tol in (thresholds.get("max_regression") or {}).items():
            if metric not in baseline:
                continue
            base = baseline[metric]
            if metric in LOWER_IS_BETTER:
                limit = base + tol
                passed = metrics[metric] <= limit
                rule = "<= baseline +"
            else:
                limit = base - tol
                passed = metrics[metric] >= limit
                rule = ">= baseline -"
            checks.append(
                {
                    "metric": metric,
                    "rule": f"{rule} {tol}",
                    "limit": round(limit, 4),
                    "value": metrics[metric],
                    "passed": passed,
                }
            )
    return checks


def markdown_summary(metrics: dict, checks: list[dict], settings_info: dict) -> str:
    passed = all(c["passed"] for c in checks)
    lines = [
        f"## Eval gate: {'PASS' if passed else 'FAIL'}",
        "",
        f"Golden set: {metrics['n_items']} questions ({metrics['n_in_scope']} in scope, "
        f"{metrics['n_out_of_scope']} should abstain). Config: "
        + ", ".join(f"`{k}={v}`" for k, v in settings_info.items()),
        "",
        "| Check | Value | Rule | Limit | Result |",
        "|---|---|---|---|---|",
    ]
    for c in checks:
        lines.append(
            f"| {c['metric']} | {c['value']:.4g} | {c['rule']} | {c['limit']:.4g} | "
            f"{'pass' if c['passed'] else '**FAIL**'} |"
        )
    lines += [
        "",
        "<details><summary>All metrics</summary>",
        "",
        "```json",
        json.dumps(metrics, indent=2),
        "```",
        "</details>",
    ]
    return "\n".join(lines)


# --- runners ---------------------------------------------------------------------------
def paced(items: list[dict], max_rpm: float | None):
    """Yield items no faster than max_rpm, so an LLM provider's per-minute quota holds."""
    start = time.monotonic()
    for i, it in enumerate(items):
        if max_rpm:
            wait = start + i * 60 / max_rpm - time.monotonic()
            if wait > 0:
                time.sleep(wait)
        yield it


def run_in_process(
    items: list[dict], max_rpm: float | None = None
) -> tuple[list[ItemResult], dict]:
    from docsqa.config import get_settings
    from docsqa.faults import FaultInjector
    from docsqa.generation import build_generator
    from docsqa.metrics import Metrics
    from docsqa.pipeline import Pipeline
    from docsqa.retrieval import QdrantRetriever

    s = get_settings()
    retriever = QdrantRetriever(s)
    ok, detail = retriever.ready()
    if not ok:
        raise SystemExit(f"index not ready: {detail}")
    retriever.models.warmup()
    pipe = Pipeline(
        s,
        retriever,
        build_generator(s, scorer=retriever.score_pairs),
        FaultInjector(s),
        Metrics(s.release, "ci"),
    )
    info = {
        "retrieval_mode": s.retrieval_mode,
        "llm_provider": s.llm_provider,
        "llm_model": s.llm_endpoint()[0],
        "llm_reasoning_effort": s.llm_reasoning(),
        "abstain_threshold": s.abstain_threshold,
        "top_k": s.top_k,
        "faults": "on" if pipe.faults.active() else "off",
    }

    results = []
    for it in paced(items, max_rpm):
        t0 = time.perf_counter()
        try:
            resp = pipe.answer(it["question"]).model_dump()
            results.append(ItemResult(it, True, resp, (time.perf_counter() - t0) * 1000))
        except Exception:
            results.append(ItemResult(it, False, None, (time.perf_counter() - t0) * 1000))
    return results, info


def run_http(
    items: list[dict], url: str, timeout: float, max_rpm: float | None = None
) -> tuple[list[ItemResult], dict]:
    import httpx

    with httpx.Client(base_url=url, timeout=timeout) as client:
        cfg = client.get("/v1/config").json()
        s = cfg["settings"]
        info = {
            "url": url,
            "release": s["release"],
            "retrieval_mode": s["retrieval_mode"],
            "llm_provider": s["llm_provider"],
            "llm_model": s.get("llm_model"),
        }
        results = []
        for it in paced(items, max_rpm):
            t0 = time.perf_counter()
            try:
                r = client.post("/v1/query", json={"question": it["question"]})
                ms = (time.perf_counter() - t0) * 1000
                results.append(
                    ItemResult(
                        it, r.status_code == 200, r.json() if r.status_code == 200 else None, ms
                    )
                )
            except httpx.HTTPError:
                results.append(ItemResult(it, False, None, (time.perf_counter() - t0) * 1000))
    return results, info


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="DocsQA eval gate")
    ap.add_argument("--golden", type=Path, default=Path("eval/golden.jsonl"))
    ap.add_argument("--thresholds", type=Path, default=Path("eval/thresholds.yaml"))
    ap.add_argument("--baseline", type=Path, default=None)
    ap.add_argument("--url", default=None, help="evaluate a running service instead")
    ap.add_argument("--timeout", type=float, default=30.0)
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument(
        "--max-rpm", type=float, default=None, help="cap questions per minute (LLM quota)"
    )
    ap.add_argument("--out", type=Path, default=Path("reports/eval.json"))
    ap.add_argument("--summary", type=Path, default=None, help="append markdown here")
    ap.add_argument("--write-baseline", type=Path, default=None)
    ap.add_argument("--no-gate", action="store_true", help="report only, always exit 0")
    args = ap.parse_args(argv)

    try:
        items = [json.loads(x) for x in args.golden.read_text().splitlines() if x.strip()]
        thresholds = yaml.safe_load(args.thresholds.read_text())
    except (OSError, json.JSONDecodeError, yaml.YAMLError) as exc:
        print(f"bad input: {exc}", file=sys.stderr)
        return 2
    items = items[: args.limit]
    baseline = None
    if args.baseline and args.baseline.exists():
        baseline = json.loads(args.baseline.read_text())["metrics"]

    t0 = time.perf_counter()
    if args.url:
        results, info = run_http(items, args.url, args.timeout, args.max_rpm)
    else:
        results, info = run_in_process(items, args.max_rpm)
    metrics = score(results)
    by_category = {
        cat: category_score([r for r in results if r.item.get("category") == cat])
        for cat in sorted({r.item.get("category") for r in results} - {None})
    }
    checks = gate(metrics, thresholds, baseline)
    passed = all(c["passed"] for c in checks)

    report = {
        "passed": passed,
        "config": info,
        "metrics": metrics,
        "by_category": by_category,
        "checks": checks,
        "seconds": round(time.perf_counter() - t0, 1),
        "failures": [
            {
                "id": r.item["id"],
                "question": r.item["question"],
                "expect_abstain": r.item["expect_abstain"],
                "abstained": r.response["abstained"] if r.ok else None,
                "top_sources": [s["chunk_id"] for s in r.response["sources"][:3]] if r.ok else None,
                "expected_chunk": r.item.get("expected_chunk"),
            }
            for r in results
            if not r.ok
            or r.response["abstained"] != r.item["expect_abstain"]
            or (
                not r.item["expect_abstain"]
                and r.item["expected_chunk"]
                not in [s["chunk_id"] for s in r.response["sources"][:5]]
            )
        ],
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2))
    md = markdown_summary(metrics, checks, info)
    print(md)
    if args.summary:
        with args.summary.open("a") as f:
            f.write(md + "\n")
    if args.write_baseline:
        args.write_baseline.write_text(
            json.dumps({"config": info, "metrics": metrics}, indent=2) + "\n"
        )
        print(f"baseline written to {args.write_baseline}")
    return 0 if passed or args.no_gate else 1


if __name__ == "__main__":
    sys.exit(main())
