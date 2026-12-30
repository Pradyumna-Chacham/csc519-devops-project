# Status Report: Eval-Gated Delivery Pipeline for DocsQA

Team: Pradyumna Chacham (pchacha2), Supraj Sudarshan Gijre (sgijre)

## Statement on Progress

As shown in our deployment pipeline figure (Figure 1 of the proposal), a change moves from a pull
request through lint, unit tests and the eval gate, is built into a Docker image, is deployed to a
staging VM by an Ansible playbook when it reaches the release branch, and runs as a canary that is
either promoted or rolled back from Prometheus metrics. Every stage of that figure now runs, and
the first full release went through it on 2026-11-15
([Release run](https://github.com/pchacha2_ncstate/csc519-devops-project/actions/runs/43761365486)).

```mermaid
flowchart LR
    PR[Pull request] --> L[Lint] --> U[Unit tests] --> G[Eval gate<br/>100 golden questions]
    G -- fail --> B[PR blocked]
    G -- pass --> D[Docker build]
    D --> M[Merge to dev, then release]
    M --> A[Release workflow:<br/>Ansible playbook on staging VM]
    A --> C[Canary 25% / 50% / 100%<br/>Prometheus gates]
    C -- healthy --> P[Promote, then eval<br/>against live staging]
    C -- bad --> R[Automatic rollback]
    P -- eval fails --> R
    classDef done fill:#d8f3dc,stroke:#2d6a4f,color:#1b4332
    class PR,L,U,G,B,D,M,A,C,P,R done
```

**Completed**

- **Pull request checks.** Every pull request runs `lint`, `unit-tests`, `eval-gate`,
  `docker-build` and `secret-scan` (gitleaks) on a self-hosted runner on a course VM. Branch
  protection on `main`, `dev` and `release` requires those checks, one review and a pull request;
  we use merge commits only.
- **Git workflow.** As of 2026-11-18: 100 commits on `dev`, 14 merged pull requests, and every
  one approved by the other teammate before merging. Each feature has an issue and a
  `feat/<issue>-name` branch from `dev`.
- **Eval gate.** 100 golden questions: 80 from the Kubernetes docs benchmark and 20 that must be
  refused (off-topic, near-domain, prompt injection). The gate checks absolute limits and
  regression against a committed baseline. Current numbers: Hit@5 0.95, MRR 0.82, citation rate
  1.0, out-of-scope refusal 0.95. On the held-out 785-question split, Hit@5 is 0.907.
- **Faults the gate catches.** A very low retrieval limit, a prompt that drops citations, a
  dense-only retrieval regression, broken abstention, a 20% crashing code path and an image built
  from stale code all fail the gate. A poisoned document with injected instructions is refused by
  the corpus data contract before indexing, so the build stops before deploy.
- **Staging environment.** One Ansible playbook sets up the staging VM: preflight checks, secrets
  from Ansible Vault, the Docker Compose stack (Qdrant, stable and canary app containers, an nginx
  weighted proxy, Prometheus and a Grafana release-health dashboard) and the search index.
- **Canary and rollback.** `deploy/canary.py` moves traffic in steps and checks after each step
  that the canary is up, has enough requests, its 5xx rate is low, its p95 latency is close to
  stable's, and few answers fall back from the LLM. Any failed check sends all traffic back to
  stable and removes the canary. After promotion the eval gate runs against the live stack, and a
  failure reverts stable to the previous image.
- **First release.** Playbook ok, canary steps at 25, 50 and 100% with 0 errors, promoted, staging
  eval passed (Hit@5 0.95, citation rate 1.0, p95 5.8 s). The release was then promoted to `main`.
- **LLM answers.** The service can now answer with Gemini (`gemini-3.5-flash-lite`). On the golden
  set token F1 rises from 0.34 (extractive) to 0.60, with a citation on 98.7% of answers; on the
  held-out split from 0.22 to 0.47. Gemini releases get their own baseline and thresholds, and an
  LLM failure falls back to cited extractive answers.
- **Web page.** A small page at `/` for asking questions, showing the answer with its sources and
  which release (stable or canary) answered.

**Remaining**

- Chaos runs against the live canary (issue #13): inject latency, errors and other faults through
  the release workflow, and record for each one which gate caught it, the time to detect and how
  many live requests reached the bad version.
- First release with Gemini answers on staging, after moving the LLM key into Ansible Vault.
- Final report, demo and video.

### Evidence: a bad canary rolled back by itself (2026-11-18)

To check the rollback on staging we started a canary with 30% injected errors while light test
traffic was running. The canary script stopped it after 180 seconds, at the 25% step: the canary
error rate was 0.40 against a limit of 0.02, and the canary had received 17% of the 36 test
requests. Traffic went back to stable first and the canary container was removed. Stable kept
answering the whole time.

![Grafana release health dashboard during the bad canary](docs/status-report/grafana-release-health-canary-rollback.jpg)

The release health dashboard during the run. The canary is green and stable is yellow. The canary
lines stop when it is rolled back and stable keeps serving. The dashboard shows 1 minute rates,
while the 0.40 above is the canary check over the whole 3 minute step.

![Prometheus graph of the canary error rate](docs/status-report/prometheus-canary-error-rate.jpg)

The same canary error rate in Prometheus, as a 1 minute rate.

## Link(s) to Commits

**Pradyumna Chacham** (area of depth: stress and chaos testing; also the DocsQA app, the eval
harness and CI)

- [Eval gate with golden set, thresholds and baseline](https://github.com/pchacha2_ncstate/csc519-devops-project/commit/619b0a4987df9ef2df9cf9246a2d19425a94f06b)
- [Answer pipeline, API, metrics and fault injection](https://github.com/pchacha2_ncstate/csc519-devops-project/commit/d3dba83f381166edc34aae6ec6a874965dc76074)
- [CI on a self-hosted runner on the course VM](https://github.com/pchacha2_ncstate/csc519-devops-project/commit/2fd12d23bcd3c95425bf30fafb9d0eb275dc42d4)
- [Poisoned-document experiment](https://github.com/pchacha2_ncstate/csc519-devops-project/commit/6510a8cf49a2c7af0c101780f63bc19b95d33d88)
  and [hardened data contract](https://github.com/pchacha2_ncstate/csc519-devops-project/commit/8ebb2a9c695e920b8d0b98315008633ea0d2a240)
- [Gemini client](https://github.com/pchacha2_ncstate/csc519-devops-project/commit/73fd6ff9b83d1f00d549e6738f63f9943b6f1c20)
  and [canary gate on LLM fallbacks](https://github.com/pchacha2_ncstate/csc519-devops-project/commit/0ff0cc472c830e6cdca003c76ef26d0ee1588d9b)

Effort in the area of depth: a fault injection layer (`FAULT_*` settings and a token-protected
`/admin/faults` endpoint) for latency, error rate, dropped citations and a low retrieval limit; a
table of which faults the eval gate catches; the poisoned-document experiment, where the first
injection pattern caught 1 of 6 instruction variants and the hardened contract catches all 6; and
load tests that found and fixed an out-of-memory crash (now 503 load shedding), oversized ONNX
thread pools in containers and an ingest that froze the 3 GB VM.

**Supraj Sudarshan Gijre** (area of depth: complex staging and build environment)

- [Staging Compose stack with stable and canary apps](https://github.com/pchacha2_ncstate/csc519-devops-project/commit/4f9ead90297b1605d0caa6ff82e15785d2605bd1)
- [Ansible role that deploys the staging stack](https://github.com/pchacha2_ncstate/csc519-devops-project/commit/12c052209e7a76b5d982691aefdbfda6ee7c2ab1)
- [Canary script with metric gates and automatic rollback](https://github.com/pchacha2_ncstate/csc519-devops-project/commit/1b39fd33e5b4c9776912dc469ee334cbfb6af005)
- [Release workflow triggered by the release branch](https://github.com/pchacha2_ncstate/csc519-devops-project/commit/57b0d2b906d4a367d0836689fccfd60c18a3cb4e)
- [Staging secrets from Ansible Vault](https://github.com/pchacha2_ncstate/csc519-devops-project/commit/9eff44afa79eec5746cad8001951bc51d2c74ca0)
- [Grafana datasource and release health dashboard](https://github.com/pchacha2_ncstate/csc519-devops-project/commit/ae3c30920b23f65f8b36298581c1a21145c406d0)

Effort in the area of depth: a one-command Ansible playbook for the staging VM; a weighted nginx
proxy that keeps working when the canary is missing; Prometheus scraping both variants and a
Grafana release-health dashboard; the canary script, hardened to roll back on any unexpected
error; a release script that chains playbook, canary, live eval and revert; and secrets handled
through Ansible Vault with gitleaks scanning the full git history in CI.

## Blockers

No blockers right now. Two course constraints shaped the work, and both have workarounds:

- GitHub-hosted runners are disabled for the NC State organization, so CI runs on a self-hosted
  runner on one course VM and releases run on a second runner on the staging VM.
- The course VMs have 2 CPUs and 3 GB of memory. CI latency limits are calibrated to that
  hardware (about 10x slower than a laptop), and canary test traffic is kept at 0.2 requests per
  second because one replica saturates near 0.5.

## Project Modifications

- **LLM provider.** The proposal named the Mistral free tier. We use Google Gemini
  (`gemini-3.5-flash-lite`) through its OpenAI-compatible endpoint, on the paid tier with Google
  Cloud credits. Mistral's free tier did not suit full eval runs, and on Gemini's free tier rate
  limits made 68% of eval answers fall back to extractive ones. We picked the model after
  comparing several Gemini models and prompts on the golden set. CI stays on extractive answers, so pull
  requests do not depend on an external API.
- **Canary steps.** The proposal started the canary at 10% of traffic. At the traffic the VM can
  serve, 10% gives too few requests to judge, so the canary goes through 25, 50 and 100%.
- **VMs.** The proposal listed Multipass. We use course-provided VMs for both the CI runner and
  staging, because hosted runners are not available (see Blockers).
- **Image registry.** CI builds the image as a check but does not push it. The release workflow
  builds the image on the staging VM, which is the only place it runs, so no registry credentials
  are needed.
- **Additions.** An eval run against the live staging stack after promotion, with automatic
  revert; a corpus data contract against poisoned documents; gitleaks secret scanning; and a small
  web page for asking questions.
