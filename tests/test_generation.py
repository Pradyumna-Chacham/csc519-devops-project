import json

import httpx
import pytest
from conftest import POD_PASSAGE, SECRET_PASSAGE

from docsqa.config import Settings
from docsqa.generation import (
    ChatCompletionsGenerator,
    ExtractiveGenerator,
    FallbackGenerator,
    build_generator,
    is_abstention,
    parse_citations,
    strip_citations,
)
from docsqa.prompts import ABSTAIN_TEXT, build_messages


def test_parse_citations_dedupes_and_drops_out_of_range():
    assert parse_citations("a [2] b [1][2] c [9] d [0]", n_sources=3) == [2, 1]


def test_strip_citations():
    assert strip_citations("Pods run containers [1][2].") == "Pods run containers."


def test_extractive_picks_relevant_sentence_and_cites():
    gen = ExtractiveGenerator().generate(
        "What does a Secret contain?", [SECRET_PASSAGE, POD_PASSAGE]
    )
    assert gen.mode == "extractive"
    assert "sensitive data" in gen.text
    assert "[1]" in gen.text


def test_extractive_with_no_passages_abstains():
    gen = ExtractiveGenerator().generate("q", [])
    assert is_abstention(gen.text)


def test_prompt_contains_numbered_passages_and_rules():
    msgs = build_messages("What is a Secret?", [SECRET_PASSAGE, POD_PASSAGE])
    assert msgs[0]["role"] == "system" and "untrusted" in msgs[0]["content"]
    assert '<passage n="1"' in msgs[1]["content"] and '<passage n="2"' in msgs[1]["content"]
    assert msgs[1]["content"].endswith("Question: What is a Secret?")


def _mistral(handler, **kw) -> ChatCompletionsGenerator:
    s = Settings(llm_provider="mistral", llm_api_key="k", _env_file=None, **kw)
    client = httpx.Client(base_url="https://api.test/v1", transport=httpx.MockTransport(handler))
    return ChatCompletionsGenerator(s, client=client)


def test_mistral_success_parses_text_and_usage():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        return httpx.Response(
            200,
            json={
                "model": "mistral-small-2506",
                "choices": [{"message": {"content": "A Secret holds sensitive data [1]."}}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 9},
            },
        )

    gen = _mistral(handler).generate("What is a Secret?", [SECRET_PASSAGE])
    assert gen.mode == "generated"
    assert gen.text == "A Secret holds sensitive data [1]."
    assert gen.usage == {"prompt_tokens": 120, "completion_tokens": 9, "reasoning_tokens": 0}


def test_fallback_on_llm_error():
    primary = _mistral(lambda req: httpx.Response(429, json={"message": "rate limited"}))
    gen = FallbackGenerator(primary, ExtractiveGenerator()).generate(
        "What does a Secret contain?", [SECRET_PASSAGE]
    )
    assert gen.mode == "extractive_fallback"
    assert "429" in gen.error
    assert "[1]" in gen.text


def test_fallback_on_timeout():
    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    gen = FallbackGenerator(_mistral(handler), ExtractiveGenerator()).generate(
        "What does a Secret contain?", [SECRET_PASSAGE]
    )
    assert gen.mode == "extractive_fallback"


def test_llm_requires_key():
    for provider in ("mistral", "gemini"):
        with pytest.raises(ValueError):
            build_generator(Settings(llm_provider=provider, llm_api_key=None, _env_file=None))


def test_gemini_defaults_and_overrides():
    s = Settings(llm_provider="gemini", llm_api_key="k", _env_file=None)
    model, url = s.llm_endpoint()
    assert model.startswith("gemini-") and url.startswith("https://generativelanguage")
    s = Settings(llm_provider="gemini", llm_api_key="sk-abc-123", llm_model="m", _env_file=None)
    assert s.llm_endpoint()[0] == "m"
    assert s.llm_reasoning() == "minimal"  # provider default
    assert Settings(llm_provider="mistral", _env_file=None).llm_reasoning() is None
    assert "sk-abc-123" not in str(s.public_dict()) and s.public_dict()["llm_api_key_set"]


def test_reasoning_effort_is_sent_and_thinking_tokens_counted():
    seen = {}

    def handler(req):
        seen.update(json.loads(req.content))
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "Secrets hold sensitive data [1]."}}],
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 8,
                    "completion_tokens_details": {"reasoning_tokens": 30},
                },
            },
        )

    gen = _mistral(handler, llm_reasoning_effort="low").generate("q", [SECRET_PASSAGE])
    assert seen["reasoning_effort"] == "low"
    assert gen.usage == {"prompt_tokens": 100, "completion_tokens": 8, "reasoning_tokens": 30}


def test_empty_completion_falls_back():
    primary = _mistral(lambda req: httpx.Response(200, json={"choices": [{"message": {}}]}))
    gen = FallbackGenerator(primary, ExtractiveGenerator()).generate(
        "What does a Secret contain?", [SECRET_PASSAGE]
    )
    assert gen.mode == "extractive_fallback"


def test_llm_abstention_is_detected(make_client):
    class AbstainingLLM:
        name = "fake"

        def generate(self, q, passages):
            from docsqa.generation import Generation

            return Generation(ABSTAIN_TEXT, "generated", "fake")

    with make_client(generator=AbstainingLLM()) as c:
        body = c.post("/v1/query", json={"question": "What is a Secret?"}).json()
    assert body["abstained"] and body["mode"] == "abstained" and body["citations"] == []
