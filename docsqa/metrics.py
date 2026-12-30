"""Prometheus metrics. Every series carries release and variant labels so the canary
analysis can compare stable and canary from the same Prometheus."""

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

LATENCY_BUCKETS = (0.05, 0.1, 0.25, 0.5, 0.75, 1, 1.5, 2, 3, 5, 8, 13, 20)


class Metrics:
    def __init__(self, release: str, variant: str, registry: CollectorRegistry | None = None):
        self.registry = registry or CollectorRegistry()
        self.labels = {"release": release, "variant": variant}
        lbl = ["release", "variant"]
        r = self.registry

        self.build_info = Gauge(
            "docsqa_build_info",
            "Static build/config info",
            lbl + ["retrieval_mode", "llm_provider", "llm_model", "prompt_version"],
            registry=r,
        )
        self.requests = Counter(
            "docsqa_requests_total",
            "Query requests by HTTP status and outcome",
            lbl + ["status", "outcome"],
            registry=r,
        )
        self.latency = Histogram(
            "docsqa_request_latency_seconds",
            "End-to-end /v1/query latency",
            lbl,
            buckets=LATENCY_BUCKETS,
            registry=r,
        )
        self.stage_latency = Histogram(
            "docsqa_stage_latency_seconds",
            "Latency per pipeline stage",
            lbl + ["stage"],
            buckets=LATENCY_BUCKETS,
            registry=r,
        )
        self.llm_fallbacks = Counter(
            "docsqa_llm_fallback_total",
            "Answers served by the extractive fallback because the LLM call failed",
            lbl,
            registry=r,
        )
        self.citations_missing = Counter(
            "docsqa_citations_missing_total",
            "Non-abstained answers that cite no source",
            lbl,
            registry=r,
        )
        self.tokens = Counter(
            "docsqa_llm_tokens_total", "LLM tokens used", lbl + ["kind"], registry=r
        )
        self.top_rerank_score = Histogram(
            "docsqa_top_rerank_score",
            "Best reranker score per query (drift signal for retrieval quality)",
            lbl,
            buckets=(-12, -10, -8, -6, -4, -2, 0, 2, 4, 6, 8, 10),
            registry=r,
        )
        # Export the rare-event counters at 0 from startup: Prometheus increase() needs a sample
        # before the first event, or a fresh canary's first fallback is never counted.
        self.llm_fallbacks.labels(**self.labels)
        self.citations_missing.labels(**self.labels)

    def observe_request(self, status: int, outcome: str, seconds: float) -> None:
        self.requests.labels(**self.labels, status=str(status), outcome=outcome).inc()
        self.latency.labels(**self.labels).observe(seconds)

    def observe_stage(self, stage: str, ms: float) -> None:
        self.stage_latency.labels(**self.labels, stage=stage).observe(ms / 1000)
