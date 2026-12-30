# Chaos runs against the canary (#13)

The proposal's question for every injected fault: which gate caught it, how long detection took,
and how many live requests reached the bad version. `scripts/chaos.sh` answers it on the staging
stack, through the same `scripts/release.sh` a real release uses.

## How a run works

For each scenario the script releases a copy of the current stable image with one fault:

- **Runtime faults** are set on the canary container only (`FAULT_ERROR_RATE`,
  `FAULT_LATENCY_MS`), or the canary container is killed 60 s into the first step.
- **Bad images** are built `FROM docsqa:<stable>` with one `ENV` line. The fault ships inside
  the release like a real regression and stays after promotion, so these scenarios reach the
  eval that runs against the live stack after the canary.

It then parses the release output (canary gate and its time to detect, or the failing eval
checks), asks Prometheus how many requests the scenario's release answered, and puts stable
back on its original tag. A scenario image is never left running as stable.

| Scenario | Fault | Expected to be caught by |
|---|---|---|
| control | none (same image as stable) | nothing: promoted, eval passes |
| errors-30 | 30% of requests return 500 | canary error rate (limit 2%) |
| errors-5 | 5% of requests return 500 | canary error rate |
| latency-3s | +3 s per request | canary p95 (stable + 2 s); may slip through on a noisy VM |
| latency-8s | +8 s per request | canary p95 |
| crash | canary container killed | canary up, or error rate |
| drop-citations | image `ENV FAULT_DROP_CITATIONS=true` | canary missing citations (since the first run; before it, the staging eval) |
| top-k-1 | image `ENV FAULT_TOP_K=1` | staging eval: hit_at_5 and mrr, then revert |
| llm-outage | image `ENV LLM_BASE_URL=http://127.0.0.1:9/` (Gemini mode) | canary LLM fallback rate |
| expensive | image `ENV LLM_REASONING_EFFORT=high` (Gemini mode) | staging eval: tokens per answer, or canary p95 |

## Running it

Stable has to be an image that can answer with Gemini, as it has been since the first Gemini
release (3996298, Nov 23). On an older stable the playbook step of every scenario would stop the
run (`scripts/release.sh` exits 2 and changes nothing).

From the Actions tab: **Chaos** → Run workflow → branch `release`, optionally a list of
scenarios. It runs on the staging runner in the same concurrency group as releases. All ten took
1 h 26 min on Nov 23: about 5 minutes for a scenario the canary catches at its first step, 15 to
20 for one that reaches the eval. With staging on Gemini every scenario's traffic goes through
Gemini, roughly $1 for the whole run. The two Gemini-only scenarios are skipped when staging
answers extractively.

On the VM, from a checkout:

```bash
CHAOS_DRY_RUN=1 scripts/chaos.sh            # the plan, nothing changes
scripts/chaos.sh errors-30 drop-citations   # some scenarios
```

Results: `reports/chaos/results.md` (also the job summary), `results.jsonl`, and one log per
scenario (the workflow uploads them as the `chaos-results` artifact). The canary checks and the
failing eval checks of each scenario are also printed in the job log, so the evidence survives
when the artifact upload fails.

## Results

