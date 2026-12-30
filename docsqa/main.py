"""FastAPI app. Run with:  uvicorn docsqa.main:app --host 0.0.0.0 --port 8000"""

import hmac
import logging
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel

from docsqa.config import Settings, get_settings
from docsqa.faults import FaultInjector, InjectedFault
from docsqa.generation import build_generator
from docsqa.metrics import Metrics
from docsqa.pipeline import Pipeline
from docsqa.retrieval import QdrantRetriever, Retriever
from docsqa.schemas import QueryRequest, QueryResponse

INDEX_HTML = (Path(__file__).parent / "static" / "index.html").read_text(encoding="utf-8")

log = logging.getLogger("docsqa")


class FaultUpdate(BaseModel):
    latency_ms: int | None = None
    error_rate: float | None = None
    drop_citations: bool | None = None
    top_k: int | None = None


def create_app(
    settings: Settings | None = None, retriever: Retriever | None = None, generator=None
) -> FastAPI:
    """App factory. Tests pass fake retriever/generator; production builds the real ones."""
    s = settings or get_settings()
    metrics = Metrics(s.release, s.variant)
    faults = FaultInjector(s)
    state: dict = {}
    inflight = threading.BoundedSemaphore(s.max_inflight)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        r = retriever
        if r is None:
            r = QdrantRetriever(s)
            r.models.warmup()  # load ONNX models before taking traffic
        g = generator or build_generator(s, scorer=r.score_pairs)
        state["pipeline"] = Pipeline(s, r, g, faults, metrics)
        metrics.build_info.labels(
            **metrics.labels,
            retrieval_mode=s.retrieval_mode,
            llm_provider=s.llm_provider,
            llm_model=s.llm_endpoint()[0],
            prompt_version=s.prompt_version,
        ).set(1)
        log.info("docsqa ready: release=%s variant=%s", s.release, s.variant)
        yield

    app = FastAPI(title="DocsQA", version="0.1.0", lifespan=lifespan)
    app.state.metrics = metrics
    app.state.faults = faults

    @app.post("/v1/query", response_model=QueryResponse)
    def query(req: QueryRequest):
        t0 = time.perf_counter()
        if not inflight.acquire(timeout=s.queue_timeout_s):
            metrics.observe_request(503, "shed", time.perf_counter() - t0)
            return JSONResponse(
                status_code=503, content={"error": "overloaded"}, headers={"Retry-After": "1"}
            )
        try:
            resp = state["pipeline"].answer(req.question, req.top_k)
        except InjectedFault:
            metrics.observe_request(500, "error", time.perf_counter() - t0)
            return JSONResponse(status_code=500, content={"error": "injected_fault"})
        except Exception:
            log.exception("query failed")
            metrics.observe_request(503, "error", time.perf_counter() - t0)
            return JSONResponse(status_code=503, content={"error": "retrieval_unavailable"})
        finally:
            inflight.release()
        outcome = "abstained" if resp.abstained else "answered"
        metrics.observe_request(200, outcome, time.perf_counter() - t0)
        return resp

    @app.get("/", include_in_schema=False)
    def index():
        # a single static page that calls /v1/query; no build step, no external assets
        return HTMLResponse(INDEX_HTML)

    @app.get("/v1/config")
    def config():
        return {"settings": s.public_dict(), "faults": faults.as_dict()}

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz():
        if "pipeline" not in state:
            return JSONResponse(status_code=503, content={"ready": False, "detail": "starting"})
        ok, detail = state["pipeline"].retriever.ready()
        return JSONResponse(status_code=200 if ok else 503, content={"ready": ok, "detail": detail})

    @app.get("/metrics")
    def prometheus_metrics():
        return Response(generate_latest(metrics.registry), media_type=CONTENT_TYPE_LATEST)

    @app.post("/admin/faults")
    def set_faults(
        update: FaultUpdate, request: Request, x_admin_token: str | None = Header(default=None)
    ):
        if s.admin_token is None:
            raise HTTPException(404)
        expected = s.admin_token.get_secret_value().encode()
        if not hmac.compare_digest((x_admin_token or "").encode(), expected):
            raise HTTPException(403)
        changes = update.model_dump(exclude_unset=True)
        # null resets top_k (no limit); null for the others is ignored.
        changes = {k: v for k, v in changes.items() if v is not None or k == "top_k"}
        faults.update(**changes)
        log.warning("faults updated from %s: %s", request.client, faults.as_dict())
        return faults.as_dict()

    return app


app = create_app()
