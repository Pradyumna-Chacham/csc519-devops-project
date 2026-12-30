"""All runtime settings, read from environment variables (or a local .env file).

Every knob that can change answer quality lives here, so a release is fully described by
(image tag + these values). GET /v1/config reports them, minus secrets.
"""

from functools import lru_cache
from typing import Literal

from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", populate_by_name=True)

    # Release identity (set by the deploy pipeline; used as Prometheus labels).
    release: str = "dev"
    variant: Literal["stable", "canary", "staging", "dev", "ci"] = "dev"

    # Vector store. ":memory:" runs Qdrant in-process (tests only).
    qdrant_url: str = "http://localhost:6333"
    qdrant_api_key: SecretStr | None = None
    collection: str = "k8s_docs_v1"

    # Models (all run on CPU through fastembed / ONNX).
    dense_model: str = "BAAI/bge-small-en-v1.5"
    sparse_model: str = "Qdrant/bm25"
    rerank_model: str = "Xenova/ms-marco-MiniLM-L-6-v2"

    # Retrieval.
    retrieval_mode: Literal["dense", "sparse", "hybrid", "hybrid_rerank"] = "hybrid_rerank"
    prefetch_k: int = 30  # candidates from each of dense and sparse search
    candidates_k: int = 15  # sent to the reranker; 15 matched 30 on quality at half the latency
    top_k: int = 6  # passages kept for the answer
    # Abstain when the best reranker score is below this (ms-marco logits). At 0.0 the
    # service answers 99.7% of the 745 bench eval questions and refuses 19/20 of the golden
    # set's off-topic/injection questions; see eval/README.md. hybrid_rerank mode only.
    abstain_threshold: float = 0.0

    # Capacity. Each request runs ONNX models; unbounded concurrency got the container
    # OOM-killed at 4 rps (see docs/qa-service.md, section 6). Requests beyond max_inflight
    # wait up to queue_timeout_s, then get a fast 503 ("overloaded") instead of piling up.
    max_inflight: int = 2
    # ONNX Runtime threads per model. None = CPUs available to this container (cgroup quota),
    # not the host's core count: 12 threads under a 2-CPU quota made each query take ~11 s.
    onnx_threads: int | None = None
    queue_timeout_s: float = 5.0
    rerank_batch_size: int = 8

    # Generation.
    # gemini and mistral both go through their OpenAI-compatible /chat/completions endpoint.
    llm_provider: Literal["extractive", "gemini", "mistral"] = "extractive"
    llm_api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("LLM_API_KEY", "GEMINI_API_KEY", "MISTRAL_API_KEY"),
    )
    llm_model: str | None = None  # None = the provider's default in LLM_DEFAULTS
    llm_base_url: str | None = None
    # Sent as reasoning_effort. Thinking tokens are billed as output and add seconds of latency,
    # and the answers here are short extractions, so the lowest setting a model accepts is best.
    llm_reasoning_effort: str | None = None
    llm_timeout_s: float = 20.0
    llm_max_tokens: int = 400
    prompt_version: str = "v2"

    # Fault injection (chaos experiments). All off by default.
    fault_latency_ms: int = 0
    fault_error_rate: float = 0.0
    fault_drop_citations: bool = False
    fault_top_k: int | None = None
    # Enables POST /admin/faults when set. Leave empty in production-like runs.
    admin_token: SecretStr | None = None

    @field_validator("qdrant_api_key", "llm_api_key", "admin_token", "fault_top_k", mode="before")
    @classmethod
    def _empty_is_unset(cls, v):
        # Compose passes unset variables as "", which must not count as a configured secret
        # (an empty ADMIN_TOKEN would otherwise enable /admin/faults with an empty password).
        return None if v == "" else v

    def public_dict(self) -> dict:
        """Settings safe to show over the API (no secrets)."""
        data = self.model_dump(exclude={"qdrant_api_key", "llm_api_key", "admin_token"})
        data["llm_api_key_set"] = self.llm_api_key is not None
        data["llm_model"], data["llm_base_url"] = self.llm_endpoint()
        data["llm_reasoning_effort"] = self.llm_reasoning()
        return data

    def llm_endpoint(self) -> tuple[str, str]:
        """(model, base URL) for the configured provider, with the provider's defaults."""
        model, url, _ = LLM_DEFAULTS.get(self.llm_provider, ("none", "", None))
        return self.llm_model or model, self.llm_base_url or url

    def llm_reasoning(self) -> str | None:
        """reasoning_effort to send: the setting, else the provider's default."""
        return self.llm_reasoning_effort or LLM_DEFAULTS.get(self.llm_provider, (0, 0, None))[2]


# provider -> (default model, OpenAI-compatible base URL, default reasoning_effort).
# Gemini settings were picked by the comparison in eval/README.md (#12).
LLM_DEFAULTS = {
    "gemini": (
        "gemini-3.5-flash-lite",
        "https://generativelanguage.googleapis.com/v1beta/openai/",
        "minimal",
    ),
    "mistral": ("mistral-small-latest", "https://api.mistral.ai/v1", None),
}


@lru_cache
def get_settings() -> Settings:
    return Settings()
