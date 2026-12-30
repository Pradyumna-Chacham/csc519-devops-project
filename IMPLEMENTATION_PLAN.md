# Implementation plan: QA service side (Pradyumna)

Scope: the DocsQA service, the eval gate, and the chaos/fault experiments, as in the
proposal's "Stress and Chaos Testing" area. Staging, Ansible, canary routing and monitoring
dashboards are Supraj's side; the interfaces between the two are listed in section 4.

## 1. Objective

A small RAG service whose quality is measured on every PR (eval gate) and whose runtime
health can be judged per release (metrics with `release`/`variant` labels), plus a set of
injected faults with a record of which gate caught each one.

## 2. Decisions (made Nov 5, 2026)

| Decision | Choice | Why |
|---|---|---|
| Corpus + eval data | k8s-docs-rag-bench (CC BY 4.0), pinned revision | Ready chunks + 745 hand-checked eval Qs; no parser work |
| Vector store | Qdrant v1.20 (as in the proposal) | Dense + sparse + RRF in one service |
| Retrieval | bge-small dense + BM25 sparse, RRF, ms-marco MiniLM cross-encoder | Standard recipe; ablation shows each stage helps |
| Models runtime | fastembed / ONNX on CPU | No torch, small image, CPU-only VM |
| LLM | Gemini 3.5 Flash-Lite via its OpenAI-compatible HTTP API (no SDK), extractive fallback | Chosen in #12 (see eval/README.md); CI stays extractive |
| CI eval | In-process, extractive mode, deterministic | Free, no API key in PR checks |
| Repo | Python project at repo root; feature branch + PR | Git-hygiene grade |

## 3. Status

