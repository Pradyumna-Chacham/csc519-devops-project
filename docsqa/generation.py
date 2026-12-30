"""Answer generators.

- ChatCompletionsGenerator: calls an OpenAI-compatible chat-completions API (Gemini or
  Mistral, needs LLM_API_KEY).
- ExtractiveGenerator: no LLM. Picks the best-matching sentences from the top passages and
  cites them. Used when no key is configured, and as the fallback when the LLM call fails.
- FallbackGenerator: tries the primary generator and falls back to extractive on error.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx

from docsqa.config import Settings
from docsqa.prompts import ABSTAIN_TEXT, build_messages
from docsqa.schemas import Passage

CITATION_RE = re.compile(r"\[(\d+)\]")
_SENT_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z`\"'(\[])")
_HEADING = re.compile(r"#{1,6}\s+")
_WORD = re.compile(r"[a-z0-9]+")

Scorer = Callable[[str, list[str]], list[float] | None]


@dataclass
class Generation:
    text: str
    mode: str  # "generated" | "extractive" | "extractive_fallback"
    model: str
    usage: dict[str, int] = field(default_factory=dict)
    error: str | None = None


def parse_citations(text: str, n_sources: int) -> list[int]:
    """Source numbers cited as [n], in order of first appearance, ignoring out-of-range ones."""
    seen: list[int] = []
    for m in CITATION_RE.finditer(text):
        n = int(m.group(1))
        if 1 <= n <= n_sources and n not in seen:
            seen.append(n)
    return seen


def strip_citations(text: str) -> str:
    return re.sub(r"\s*\[\d+\]", "", text)


def is_abstention(text: str) -> bool:
    return text.strip().lower().startswith(ABSTAIN_TEXT.lower()[:20])


class ExtractiveGenerator:
    name = "extractive"

    def __init__(self, scorer: Scorer | None = None, max_passages: int = 3, max_sentences: int = 2):
        self.scorer = scorer
        self.max_passages = max_passages
        self.max_sentences = max_sentences

    @staticmethod
    def split_sentences(text: str) -> list[str]:
        text = _HEADING.sub("", text)
        return [s.strip() for s in _SENT_SPLIT.split(text) if len(s.split()) >= 4]

    @staticmethod
    def _overlap(question: str, texts: list[str]) -> list[float]:
        q = set(_WORD.findall(question.lower()))
        return [len(q & set(_WORD.findall(t.lower()))) / (len(q) or 1) for t in texts]

    def generate(self, question: str, passages: list[Passage]) -> Generation:
        candidates: list[tuple[int, int, str]] = []  # (source n, position, sentence)
        for n, p in enumerate(passages[: self.max_passages], start=1):
            for i, s in enumerate(self.split_sentences(p.text)):
                candidates.append((n, i, s))
        if not candidates:
            return Generation(ABSTAIN_TEXT, "extractive", self.name)

        texts = [c[2] for c in candidates]
        scores = self.scorer(question, texts) if self.scorer else None
        # Cross-encoder logits: keep extra sentences only within 2 points of the best one.
        # Word overlap (0..1): keep those with at least 70% of the best overlap.
        if scores:
            keep = lambda s, top: s >= top - 2.0  # noqa: E731
        else:
            scores = self._overlap(question, texts)
            keep = lambda s, top: s >= 0.7 * top  # noqa: E731
        best = sorted(zip(scores, candidates, strict=True), key=lambda x: x[0], reverse=True)
        top = best[0][0]
        picked = [c for s, c in best[: self.max_sentences] if keep(s, top)]
        chosen = sorted(picked, key=lambda c: (c[0], c[1]))
        answer = " ".join(f"{s} [{n}]" for n, _, s in chosen)
        return Generation(answer, "extractive", self.name)


class ChatCompletionsGenerator:
    """Any OpenAI-compatible /chat/completions endpoint (Gemini, Mistral)."""

    def __init__(self, settings: Settings, client: httpx.Client | None = None):
        if settings.llm_api_key is None:
            raise ValueError(f"LLM_PROVIDER={settings.llm_provider} needs LLM_API_KEY")
        self.s = settings
        self.name = settings.llm_provider
        self.model, base_url = settings.llm_endpoint()
        self.client = client or httpx.Client(
            base_url=base_url,
            timeout=settings.llm_timeout_s,
            headers={"Authorization": f"Bearer {settings.llm_api_key.get_secret_value()}"},
        )

    def generate(self, question: str, passages: list[Passage]) -> Generation:
        payload = {
            "model": self.model,
            "messages": build_messages(question, passages),
            "temperature": 0.0,
            "max_tokens": self.s.llm_max_tokens,
        }
        if effort := self.s.llm_reasoning():
            payload["reasoning_effort"] = effort
        resp = self.client.post("chat/completions", json=payload)
        resp.raise_for_status()
        body = resp.json()
        text = (body["choices"][0]["message"].get("content") or "").strip()
        if not text:  # e.g. the whole token budget went to thinking
            raise ValueError("empty completion")
        usage = body.get("usage") or {}
        details = usage.get("completion_tokens_details") or {}
        return Generation(
            text=text,
            mode="generated",
            model=body.get("model", self.model),
            usage={
                "prompt_tokens": int(usage.get("prompt_tokens") or 0),
                "completion_tokens": int(usage.get("completion_tokens") or 0),
                # thinking tokens, billed as output; providers without thinking report none
                "reasoning_tokens": int(details.get("reasoning_tokens") or 0),
            },
        )


class FallbackGenerator:
    def __init__(self, primary, fallback: ExtractiveGenerator):
        self.primary = primary
        self.fallback = fallback
        self.name = primary.name

    def generate(self, question: str, passages: list[Passage]) -> Generation:
        try:
            return self.primary.generate(question, passages)
        except Exception as exc:  # timeouts, 4xx/5xx, bad JSON
            gen = self.fallback.generate(question, passages)
            gen.mode = "extractive_fallback"
            gen.error = f"{exc.__class__.__name__}: {exc}"[:200]
            return gen


def build_generator(settings: Settings, scorer: Scorer | None = None):
    extractive = ExtractiveGenerator(scorer=scorer)
    if settings.llm_provider != "extractive":
        return FallbackGenerator(ChatCompletionsGenerator(settings), extractive)
    return extractive
