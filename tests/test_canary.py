import importlib.util
import sys
from argparse import Namespace
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "canary", Path(__file__).parents[1] / "deploy" / "canary.py"
)
canary = importlib.util.module_from_spec(spec)
spec.loader.exec_module(canary)

ARGS = Namespace(
    min_requests=5,
    max_error_rate=0.02,
    max_fallback_rate=0.2,
    max_uncited_rate=0.25,
    max_extra_latency=2.0,
    max_p95=6.0,
)


def fake_prom(monkeypatch, **values):
    """Answer each gate query from a dict keyed by what the query is about."""

    def prom_value(prom, query):
        if query.startswith("up{"):
            return values.get("up", 1)
        if "llm_fallback" in query:
            return values.get("fallbacks")
        if "citations_missing" in query:
            return values.get("uncited")
        if "increase(" in query:
            return values.get("count", 20)
        if "status=~" in query:
            return values.get("error_rate", 0.0)
        return values["stable_p95" if '"stable"' in query else "canary_p95"]

    monkeypatch.setattr(canary, "prom_value", prom_value)


def good(**overrides):
    return {"canary_p95": 4.0, "stable_p95": 4.0, **overrides}


def test_no_canary_data_fails_request_count(monkeypatch):
    fake_prom(monkeypatch, **good(count=None))
    assert canary.check_gates("p", 60, ARGS) == ("request count", None, 5)


def test_error_rate_over_limit_fails(monkeypatch):
    fake_prom(monkeypatch, **good(error_rate=0.3))
    assert canary.check_gates("p", 60, ARGS) == ("error rate", 0.3, 0.02)


def test_llm_fallbacks_over_limit_fail(monkeypatch):
    fake_prom(monkeypatch, **good(count=10, fallbacks=3))
    assert canary.check_gates("p", 60, ARGS) == ("llm fallback rate", 0.3, 0.2)


def test_one_fallback_in_ten_and_no_llm_pass(monkeypatch):
    fake_prom(monkeypatch, **good(count=10, fallbacks=1))
    assert canary.check_gates("p", 60, ARGS) is None
    fake_prom(monkeypatch, **good(fallbacks=None))
    assert canary.check_gates("p", 60, ARGS) is None


def test_answers_without_citations_fail(monkeypatch):
    # the drop-citations chaos scenario: every answer uncited, fast and a 200
    fake_prom(monkeypatch, **good(count=8, uncited=8))
    assert canary.check_gates("p", 60, ARGS) == ("missing citations", 1.0, 0.25)


def test_few_uncited_answers_pass(monkeypatch):
    fake_prom(monkeypatch, **good(count=8, uncited=2))
    assert canary.check_gates("p", 60, ARGS) is None
    fake_prom(monkeypatch, **good(uncited=None))
    assert canary.check_gates("p", 60, ARGS) is None


def test_p95_over_stable_plus_extra_fails(monkeypatch):
    fake_prom(monkeypatch, canary_p95=7.0, stable_p95=4.0)
    assert canary.check_gates("p", 60, ARGS) == ("p95 latency", 7.0, 6.0)


def test_all_good_passes(monkeypatch):
    fake_prom(monkeypatch, **good())
    assert canary.check_gates("p", 60, ARGS) is None


def test_no_stable_data_uses_max_p95(monkeypatch):
    fake_prom(monkeypatch, canary_p95=6.5, stable_p95=None)
    assert canary.check_gates("p", 60, ARGS) == ("p95 latency", 6.5, 6.0)
    fake_prom(monkeypatch, canary_p95=5.5, stable_p95=None)
    assert canary.check_gates("p", 60, ARGS) is None


@pytest.fixture
def stack(monkeypatch, tmp_path):
    """Fake docker and nginx calls; `calls` records them in order."""
    calls = []
    env_file = tmp_path / ".env"
    env_file.write_text("STABLE_TAG=old\nOTHER=1\n")
    monkeypatch.setattr(canary, "ENV_FILE", env_file)
    monkeypatch.setattr(canary, "set_weights", lambda s, c: calls.append(f"weights {s} {c}"))
    monkeypatch.setattr(canary, "remove_canary", lambda: calls.append("remove canary"))
    monkeypatch.setattr(canary, "wait_healthy", lambda service, timeout: None)
    monkeypatch.setattr(canary, "compose", lambda *a, env=None: calls.append(" ".join(a)))
    monkeypatch.setattr(canary, "run_canary", lambda args, questions, result: None)
    monkeypatch.setattr(sys, "argv", ["canary.py", "--tag", "new"])
    return Namespace(calls=calls, env_file=env_file)


def test_failed_gate_sets_weights_before_removing_canary(monkeypatch, stack):
    def failing(args, questions, result):
        result["failed"] = ("error rate", 0.3, 0.02)

    monkeypatch.setattr(canary, "run_canary", failing)
    assert canary.main() == 1
    assert stack.calls == ["weights 100 0", "remove canary"]


def test_failed_promote_restores_old_tag_and_stable_before_rollback(monkeypatch, stack):
    tags_seen = []
    up_count = []

    def compose(*args, env=None):
        up_count.append(1)
        tags_seen.append(stack.env_file.read_text().splitlines()[0])

    def wait_healthy(service, timeout):
        if len(up_count) == 1:  # the first start, on the new tag, never gets healthy
            raise canary.SetupError("app-stable not healthy")

    monkeypatch.setattr(canary, "compose", compose)
    monkeypatch.setattr(canary, "wait_healthy", wait_healthy)
    assert canary.main() == 1
    assert tags_seen == ["STABLE_TAG=new", "STABLE_TAG=old"]
    assert stack.env_file.read_text() == "STABLE_TAG=old\nOTHER=1\n"
    assert stack.calls == ["weights 100 0", "remove canary"]


def test_unexpected_error_still_rolls_back(monkeypatch, stack):
    def broken(args, questions, result):
        raise KeyError("data")  # e.g. Prometheus answered with an error page

    monkeypatch.setattr(canary, "run_canary", broken)
    assert canary.main() == 1
    assert stack.calls == ["weights 100 0", "remove canary"]
