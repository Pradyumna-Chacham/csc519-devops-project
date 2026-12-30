from conftest import FakeRetriever

from docsqa.prompts import ABSTAIN_TEXT


def test_answers_with_citations(make_client):
    with make_client() as c:
        r = c.post("/v1/query", json={"question": "What is a Kubernetes Secret?"})
    assert r.status_code == 200
    body = r.json()
    assert not body["abstained"]
    assert body["mode"] == "extractive"
    assert body["citations"] == [1]
    assert "[1]" in body["answer"]
    assert body["sources"][0]["chunk_id"] == "concepts_configuration_secret-0"
    assert body["release"] == "test-sha"


def test_abstains_when_rerank_score_low(make_client):
    with make_client() as c:
        body = c.post("/v1/query", json={"question": "Best cookie recipe?"}).json()
    assert body["abstained"] is True
    assert body["answer"] == ABSTAIN_TEXT
    assert body["citations"] == []
    assert body["sources"], "closest pages are still returned"


def test_rejects_bad_input(make_client):
    with make_client() as c:
        assert c.post("/v1/query", json={"question": ""}).status_code == 422
        assert c.post("/v1/query", json={"question": "x" * 1001}).status_code == 422
        assert c.post("/v1/query", json={"question": "q", "top_k": 0}).status_code == 422


def test_top_k_is_passed_to_retriever(make_client):
    fake = FakeRetriever()
    with make_client(retriever=fake) as c:
        c.post("/v1/query", json={"question": "secret?", "top_k": 1})
    assert fake.calls[-1][1] == 1


def test_retriever_down_returns_503(make_client):
    with make_client(retriever=FakeRetriever(fail=True)) as c:
        r = c.post("/v1/query", json={"question": "secret?"})
    assert r.status_code == 503


def test_health_and_readiness(make_client):
    with make_client() as c:
        assert c.get("/healthz").json() == {"status": "ok"}
        assert c.get("/readyz").status_code == 200
    with make_client(retriever=FakeRetriever(ready=(False, "collection missing"))) as c:
        r = c.get("/readyz")
        assert r.status_code == 503
        assert r.json()["detail"] == "collection missing"


def test_config_hides_secrets(make_client, settings):
    with make_client(llm_api_key="sk-super-secret", admin_token="tok") as c:
        text = c.get("/v1/config").text
    assert "sk-super-secret" not in text
    assert '"tok"' not in text
    assert '"llm_api_key_set":true' in text


def test_metrics_exposed_with_release_labels(make_client):
    with make_client() as c:
        c.post("/v1/query", json={"question": "What is a Secret?"})
        c.post("/v1/query", json={"question": "cookies"})
        text = c.get("/metrics").text
    assert (
        'docsqa_requests_total{outcome="answered",release="test-sha",status="200",variant="ci"} 1.0'
        in text
    )
    assert 'outcome="abstained"' in text
    assert "docsqa_request_latency_seconds_bucket" in text
    assert "docsqa_build_info" in text


def test_rare_event_counters_start_at_zero(make_client):
    with make_client() as c:
        text = c.get("/metrics").text
    assert 'docsqa_llm_fallback_total{release="test-sha",variant="ci"} 0.0' in text
    assert 'docsqa_citations_missing_total{release="test-sha",variant="ci"} 0.0' in text


def test_sheds_load_when_saturated(make_client):
    import threading

    gate = threading.Event()

    class SlowRetriever(FakeRetriever):
        def search(self, question, top_k):
            gate.wait(5)
            return super().search(question, top_k)

    with make_client(retriever=SlowRetriever(), max_inflight=1, queue_timeout_s=0.1) as c:
        t = threading.Thread(target=lambda: c.post("/v1/query", json={"question": "secret?"}))
        t.start()
        import time

        time.sleep(0.2)  # first request now holds the only slot
        r = c.post("/v1/query", json={"question": "secret?"})
        gate.set()
        t.join()
        metrics = c.get("/metrics").text
    assert r.status_code == 503 and r.json() == {"error": "overloaded"}
    assert 'outcome="shed"' in metrics


def test_index_page_is_served(make_client):
    with make_client() as c:
        r = c.get("/")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert 'fetch("v1/query"' in r.text  # relative URL, so it also works behind the proxy
    assert "<script src" not in r.text and "https://" not in r.text.split("<footer>")[0]