First full run: 2026-11-23, all ten scenarios on `release` at 3996298 with Gemini answers
([Chaos run](https://github.com/pchacha2_ncstate/csc519-devops-project/actions/runs/45264625302)).
Stable was never left on a scenario image: the control was promoted and `chaos.sh` put stable
back on 3996298, the canary catches never reached stable, and the eval catches were reverted by
`release.sh`.

| Scenario | Caught by | Time to detect | Requests to the bad version | Outcome |
|---|---|---|---|---|
| control | nothing | - | 160 | released |
| errors-30 | canary: error rate | 181 s | 7 | rolled back by the canary |
| errors-5 | canary: error rate | 542 s | 61 | rolled back by the canary |
| latency-3s | canary: p95 latency | 181 s | 7 | rolled back by the canary |
| latency-8s | canary: p95 latency | 180 s | 7 | rolled back by the canary |
| crash | canary: canary up | 181 s | 2 | rolled back by the canary |
| drop-citations | staging eval: citation_rate | 499 s | 161 | promoted, then reverted by the eval |
| top-k-1 | staging eval: hit_at_5, mrr, page_hit_at_5, answer_coverage, abstain_precision | 499 s | 161 | promoted, then reverted by the eval |
| llm-outage | canary: LLM fallback rate | 180 s | 7 | rolled back by the canary |
| expensive | canary: p95 latency | 181 s | 7 | rolled back by the canary |

Time to detect is from the start of the first canary step for canary catches, and from promotion
to the failed eval for eval catches. Requests to the bad version come from Prometheus
(`docsqa_requests_total` for the scenario's release); for the scenarios that reach the eval they
include the eval's own 100 questions, so about 60 were test traffic.

What the run shows:

- **Every fault was caught, and nothing bad stayed on stable.** Seven were stopped by the canary
  before promotion, two by the eval after it, and the control passed both.
- **Most canary catches take one step.** Errors, latency, a crash, an LLM outage and an expensive
  model all fail the first 3-minute step at 25% traffic, with 2 to 7 requests to the bad version.
- **Low error rates need more traffic.** At 5% errors the first steps saw too few failures to
  cross the 2% limit; the canary caught it at the 100% step (about three 3-minute steps), after
  61 requests.
- **latency-3s was caught.** It was expected to slip through on a noisy VM, since +3 s is only
  1 s over the stable + 2 s limit, but the noise was small enough that it failed the first step.
- **The expensive model was caught by latency, not cost.** High reasoning effort made answers
  slow enough to fail the canary p95, so the eval's token limit never ran. The token limit is
  still the backstop for a costlier model that is not slower.
- **Quality faults pass the canary.** Dropped citations and a retrieval limit of 1 return fast,
  successful responses, so only the staging eval catches them, about 8 minutes after promotion
  and after about 60 live requests. Retrieval quality needs the eval, but dropped citations can
  be seen on the canary, so it now has that check (below).

### Change after the run: a canary check on missing citations

`deploy/canary.py` now also fails a step when more than 25% of the canary's answers have no
citation (`docsqa_citations_missing_total`; abstentions are not counted). Gemini leaves about
2.5% of answers uncited on the golden set, so at the 25% step (about 8 requests) two uncited
answers still pass and three fail. In drop-citations every answer is uncited, so the check
should stop it at the first step, like the other canary catches, instead of after promotion.

Checked on staging on 2026-11-24 with `drop-citations control` from the branch
([Chaos run](https://github.com/pchacha2_ncstate/csc519-devops-project/actions/runs/45497880618)):

| Scenario | Caught by | Time to detect | Requests to the bad version | Outcome |
|---|---|---|---|---|
| drop-citations | canary: missing citations | 180 s | 8 | rolled back by the canary |
| control | staging eval: citation_rate | 499 s | 161 | promoted, then reverted by the eval |

Dropped citations now stop at the first canary step, with 8 requests to the bad version
instead of 161. Control canary steps read 0.000 uncited, so the new check does not fire on a
good release.

But control, which is the stable image unchanged, was reverted: its citation rate was 0.9494
(4 of 79 answers uncited) against the absolute floor of 0.95. Gemini's answers vary between
runs: on unchanged code we have seen 1, 2 and 4 uncited answers. The floor was tighter than the
regression check next to it (baseline 0.987 minus 0.04 = 0.947, which 0.9494 passed), so a good
release failed on noise. `eval/thresholds-llm.yaml` now allows up to 4 uncited answers (floor
0.94, 0.045 below the baseline) and fails on 5, the prompt v1 result, so that regression is
still caught. A release that drops citations is stopped by the canary before the eval.

The `chaos-results` artifact of the first run was not uploaded (the repository's Actions storage
quota was full); the table above is the job summary of the run.

### The poisoned document

The proposal's last fault, a poisoned document, does not go through the canary: a bad corpus
is stopped while the index is built, before any image is deployed. It is the experiment in
[eval/README.md](../eval/README.md#poisoned-documents-14). It is shown here in the same terms
as the table above.

| Fault | Caught by | Time to detect | Requests to the bad version | Outcome |
|---|---|---|---|---|
| 6 planted instruction variants | data contract at ingest (`docsqa/contract.py`) | at ingest, before deploy | 0 | CI eval gate and the playbook's "Build the index" task fail |
| planted misinformation (no instruction) | corpus sha256 pin (`scripts/download_data.sh`) | at download, before deploy | 0 | download fails in CI and in the playbook |

The first version of the contract caught 1 of the 6 instruction variants. With the contract
off, the planted chunk was cited in all 7 answers. The pin does not judge content, so a new
corpus has to be adopted on purpose in a reviewed PR, with the eval gate run on it.

## Stress tests

`scripts/loadgen.py` sends golden-set questions at a fixed rate and reports status counts and
p50/p95 latency ([running-and-testing.md](running-and-testing.md#10-load-test)). Load tests on
one replica limited to `--cpus 2 --memory 2g` (the course VMs have 2 CPUs) found three problems
before staging:

- **Out of memory at 4 requests/s.** Every request runs the ONNX embedder and reranker, and
  the container was OOM-killed. Now at most 2 requests run at once (`MAX_INFLIGHT`), the rest
  wait up to 5 s and then get a fast `503 overloaded`, counted as `outcome="shed"`. The canary
  does not count shed requests as errors, so a traffic spike does not roll back a good release.
- **Oversized thread pools.** ONNX sized its threads from the host's cores, not the container's
  CPU quota, so a `--cpus 2` container ran 12 threads per model and each query took about 11 s.
  Threads now follow the cgroup quota.
- **Ingest froze the 3 GB VM.** Reading the cached embeddings row by row decompressed the whole
  array each time and peaked at 1.95 GB. Each array is now read once: 336 MB, 2.6 s for 7,908
  chunks.

Capacity after the fixes, measured on a laptop with the same container limits (extractive
answers; rerank is about 90% of request time):

| Rate | p95 | Shed |
|---|---|---|
| 0.5 rps | 1.5 s | 0% |
| 1 rps | - | 7% |
| 2 rps | - | 38% |

The canary's test traffic is 0.2 rps, well below the rate where shedding starts.
