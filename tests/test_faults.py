import random
import time

import pytest

from docsqa.config import Settings
from docsqa.faults import FaultInjector, InjectedFault


def test_error_rate_one_returns_500(make_client):
    with make_client(fault_error_rate=1.0) as c:
        r = c.post("/v1/query", json={"question": "secret?"})
        metrics = c.get("/metrics").text
    assert r.status_code == 500
    assert r.json() == {"error": "injected_fault"}
    assert 'status="500"' in metrics


def test_drop_citations_fault(make_client):
    with make_client(fault_drop_citations=True) as c:
        body = c.post("/v1/query", json={"question": "What is a Secret?"}).json()
        metrics = c.get("/metrics").text
    assert body["citations"] == []
    assert "[1]" not in body["answer"]
    assert "docsqa_citations_missing_total" in metrics


def test_top_k_fault_caps_retrieval(make_client):
    from conftest import FakeRetriever

    fake = FakeRetriever()
    with make_client(retriever=fake, fault_top_k=1) as c:
        c.post("/v1/query", json={"question": "secret?"})
    assert fake.calls[-1][1] == 1


def test_latency_fault_adds_delay(make_client):
    with make_client(fault_latency_ms=150) as c:
        t0 = time.perf_counter()
        c.post("/v1/query", json={"question": "secret?"})
    assert time.perf_counter() - t0 >= 0.15


def test_error_rate_is_probabilistic():
    inj = FaultInjector(Settings(fault_error_rate=0.3, _env_file=None), rng=random.Random(0))
    errors = 0
    for _ in range(1000):
        try:
            inj.before_request()
        except InjectedFault:
            errors += 1
    assert 250 < errors < 350


def test_admin_endpoint_disabled_without_token(make_client):
    with make_client() as c:
        assert c.post("/admin/faults", json={"error_rate": 1}).status_code == 404


def test_admin_endpoint_requires_token_and_updates(make_client):
    with make_client(admin_token="s3cret") as c:
        assert c.post("/admin/faults", json={"error_rate": 1}).status_code == 403
        wrong = {"x-admin-token": "s3creT"}
        assert c.post("/admin/faults", json={"error_rate": 1}, headers=wrong).status_code == 403
        r = c.post("/admin/faults", json={"error_rate": 1.0}, headers={"x-admin-token": "s3cret"})
        assert r.status_code == 200 and r.json()["error_rate"] == 1.0
        assert c.post("/v1/query", json={"question": "secret?"}).status_code == 500
        c.post("/admin/faults", json={"error_rate": 0.0}, headers={"x-admin-token": "s3cret"})
        assert c.post("/v1/query", json={"question": "secret?"}).status_code == 200


def test_unknown_fault_rejected():
    inj = FaultInjector(Settings(_env_file=None))
    with pytest.raises(ValueError):
        inj.update(nope=1)


def test_empty_admin_token_keeps_endpoint_disabled(make_client):
    with make_client(admin_token="", llm_api_key="") as c:
        assert (
            c.post(
                "/admin/faults", json={"error_rate": 1}, headers={"x-admin-token": ""}
            ).status_code
            == 404
        )
        assert c.get("/v1/config").json()["settings"]["llm_api_key_set"] is False


def test_snapshot_is_a_copy():
    inj = FaultInjector(Settings(_env_file=None))
    snap = inj.snapshot()
    snap.error_rate = 1.0
    assert inj.snapshot().error_rate == 0.0
    assert inj.update(latency_ms=5).latency_ms == 5
    assert inj.snapshot().latency_ms == 5