| # | Step | Status |
|---|---|---|
| 1 | Service skeleton: config, API, metrics, health/readiness | done, tested |
| 2 | Ingest + data contract + embedding cache | done, tested |
| 3 | Hybrid retrieval + rerank + abstention | done, evaluated |
| 4 | Generation: OpenAI-compatible LLM client + extractive fallback | done; live Gemini eval in #12 |
| 5 | Fault injection (env + admin endpoint) | done, tested |
| 6 | Golden set (100) + eval gate + baseline | done |
| 7 | CI workflow (lint, unit, eval gate, image build) | done; golden set skipped when its inputs did not change (#42) |
| 8 | Dockerfile (multi-stage, models baked in, non-root) | done, built and load-tested locally |
| 9 | Load shedding after OOM finding | done, tested |
| 10 | Live LLM eval (#12) | done; Gemini results, baseline and thresholds in eval/ |
| 11 | Chaos experiment runs against the canary (#13) | done; all ten scenarios run on staging Nov 23, results in docs/chaos.md |
| 12 | Final numbers on `qa_test` split for the report | done (#15, #12) |

## 4. Interfaces for the staging/canary side

- Image: `docker build -t docsqa:<sha> --build-arg GIT_SHA=<sha> .` Listens on 8000.
- Env: `QDRANT_URL`, `RELEASE` (image tag), `VARIANT` (`stable`/`canary`/`staging`),
  `LLM_PROVIDER` + `LLM_API_KEY` (secret, from the `GEMINI_API_KEY` GitHub secret), optional `ADMIN_TOKEN` (secret), `FAULT_*`.
- Probes: liveness `GET /healthz`, readiness `GET /readyz` (503 until the index is reachable).
- Index: one-shot `python -m docsqa.ingest --corpus /data/corpus.jsonl --cache-dir /data/cache`
  against the shared Qdrant before the first deploy. Stable and canary share it read-only.
- Canary signals (PromQL, per `variant`):
  - error rate: `sum(rate(docsqa_requests_total{status=~"5.."}[1m])) / sum(rate(docsqa_requests_total[1m]))`
  - p95 latency: `histogram_quantile(0.95, sum by (le) (rate(docsqa_request_latency_seconds_bucket[1m])))`
  - quality drift: `rate(docsqa_citations_missing_total[5m])`, `rate(docsqa_llm_fallback_total[5m])`
- Staging check: `python -m docsqa.evaluate --url http://<staging>:<port> --baseline eval/baseline.json`
- Traffic for canary analysis: `python scripts/loadgen.py --url ... --rps 1 --duration 300`

## 5. Testing

- Unit: `pytest -m "not integration"` (fake retriever, mocked HTTP for the LLM).
- Integration: `pytest -m integration` (real ONNX models, in-memory Qdrant).
- Gate: `python -m docsqa.evaluate --baseline eval/baseline.json`; fault runs in eval/README.md.
- Load: `scripts/loadgen.py` against the container with `--memory 2g --cpus 2`.

## 6. Remaining DevOps work (planned Nov 20, 2026)

Goal: finish the proposal's chaos testing ("for each fault, which gate caught it, how long
detection took and how many live requests hit the bad version"), ship the Gemini build through
the pipeline, and leave the docs ready for the final report (Nov 30).

### 6.1 Chaos runs against the canary (#13)

Faults reach a release candidate in two ways, and the runs use both:

- **Runtime faults** on the canary container (`release.sh` inputs `CANARY_FAULT_ERROR_RATE`,
  `CANARY_FAULT_LATENCY_MS`), plus killing the canary container mid-step.
- **Bad images**: a scenario image built `FROM docsqa:<stable>` with one `ENV` line, so the bug
  ships inside the release like a real regression and stays after promotion. This is the only
  way to test the staging eval, which runs after promotion.

| Scenario | How | Expected to be caught by |
|---|---|---|
| control | image identical to stable | nothing (promoted, eval passes) |
| errors-30 | 30% 5xx on the canary | canary error rate, 25% step |
| errors-5 | 5% 5xx | canary error rate (limit 2%) |
| latency-3s | +3 s per request | canary p95 (stable + 2 s), may slip through |
| latency-8s | +8 s per request | canary p95 |
| crash | `docker kill` the canary 60 s into the first step | canary up / error rate |
| drop-citations | image `ENV FAULT_DROP_CITATIONS=true` | staging eval (citation_rate), revert |
| top-k-1 | image `ENV FAULT_TOP_K=1` | staging eval (hit@5, mrr), revert |
| llm-outage (Gemini) | image `ENV LLM_BASE_URL=http://127.0.0.1:9/` | canary LLM fallback rate |
| expensive (Gemini) | image `ENV LLM_REASONING_EFFORT=high` | staging eval token cost, or canary p95 |

Steps:

1. `scripts/chaos.sh [scenario ...]`, run on the staging VM. For each scenario: build the image
   if needed, run `scripts/release.sh <tag>` with the fault, time the run, parse the canary and
   eval result lines, then put stable back on the original tag if the run changed it. Writes
   `reports/chaos/results.jsonl` and a markdown table. `CHAOS_DRY_RUN=1` prints the plan only.
   Gemini scenarios are skipped when staging answers extractively.
2. `.github/workflows/chaos.yml`: `workflow_dispatch` (input: scenario list), staging runner,
   same `release` concurrency group so it never overlaps a release. Table to the job summary,
   results as an artifact.
3. Cost gate for the "more expensive model" fault: `llm_prompt_tokens_per_answer` and
   `llm_output_tokens_per_answer` in `docsqa/evaluate.py`; limits in `eval/thresholds-llm.yaml`
   and `eval/baseline-gemini.json`.
4. Run the workflow on `release` (after 6.2) and write the results into `docs/chaos.md`:
   scenario, caught by, time to detect, canary share of requests, outcome.

Edge cases: a canary that passes is promoted, so every scenario ends by restoring the original
stable tag; a scenario image is never left as stable. The run stops on a setup error (exit 2).
Each scenario takes about 6 minutes when the canary catches it and about 20 when it reaches the
eval; all ten took 1 h 26 min on Nov 23, roughly $1 of Gemini calls.

Status: done. Run on Nov 23 (all ten caught or released as expected), results in `docs/chaos.md`.
Follow-up from the run: dropped citations passed the canary, so `deploy/canary.py` now checks
the share of uncited answers (`--max-uncited-rate` 0.25, unit tested). Confirmed on staging
on Nov 24: drop-citations rolled back at the first step. The same run reverted the control on a
citation rate of 0.9494 (Gemini noise), so the Gemini citation floor is now 0.94 and the
regression tolerance 0.045 (4 of 79 uncited pass, 5 fail).

### 6.2 First Gemini release (with Supraj)

dev → release PR, Release run with Gemini, release → main PR, tag `v0.2.0`. The key comes from
the vault only (#47).

Status: Release run passed on Nov 23 (#49, stable 3996298, staging eval passed with Gemini);
release → main and the `v0.2.0` tag are Supraj's.

### 6.3 Docs

README: the web page, Gemini mode, the eval-gate skip rule, the chaos results. Final report and
video outline after 6.1.

### Acceptance

- `chaos.sh` dry run lists every scenario; unit tests, ruff and CI pass.
- Every scenario in the table has a recorded result from a real staging run.
- Staging ends on the stable tag it started with.
