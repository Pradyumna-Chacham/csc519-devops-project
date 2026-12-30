"""The question-answering pipeline: retrieve -> abstain? -> generate -> cite."""

import time

from docsqa.config import Settings
from docsqa.faults import FaultInjector
from docsqa.generation import (
    is_abstention,
    parse_citations,
    strip_citations,
)
from docsqa.metrics import Metrics
from docsqa.prompts import ABSTAIN_TEXT
from docsqa.retrieval import Retriever
from docsqa.schemas import QueryResponse, Source


class Pipeline:
    def __init__(
        self,
        settings: Settings,
        retriever: Retriever,
        generator,
        faults: FaultInjector,
        metrics: Metrics,
    ):
        self.s = settings
        self.retriever = retriever
        self.generator = generator
        self.faults = faults
        self.metrics = metrics

    def should_abstain(self, top_rerank_score: float | None, n_passages: int) -> bool:
        if n_passages == 0:
            return True
        if top_rerank_score is None:  # no reranker in this mode -> no calibrated score
            return False
        return top_rerank_score < self.s.abstain_threshold

    def answer(self, question: str, top_k: int | None = None) -> QueryResponse:
        t0 = time.perf_counter()
        self.faults.before_request()
        k = self.faults.effective_top_k(top_k or self.s.top_k)

        retrieval = self.retriever.search(question, k)
        passages = retrieval.passages
        timings = dict(retrieval.timings_ms)
        for stage, ms in timings.items():
            self.metrics.observe_stage(stage, ms)

        top = passages[0].rerank_score if passages else None
        if top is not None:
            self.metrics.top_rerank_score.labels(**self.metrics.labels).observe(top)

        sources = [
            Source(
                n=n,
                chunk_id=p.chunk_id,
                title=p.title,
                url=p.url,
                section=p.section,
                score=round(p.score, 4),
                rerank_score=None if p.rerank_score is None else round(p.rerank_score, 4),
            )
            for n, p in enumerate(passages, start=1)
        ]

        if self.should_abstain(top, len(passages)):
            timings["total"] = (time.perf_counter() - t0) * 1000
            return QueryResponse(
                answer=ABSTAIN_TEXT,
                abstained=True,
                mode="abstained",
                citations=[],
                sources=sources,
                release=self.s.release,
                variant=self.s.variant,
                timings_ms=_round(timings),
            )

        t1 = time.perf_counter()
        gen = self.generator.generate(question, passages)
        timings["generate"] = (time.perf_counter() - t1) * 1000
        self.metrics.observe_stage("generate", timings["generate"])
        if gen.mode == "extractive_fallback":
            self.metrics.llm_fallbacks.labels(**self.metrics.labels).inc()
        for kind, n in gen.usage.items():
            self.metrics.tokens.labels(**self.metrics.labels, kind=kind).inc(n)

        text = gen.text
        if self.faults.snapshot().drop_citations:
            text = strip_citations(text)
        abstained = is_abstention(text)
        citations = [] if abstained else parse_citations(text, len(passages))
        if not abstained and not citations:
            self.metrics.citations_missing.labels(**self.metrics.labels).inc()

        timings["total"] = (time.perf_counter() - t0) * 1000
        return QueryResponse(
            answer=text,
            abstained=abstained,
            mode="abstained" if abstained else gen.mode,
            citations=citations,
            sources=sources,
            release=self.s.release,
            variant=self.s.variant,
            timings_ms=_round(timings),
            usage=gen.usage,
        )


def _round(d: dict[str, float]) -> dict[str, float]:
    return {k: round(v, 1) for k, v in d.items()}
