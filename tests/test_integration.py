"""End-to-end over real models and an in-process Qdrant. Slow (downloads ~150 MB of models on
first run), so it is opt-in:  pytest -m integration"""

import pytest

from docsqa.config import Settings
from docsqa.ingest import ingest
from docsqa.retrieval import QdrantRetriever, make_client

pytestmark = pytest.mark.integration

ROWS = [
    {
        "id": "secret-0",
        "page_id": "secret",
        "url": "https://kubernetes.io/docs/secret/",
        "title": "Secrets",
        "text": "A Secret is an object that contains a small amount of "
        "sensitive data such as a password, a token, or a key.",
    },
    {
        "id": "pod-0",
        "page_id": "pod",
        "url": "https://kubernetes.io/docs/pod/",
        "title": "Pods",
        "text": "Pods are the smallest deployable units of computing that you "
        "can create and manage in Kubernetes.",
    },
    {
        "id": "drain-0",
        "page_id": "drain",
        "url": "https://kubernetes.io/docs/drain/",
        "title": "Safely Drain a Node",
        "text": "You can use kubectl drain to safely evict all of "
        "your pods from a node before you perform maintenance on the node.",
    },
]


@pytest.fixture(scope="module")
def retriever():
    s = Settings(
        qdrant_url=":memory:", collection="test", candidates_k=3, prefetch_k=3, _env_file=None
    )
    client = make_client(s)
    r = QdrantRetriever(s, client=client)
    assert ingest(ROWS, s, client=client, model_store=r.models, log=lambda *_: None) == 3
    return r


@pytest.mark.parametrize(
    "question,expected",
    [
        ("Where should I store a password or token?", "secret-0"),
        ("How do I evict pods before node maintenance?", "drain-0"),
        ("smallest deployable unit", "pod-0"),
    ],
)
def test_hybrid_rerank_finds_right_chunk(retriever, question, expected):
    res = retriever.search(question, 3)
    assert res.passages[0].chunk_id == expected
    # the right passage clearly beats the unrelated ones
    assert res.passages[0].rerank_score > res.passages[1].rerank_score + 3


def test_off_topic_scores_low(retriever):
    res = retriever.search("Give me a recipe for chocolate chip cookies", 2)
    assert res.passages[0].rerank_score < -6  # far below the 0.0 abstain threshold
    assert retriever.ready()[0]
