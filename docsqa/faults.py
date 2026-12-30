"""Fault injection for the chaos experiments (Pradyumna's area of depth).

Faults are set through FAULT_* environment variables when a candidate is deployed, or at
runtime through POST /admin/faults when ADMIN_TOKEN is set. Each fault maps to a failure a
real release could have:

    latency_ms       slow dependency / slow model           -> canary latency check
    error_rate       crashing code path                     -> canary error-rate check
    drop_citations   prompt change that loses citations     -> eval gate (citation rate)
    top_k            retrieval limit set too low            -> eval gate (Hit@5)

Data faults (a poisoned document, a broken corpus) are injected at ingest time instead;
see docsqa/contract.py and eval/README.md.
"""

import random
import threading
import time
from dataclasses import asdict, dataclass, replace

from docsqa.config import Settings


class InjectedFault(RuntimeError):
    """Raised on purpose by the error_rate fault."""


@dataclass
class FaultState:
    latency_ms: int = 0
    error_rate: float = 0.0
    drop_citations: bool = False
    top_k: int | None = None


class FaultInjector:
    def __init__(self, settings: Settings, rng: random.Random | None = None):
        self._lock = threading.Lock()
        self._rng = rng or random.Random()
        self.state = FaultState(
            latency_ms=settings.fault_latency_ms,
            error_rate=settings.fault_error_rate,
            drop_citations=settings.fault_drop_citations,
            top_k=settings.fault_top_k,
        )

    def update(self, **changes) -> FaultState:
        with self._lock:
            for key, value in changes.items():
                if not hasattr(self.state, key):
                    raise ValueError(f"unknown fault: {key}")
                setattr(self.state, key, value)
            return replace(self.state)

    def snapshot(self) -> FaultState:
        """Consistent copy of the faults, so a request never sees a half-applied update."""
        with self._lock:
            return replace(self.state)

    def as_dict(self) -> dict:
        return asdict(self.snapshot())

    def active(self) -> bool:
        return self.snapshot() != FaultState()

    def before_request(self) -> None:
        state = self.snapshot()
        if state.latency_ms > 0:
            time.sleep(state.latency_ms / 1000)
        if state.error_rate > 0 and self._rng.random() < state.error_rate:
            raise InjectedFault("injected error")

    def effective_top_k(self, requested: int) -> int:
        top_k = self.snapshot().top_k
        return min(requested, top_k) if top_k else requested
