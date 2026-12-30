# DocsQA: eval-gated delivery pipeline (CSC 519, Fall 2026)

> **About this repository:** this is a public copy of our CSC 519 (DevOps) course project at NC State, Fall 2026, built by Pradyumna Chacham and teammate [Supraj Gijre](https://github.com/supraj221). The original repository lived on NC State's GitHub Enterprise, so links to `github.com/pchacha2_ncstate/...` (commits, pull requests, issues) do not resolve here.

DocsQA answers questions about the Kubernetes documentation with citations, and refuses when
the docs do not cover the question. The course project is the delivery pipeline around it:
an **eval gate** that blocks pull requests that lower answer quality, and a **canary release**
that rolls back automatically when error rate or latency degrades.

Team: Pradyumna Chacham (pchacha2): QA service, eval gate, chaos testing ·
Supraj Sudarshan Gijre (sgijre): staging environment, Ansible, canary, monitoring.

Open work is tracked in the repo's issues; each pull request closes the issue it implements.

## Delivery pipeline

Staging and production share one course VM (2 vCPU, about 3.8 GB RAM), and CI runs on a second
one. NC State's GitHub has no hosted runners, so both VMs run self-hosted runners.

- **CI**: a self-hosted runner (label `docsqa`) runs lint, unit tests, the eval gate, the docker
  build and a gitleaks secret scan on every pull request.
- **Staging**: the canary. A new image gets a share of live traffic behind the nginx proxy and is
  checked against Prometheus.
- **Production**: the stable stack (`app-stable` behind the proxy on port 3000). A release only
  reaches it after the canary passes and the eval gate passes on the live stack. The `main`
  branch records what is in production.

Branch flow:

1. Branch `feat/<issue>-name` off `dev` and open a pull request into `dev`. It needs 1 approval
   from the other teammate and the required checks (lint, unit-tests, eval-gate, docker-build).
   Merge commits only. Stale approvals are dismissed.
2. Open a pull request from `dev` to `release`. The merge starts the Release workflow
   (`.github/workflows/release.yml`) on a second self-hosted runner on the staging VM
   (label `staging`).
3. The workflow runs `scripts/release.sh <sha>`: the Ansible playbook (config, secrets, stack up
   to date), build `docsqa:<sha>`, canary at 25%, 50% and 100% (about 3 minutes per step), then
   the eval gate against the live stack. Any failed gate rolls back to the previous stable tag
   automatically.
4. Open a pull request from `release` to `main` once the release run is green, then tag the
   merge commit.

The eval gate on a pull request runs the 100 golden questions only when the PR changes what they
depend on (`docsqa/`, `eval/`, requirements, the corpus pin or `ci.yml`); otherwise it passes
with a note, since the base branch already passed it. CI always answers extractively, so pull
requests never call an LLM. Staging answers with Gemini when the key is set, and its eval uses
`eval/baseline-gemini.json` with `eval/thresholds-llm.yaml`.

Canary gates: the canary is up, it has seen at least 5 requests, the 5xx error rate is at most
2% (load shedding is not counted), p95 latency is at most 2 s above stable in the same window,
the LLM fallback rate is at most 20%, and at most 25% of answers lack a citation. Rollback
moves traffic back to stable first, then removes the canary.

Secrets (the Gemini key, the Grafana admin password and the admin token) are GitHub Actions
secrets. The Release workflow passes them to the playbook, which writes `.env` with mode 0600
and `no_log`.
gitleaks scans the full git history in CI. Nothing secret is in the repo or in an image.

Prometheus scrapes stable and canary, and every metric has `release` and `variant` labels.
Grafana has a "Release health" dashboard that compares stable and canary (request rate, error
rate, p95, fallback, shed requests). Both bind to localhost on the VM. Reach them with an SSH
tunnel (details in [deploy/README.md](deploy/README.md)).

Each merge to `main` gets a tag `vMAJOR.MINOR.PATCH` and a GitHub release that links the release
workflow run. `v0.1.0` is the first automated release (Nov 15, 2026).

Chaos runs (`scripts/chaos.sh`, the Chaos workflow) release faulty copies of stable through the
same pipeline and record which gate caught each fault, how fast, and how many requests reached
it: [docs/chaos.md](docs/chaos.md). In the first run (Nov 23) all nine faults were caught: seven
by the canary, most within its first 3-minute step, and two quality faults (dropped citations, a
retrieval limit of 1) by the staging eval after promotion, which then reverted them.

More detail: [deploy/README.md](deploy/README.md) (stack, canary, releases, runner setup) and
[infra/ansible/README.md](infra/ansible/README.md) (playbook, secrets).

## Layout

| Path | What |
|---|---|
| `docsqa/` | The service (FastAPI). Retrieval, generation, metrics, fault injection, ingest, eval |
| `eval/` | Golden set, gate thresholds, committed baseline ([eval/README.md](eval/README.md)) |
| `tests/` | Unit tests (no network) and `-m integration` tests (real models) |
| `scripts/` | Data download (pinned + checksummed), load generator, release and runner setup |
| `.github/workflows/ci.yml` | lint → unit tests → eval gate → image build, plus a secret scan |
| `.github/workflows/release.yml` | Release on push to `release`: playbook, canary, eval on the live stack, rollback |
| `deploy/` | Staging and production stack: compose file, nginx proxy, `canary.py`, Prometheus, Grafana ([deploy/README.md](deploy/README.md)) |
| `infra/ansible/` | Playbook that builds the stack on the VM in one command, secrets from GitHub Actions secrets ([infra/ansible/README.md](infra/ansible/README.md)) |
| `scripts/release.sh` | Release steps run by the workflow, with revert on failure |
| `status_report.md` | Status report for the course (Nov 18) |
| `Dockerfile`, `docker-compose.yml` | Service image (models baked in) and local dev stack |
| `docs/qa-service.md` | How the RAG service works, for the team and the report |
| `docs/running-and-testing.md` | Every command to run, query, fault-inject and test the service |
| `docs/chaos.md` | Chaos runs against the canary: scenarios, how to run them, results |

## Quick start (local)

```bash
python3.11 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
scripts/download_data.sh                                  # corpus + QA splits into ./data
docker compose up -d qdrant
.venv/bin/python -m docsqa.ingest --cache-dir data/cache  # ~5 min first time, ~40 s cached
.venv/bin/uvicorn docsqa.main:app --port 8000
```

Open http://localhost:8000/ for the web page, or:

```bash
curl -s localhost:8000/v1/query -H 'content-type: application/json' \
  -d '{"question":"What is the default Secret type?"}'
```

Tests and the eval gate (full command-line guide: [docs/running-and-testing.md](docs/running-and-testing.md)):

```bash
.venv/bin/pytest -m "not integration"        # fast, no models
.venv/bin/pytest -m integration              # real models, in-memory Qdrant
.venv/bin/python -m docsqa.evaluate --baseline eval/baseline.json
```

## API

| Endpoint | Purpose |
|---|---|
| `GET /` | Web page for asking questions: rendered answer, cited sources, which release answered |
| `POST /v1/query` `{"question", "top_k"?}` | Answer with `[n]` citations, `sources`, `abstained`, `mode`, `release`, timings |
| `GET /v1/config` | Release, retrieval and model settings, active faults (no secrets) |
| `GET /healthz` | Process is up (liveness) |
| `GET /readyz` | Index reachable and non-empty (readiness) |
| `GET /metrics` | Prometheus metrics, labelled by `release` and `variant` |
| `POST /admin/faults` | Toggle faults at runtime; only when `ADMIN_TOKEN` is set (header `x-admin-token`) |

All configuration is environment variables; see `docsqa/config.py`. Set `LLM_PROVIDER=gemini` and
`GEMINI_API_KEY` to answer with Gemini instead of extracting sentences.

## Attribution

Corpus and evaluation questions: [k8s-docs-rag-bench](https://huggingface.co/datasets/evgenypal/k8s-docs-rag-bench)
(CC BY 4.0), built from the Kubernetes documentation © The Kubernetes Authors (CC BY 4.0).
