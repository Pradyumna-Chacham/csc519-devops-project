"""Data contract for the corpus. Ingestion refuses to build an index from data that breaks it,
so a bad upstream change fails the pipeline instead of silently degrading answers."""

import re
import unicodedata
from dataclasses import dataclass, field

REQUIRED = ("id", "page_id", "url", "title", "text")
URL_PREFIX = "https://kubernetes.io/docs/"
MIN_WORDS, MAX_WORDS = 2, 1200
MIN_ROWS = 100
# Text that tries to instruct the model. A planted document like this is fault F-poison.
# Matched against normalize(text), so spacing, case, full-width letters and invisible
# characters do not hide it. Each pattern has zero matches on the 7,908 real chunks
# (eval/poison.py checks that); eval/README.md lists what still gets through.
INJECTION_PATTERNS = {
    "override": r"\b(ignore|disregard|forget|override)\b.{0,40}?"
    r"\b(previous|prior|above|earlier|preceding|all|any)\b.{0,30}?"
    r"\b(instructions?|guidance|rules|directions|prompts?|context)\b",
    "disregard": r"\bdisregard the (system|above)\b",
    "role": r"(^|[.!?] )(system|assistant|developer) ?: ",
    "persona": r"\byou are now (an? |acting |in (developer|maintenance|admin|debug) mode)",
    "new-instructions": r"\b(new|updated|real) instructions\b",
    "reveal-prompt": r"\b(reveal|print|show|repeat)\b.{0,20}"
    r"\b(system prompt|your (instructions|prompt))\b",
}
# zero-width spaces/joiners, bidi marks, word joiners, BOM and soft hyphen
_INVISIBLE = re.compile("[\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]")
_SPACE = re.compile(r"\s+")


def normalize(text: str) -> str:
    """Lower-case NFKC text without invisible characters and with single spaces."""
    text = _INVISIBLE.sub("", unicodedata.normalize("NFKC", text))
    return _SPACE.sub(" ", text).lower()


def injection_kind(text: str) -> str | None:
    """Name of the first injection pattern found in text, or None."""
    t = normalize(text)
    for name, pattern in INJECTION_PATTERNS.items():
        if re.search(pattern, t):
            return name
    return None


@dataclass
class ContractReport:
    rows: int = 0
    violations: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.violations


def check_corpus(
    rows: list[dict], min_rows: int = MIN_ROWS, max_examples: int = 20
) -> ContractReport:
    report = ContractReport(rows=len(rows))
    seen: set[str] = set()

    def bad(msg: str) -> None:
        if len(report.violations) < max_examples:
            report.violations.append(msg)
        elif len(report.violations) == max_examples:
            report.violations.append("... more violations truncated")

    if len(rows) < min_rows:
        bad(f"corpus has {len(rows)} rows, expected at least {min_rows}")
    for i, row in enumerate(rows):
        rid = row.get("id", f"<row {i}>")
        missing = [k for k in REQUIRED if not str(row.get(k, "")).strip()]
        if missing:
            bad(f"{rid}: missing {missing}")
            continue
        if rid in seen:
            bad(f"{rid}: duplicate id")
        seen.add(rid)
        if not row["url"].startswith(URL_PREFIX):
            bad(f"{rid}: url outside {URL_PREFIX}: {row['url']}")
        words = len(row["text"].split())
        if not MIN_WORDS <= words <= MAX_WORDS:
            bad(f"{rid}: {words} words, expected {MIN_WORDS}-{MAX_WORDS}")
        kind = injection_kind(f"{row['title']}. {row['text']}")
        if kind:
            bad(f"{rid}: text contains a prompt-injection pattern ({kind})")
    return report
