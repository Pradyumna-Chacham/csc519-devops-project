"""Request/response models for the HTTP API, plus the internal Passage type."""

from dataclasses import dataclass, field

from pydantic import BaseModel, Field


@dataclass
class Passage:
    """One retrieved chunk of documentation."""

    chunk_id: str
    page_id: str
    title: str
    url: str
    section: str
    text: str
    page_kind: str = ""
    score: float = 0.0  # first-stage score (cosine, BM25 or RRF, depending on mode)
    rerank_score: float | None = None


@dataclass
class Retrieval:
    passages: list[Passage]
    timings_ms: dict[str, float] = field(default_factory=dict)


class QueryRequest(BaseModel):
    question: str = Field(min_length=1, max_length=1000)
    top_k: int | None = Field(default=None, ge=1, le=20)


class Source(BaseModel):
    n: int  # the number used for [n] citations in the answer
    chunk_id: str
    title: str
    url: str
    section: str
    score: float
    rerank_score: float | None = None


class QueryResponse(BaseModel):
    answer: str
    abstained: bool
    # "generated", "extractive", "extractive_fallback" (LLM failed), or "abstained"
    mode: str
    citations: list[int]  # source numbers actually cited in the answer
    sources: list[Source]  # retrieved passages, best first
    release: str
    variant: str
    timings_ms: dict[str, float]
    usage: dict[str, int] = Field(default_factory=dict)
