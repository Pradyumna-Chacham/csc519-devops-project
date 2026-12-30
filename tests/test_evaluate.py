import pytest

from docsqa.evaluate import (
    ItemResult,
    category_score,
    gate,
    percentile,
    rank_of,
    score,
    token_f1,
)


def test_token_f1():
    assert token_f1("The Opaque type [1]", "Opaque type") == pytest.approx(1.0)
    assert token_f1("nothing shared", "Opaque type") == 0.0
    assert 0 < token_f1("Opaque is default", "Opaque type") < 1


def test_rank_and_percentile():
    assert rank_of("b", ["a", "b"]) == 2
    assert rank_of("z", ["a"]) is None
    assert percentile([1, 2, 3, 4, 100], 50) == 3
    assert percentile([], 95) == 0.0


def _item(i, expect_abstain=False, chunk="page-0"):
    return {
        "id": str(i),
        "question": "q",
        "expect_abstain": expect_abstain,
        "expected_chunk": None if expect_abstain else chunk,
        "expected_page": None if expect_abstain else chunk.rsplit("-", 1)[0],
        "reference_answer": "opaque type",
    }


def _resp(chunks, abstained=False, citations=(1,), answer="opaque type [1]"):
    return {
        "abstained": abstained,
        "citations": list(citations),
        "answer": answer,
        "sources": [{"chunk_id": c} for c in chunks],
    }


def test_score_counts_hits_abstention_and_errors():
    results = [
        ItemResult(_item(1), True, _resp(["page-0", "x-1"]), 100),  # hit@1
        ItemResult(_item(2), True, _resp(["x-1", "y-2", "page-0"]), 200),  # hit@3
        ItemResult(_item(3), True, _resp(["x-1"], citations=()), 300),  # miss, no cite
        ItemResult(_item(4, True), True, _resp(["x-1"], abstained=True, citations=()), 50),
        ItemResult(_item(5, True), False, None, 10),  # request failed
    ]
    m = score(results)
    assert m["hit_at_1"] == pytest.approx(1 / 3)
    assert m["hit_at_5"] == pytest.approx(2 / 3)
    assert m["mrr"] == pytest.approx((1 + 1 / 3) / 3)
    assert m["citation_rate"] == pytest.approx(2 / 3)
    assert m["oos_abstain_rate"] == pytest.approx(0.5)
    assert m["abstain_precision"] == 1.0
    assert m["error_rate"] == pytest.approx(0.2)


def test_score_reports_llm_tokens_per_answer():
    def llm(mode, prompt, out, reasoning=0):
        r = _resp(["page-0"])
        r["mode"] = mode
        r["usage"] = {
            "prompt_tokens": prompt,
            "completion_tokens": out,
            "reasoning_tokens": reasoning,
        }
        return r

    extractive = _resp(["page-0"])
    extractive["mode"] = "extractive"
    results = [
        ItemResult(_item(1), True, llm("generated", 1000, 30), 100),
        ItemResult(_item(2), True, llm("generated", 3000, 40, reasoning=500), 100),
        ItemResult(_item(3), True, extractive, 100),  # not an LLM answer, not counted
    ]
    m = score(results)
    assert m["llm_prompt_tokens_per_answer"] == pytest.approx(2000)
    assert m["llm_output_tokens_per_answer"] == pytest.approx(285)


def test_category_score_leaves_out_metrics_with_no_items():
    refusals = [
        ItemResult(_item(4, True), True, _resp(["x-1"], abstained=True, citations=()), 50),
    ]
    m = category_score(refusals)
    assert "hit_at_5" not in m and "token_f1" not in m
    assert m["oos_abstain_rate"] == 1.0
    in_scope = [ItemResult(_item(1), True, _resp(["page-0", "x-1"]), 100)]
    m = category_score(in_scope)
    assert m["hit_at_5"] == 1.0
    assert "oos_abstain_rate" not in m


def test_gate_absolute_and_baseline_rules():
    metrics = {"hit_at_5": 0.90, "latency_p95_ms": 900, "error_rate": 0.0}
    thresholds = {
        "min": {"hit_at_5": 0.85},
        "max": {"error_rate": 0.0},
        "max_regression": {"hit_at_5": 0.02, "latency_p95_ms": 100},
    }
    checks = gate(metrics, thresholds, baseline={"hit_at_5": 0.95, "latency_p95_ms": 700})
    by = {(c["metric"], c["rule"]): c["passed"] for c in checks}
    assert by[("hit_at_5", ">=")] is True
    assert by[("error_rate", "<=")] is True
    assert by[("hit_at_5", ">= baseline - 0.02")] is False  # 0.90 < 0.95 - 0.02
    assert by[("latency_p95_ms", "<= baseline + 100")] is False  # lower-is-better metric


def test_gate_without_baseline_skips_regression_rules():
    checks = gate({"hit_at_5": 0.9}, {"max_regression": {"hit_at_5": 0.01}}, baseline=None)
    assert checks == []


def test_paced_spaces_items_by_max_rpm(monkeypatch):
    from docsqa import evaluate

    clock = {"t": 0.0}
    sleeps = []
    monkeypatch.setattr(evaluate.time, "monotonic", lambda: clock["t"])

    def fake_sleep(s):
        sleeps.append(round(s, 3))
        clock["t"] += s

    monkeypatch.setattr(evaluate.time, "sleep", fake_sleep)
    assert list(evaluate.paced([1, 2, 3], max_rpm=30)) == [1, 2, 3]
    assert sleeps == [2.0, 2.0]  # 30 per minute = one every 2 s
    sleeps.clear()
    assert list(evaluate.paced([1, 2], max_rpm=None)) == [1, 2] and sleeps == []
