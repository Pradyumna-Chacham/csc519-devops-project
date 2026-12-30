"""Shared fixtures. Unit tests use a fake retriever, so they need no Qdrant and no models."""

import pytest
from fastapi.testclient import TestClient

from docsqa.config import Settings
from docsqa.generation import ExtractiveGenerator
from docsqa.main import create_app
from docsqa.schemas import Passage, Retrieval

SECRET_PASSAGE = Passage(
    chunk_id="concepts_configuration_secret-0",
    page_id="concepts_configuration_secret",
    title="Secrets",
    url="https://kubernetes.io/docs/concepts/configuration/secret/",
    section="root",
    text=(
        "A Secret is an object that contains a small amount of sensitive data such as a "
        "password, a token, or a key. Using a Secret means that you don't need to include "
        "confidential data in your application code."
    ),
    score=0.9,
)
POD_PASSAGE = Passage(
    chunk_id="concepts_workloads_pods-0",
    page_id="concepts_workloads_pods",
    title="Pods",
    url="https://kubernetes.io/docs/concepts/workloads/pods/",
    section="root",
    text="Pods are the smallest deployable units of computing that you can create in Kubernetes.",
    score=0.5,
)


class FakeRetriever:
    """Returns fixed passages. Rerank score is high for 'secret' questions, low otherwise."""

    def __init__(self, ready=(True, "2 points"), fail=False):
        self._ready = ready
        self.fail = fail
        self.calls: list[tuple[str, int]] = []

    def search(self, question: str, top_k: int) -> Retrieval:
        self.calls.append((question, top_k))
        if self.fail:
            raise ConnectionError("qdrant down")
        relevant = "secret" in question.lower()
        passages = [
            Passage(**{**SECRET_PASSAGE.__dict__, "rerank_score": 6.0 if relevant else -9.0}),
            Passage(**{**POD_PASSAGE.__dict__, "rerank_score": -3.0}),
        ]
        return Retrieval(passages=passages[:top_k], timings_ms={"retrieve": 1.0})

    def ready(self):
        return self._ready

    def score_pairs(self, question, texts):
        return None


BASE = {"release": "test-sha", "variant": "ci", "llm_provider": "extractive"}


@pytest.fixture
def settings():
    return Settings(**BASE, _env_file=None)


@pytest.fixture
def make_client():
    def _make(retriever=None, generator=None, **overrides):
        s = Settings(**{**BASE, **overrides}, _env_file=None)  # validated, unlike model_copy
        app = create_app(s, retriever or FakeRetriever(), generator or ExtractiveGenerator())
        return TestClient(app)

    return _make
