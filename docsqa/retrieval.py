"""Hybrid retrieval over Qdrant: dense (bge-small) + sparse (BM25), fused with
reciprocal rank fusion, then reordered by a cross-encoder.

This follows Qdrant's standard "hybrid search with FastEmbed" recipe:
https://qdrant.tech/documentation/beginner-tutorials/hybrid-search-fastembed/

Why each stage exists:
- Dense vectors match meaning ("remove a node safely" ~ "kubectl drain").
- BM25 matches exact tokens that embeddings blur (`--dry-run=server`, `PodDisruptionBudget`).
- RRF merges the two ranked lists without having to calibrate their score scales.
- The cross-encoder reads question and passage together, which is slower but much more
  precise, so it only runs on the ~30 fused candidates. Its top score also tells us when
  nothing relevant was found (abstention).
"""

import math
import os
import time
import uuid
from pathlib import Path
from typing import Protocol

from qdrant_client import QdrantClient, models

from docsqa.config import Settings
from docsqa.schemas import Passage, Retrieval

DENSE = "dense"
SPARSE = "sparse"
_NAMESPACE = uuid.UUID("6f1c7f8e-6a35-4c55-8f0a-5d0c2b7d9e11")


def point_id(chunk_id: str) -> str:
    """Stable Qdrant point id for a chunk, so re-ingesting overwrites instead of duplicating."""
    return str(uuid.uuid5(_NAMESPACE, chunk_id))


def passage_text(title: str, text: str) -> str:
    """Text that gets embedded, indexed and reranked. The page title adds useful context."""
    return f"{title}\n{text}"


def make_client(settings: Settings) -> QdrantClient:
    if settings.qdrant_url == ":memory:":
        return QdrantClient(location=":memory:")
    key = settings.qdrant_api_key.get_secret_value() if settings.qdrant_api_key else None
    return QdrantClient(url=settings.qdrant_url, api_key=key, timeout=10)


class Retriever(Protocol):
    def search(self, question: str, top_k: int) -> Retrieval: ...
    def ready(self) -> tuple[bool, str]: ...
    def score_pairs(self, question: str, texts: list[str]) -> list[float] | None: ...


def available_cpus(cgroup_cpu_max: Path = Path("/sys/fs/cgroup/cpu.max")) -> int:
    """CPUs this process may actually use: the cgroup v2 quota if set (docker --cpus,
    Kubernetes limits), else the affinity mask, else os.cpu_count()."""
    try:
        quota, period = cgroup_cpu_max.read_text().split()[:2]
        if quota != "max":
            return max(1, math.ceil(int(quota) / int(period)))
    except (OSError, ValueError):
        pass
    try:
        return max(1, len(os.sched_getaffinity(0)))
    except AttributeError:  # macOS
        return os.cpu_count() or 1


class Models:
    """Lazily loaded fastembed models (loading takes a few seconds; do it once)."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.threads = settings.onnx_threads or available_cpus()
        self._dense = self._sparse = self._rerank = None

    @property
    def dense(self):
        if self._dense is None:
            from fastembed import TextEmbedding

            self._dense = TextEmbedding(self.settings.dense_model, threads=self.threads)
        return self._dense

    @property
    def sparse(self):
        if self._sparse is None:
            from fastembed import SparseTextEmbedding

            self._sparse = SparseTextEmbedding(self.settings.sparse_model, threads=self.threads)
        return self._sparse

    @property
    def rerank(self):
        if self._rerank is None:
            from fastembed.rerank.cross_encoder import TextCrossEncoder

            self._rerank = TextCrossEncoder(self.settings.rerank_model, threads=self.threads)
        return self._rerank

    def warmup(self) -> None:
        mode = self.settings.retrieval_mode
        if mode in ("dense", "hybrid", "hybrid_rerank"):
            _ = self.dense
        if mode in ("sparse", "hybrid", "hybrid_rerank"):
            _ = self.sparse
        _ = self.rerank  # also used by the extractive generator


class QdrantRetriever:
    def __init__(
        self,
        settings: Settings,
        client: QdrantClient | None = None,
        model_store: Models | None = None,
    ):
        self.s = settings
        self.client = client or make_client(settings)
        self.models = model_store or Models(settings)

    # --- health -----------------------------------------------------------------------
    def ready(self) -> tuple[bool, str]:
        try:
            if not self.client.collection_exists(self.s.collection):
                return False, f"collection {self.s.collection} missing"
            count = self.client.count(self.s.collection, exact=False).count
            if count == 0:
                return False, f"collection {self.s.collection} is empty"
            return True, f"{count} points"
        except Exception as exc:  # network errors, auth errors, ...
            return False, f"qdrant unreachable: {exc.__class__.__name__}"

    # --- search -----------------------------------------------------------------------
    def _dense_query(self, question: str) -> list[float]:
        return next(iter(self.models.dense.query_embed(question))).tolist()

    def _sparse_query(self, question: str) -> models.SparseVector:
        emb = next(iter(self.models.sparse.query_embed(question)))
        return models.SparseVector(indices=emb.indices.tolist(), values=emb.values.tolist())

    def _first_stage(self, question: str, limit: int) -> list[Passage]:
        mode = self.s.retrieval_mode
        if mode == "dense":
            res = self.client.query_points(
                self.s.collection,
                query=self._dense_query(question),
                using=DENSE,
                limit=limit,
                with_payload=True,
            )
        elif mode == "sparse":
            res = self.client.query_points(
                self.s.collection,
                query=self._sparse_query(question),
                using=SPARSE,
                limit=limit,
                with_payload=True,
            )
        else:
            res = self.client.query_points(
                self.s.collection,
                prefetch=[
                    models.Prefetch(
                        query=self._dense_query(question), using=DENSE, limit=self.s.prefetch_k
                    ),
                    models.Prefetch(
                        query=self._sparse_query(question), using=SPARSE, limit=self.s.prefetch_k
                    ),
                ],
                query=models.FusionQuery(fusion=models.Fusion.RRF),
                limit=limit,
                with_payload=True,
            )
        return [_to_passage(p) for p in res.points]

    def score_pairs(self, question: str, texts: list[str]) -> list[float]:
        scores = self.models.rerank.rerank(question, texts, batch_size=self.s.rerank_batch_size)
        return [float(x) for x in scores]

    def search(self, question: str, top_k: int) -> Retrieval:
        timings: dict[str, float] = {}
        t0 = time.perf_counter()
        rerank = self.s.retrieval_mode == "hybrid_rerank"
        limit = max(self.s.candidates_k, top_k) if rerank else top_k
        passages = self._first_stage(question, limit)
        timings["retrieve"] = (time.perf_counter() - t0) * 1000

        if rerank and passages:
            t1 = time.perf_counter()
            scores = self.score_pairs(question, [passage_text(p.title, p.text) for p in passages])
            for p, s in zip(passages, scores, strict=True):
                p.rerank_score = s
            passages.sort(key=lambda p: p.rerank_score, reverse=True)
            timings["rerank"] = (time.perf_counter() - t1) * 1000
        return Retrieval(passages=passages[:top_k], timings_ms=timings)


def _to_passage(point) -> Passage:
    pl = point.payload or {}
    return Passage(
        chunk_id=pl.get("chunk_id", ""),
        page_id=pl.get("page_id", ""),
        title=pl.get("title", ""),
        url=pl.get("url", ""),
        section=pl.get("section", ""),
        text=pl.get("text", ""),
        page_kind=pl.get("page_kind", ""),
        score=float(point.score),
    )
