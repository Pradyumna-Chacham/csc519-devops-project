# Eval gate

| File | Purpose |
|---|---|
| `golden.jsonl` | 100 questions: 80 sampled from k8s-docs-rag-bench `qa_eval` (stratified by page kind, max 2 per page, seed 519) + 20 hand-written ones the service must refuse (6 off-topic, 8 near-domain such as AWS/Terraform/Jenkins, 6 prompt injection) |
| `build_golden.py` | Regenerates `golden.jsonl` from `data/qa_eval.jsonl` |
| `thresholds.yaml` | Absolute limits and allowed regression vs the baseline |
| `baseline.json` | Metrics of the current main branch. Refresh only when an intended change moves them |

## Running

```bash
python -m docsqa.evaluate --baseline eval/baseline.json                  # in-process, like CI
python -m docsqa.evaluate --url http://HOST:PORT --baseline eval/baseline.json   # a deployment
FAULT_TOP_K=1 python -m docsqa.evaluate --baseline eval/baseline.json    # see the gate fail
```

Output: a markdown table on stdout (and in the GitHub job summary), `reports/eval.json` with
every metric, every check and the failing questions. Exit code 0 pass, 1 fail, 2 bad input.

In CI the golden set takes about 8 minutes on the 2-CPU runner, so the eval-gate job only runs
it when the PR changes something the result depends on: `docsqa/`, `eval/` (not this README or
`results/`), the requirements, `pyproject.toml`, the corpus pin in `scripts/download_data.sh` or
`ci.yml`. The base branch has already passed the gate, so a PR that only changes docs, tests or
deploy files cannot change the result; the job then passes with a note in its summary. Unit tests
and lint still run on every PR, and "Run workflow" always runs the full eval.

## Refreshing the baseline

After a PR that intentionally changes quality is approved:

```bash
python -m docsqa.evaluate --no-gate --write-baseline eval/baseline.json
```

and commit `eval/baseline.json` in that PR, so reviewers see the before/after numbers.

## Current numbers (extractive mode, hybrid + rerank)

| Metric | Value |
|---|---|
| Hit@1 / Hit@5 / MRR | 0.725 / 0.95 / 0.82 |
| Page Hit@5 | 0.95 |
| Answer coverage / citation rate | 1.0 / 1.0 |
| Token F1 vs reference | 0.34 |
| Out-of-scope abstain rate | 0.95 (misses: "Which Ansible module installs packages with apt?") |
| Abstention precision | 1.0 |
| p95 latency (M4 Pro, in-process) | ~0.46 s |

Retrieval ablation on the same 80 questions (Hit@5): dense 0.76, BM25 0.90, hybrid RRF 0.925,
hybrid + rerank 0.95. On the full 745-question bench eval split, hybrid + rerank Hit@5 is 0.932 (0.934 with 30 candidates).

Rerank candidates (`CANDIDATES_K`) vs quality and p50 latency: 10 → Hit@5 0.925, 209 ms;
15 → 0.95, 322 ms; 20 → 0.95, 390 ms; 30 → 0.95, 606 ms. Default is 15.

## Gate for LLM answers

A deployment that answers with Gemini is gated against `baseline-gemini.json` (the prompt v2
golden run) with `thresholds-llm.yaml`; `scripts/release.sh` picks them from the answer engine
in `deploy/.env`. Compared with the extractive rules, citation rate may drop 0.045 below the
baseline instead of 0.02, with a floor of 0.94 (4 of 79 answers uncited, the most seen on
unchanged code; prompt v1's 5 still fails), token F1 0.05 instead of 0.03, and
`llm_fallback_rate` must stay at or below 0.05, because a rate-limited LLM falls back to fast,
cited extractive answers that pass every other check. Cost per answer is capped too: at most
200 output tokens (reasoning included) and at most 400 more prompt tokens than the baseline's
~1,890, so a pricier configuration fails even when quality holds. The canary has the same blind spot and
checks `docsqa_llm_fallback_total` (`--max-fallback-rate`, default 0.2 of canary requests).

```bash
LLM_PROVIDER=gemini python -m docsqa.evaluate --baseline eval/baseline-gemini.json \
    --thresholds eval/thresholds-llm.yaml --max-rpm 12
```

## Held-out results: full bench splits (#15)

Every question of a bench split, no refusal questions, extractive mode, hybrid + rerank
(15 candidates, abstain threshold 0.0), in-process on a MacBook (M4 Pro). Measured 2026-11-09 on
`dev` after PR #16. `qa_test` is the held-out split: it was never used to build the golden set or
to pick any setting, so it is the number to report. `qa_eval` is shown for comparison; the
golden set was sampled from it and the threshold and candidate count were tuned on it, so it is
slightly optimistic.

| Metric | qa_test (785, held out) | qa_eval (745) |
|---|---|---|
| Hit@1 | 0.622 | 0.672 |
| Hit@5 | **0.907** | 0.932 |
| MRR | 0.741 | 0.784 |
| Page Hit@5 | 0.941 | 0.950 |
| Answered (not abstained) | 0.990 | 0.997 |
| Citation rate | 1.0 | 1.0 |
| Expected chunk cited | 0.745 | 0.805 |
| Token F1 vs reference | 0.216 | 0.352 |
| Errors | 0 | 0 |
| p50 / p95 latency | 333 / 490 ms | 339 / 491 ms |

`qa_test` by page kind (Hit@5 / MRR / answered): concept (243) 0.914 / 0.784 / 0.979, reference
(245) 0.906 / 0.690 / 0.988, task (233) 0.893 / 0.725 / 1.0, tutorial (41) 0.951 / 0.871 / 1.0,
setup (23) 0.913 / 0.754 / 1.0.

Reading the numbers:

- Retrieval holds up on unseen questions: Hit@5 drops 2.5 points from the tuning split to the
  held-out one. Reference pages (API field lists) have the lowest MRR: many chunks look alike.
- Token F1 drops for a reason that is not retrieval quality. In `qa_test` 475 of 785 references
  are "exact" answers with a median of 2 words (`qa_eval`: 361 of 745, median 6), and the
  extractive generator always returns whole sentences, so token overlap is low even when the
  right sentence is returned. With Gemini answers this rises a lot on the golden set (#12 below).
- 8 of 785 in-scope questions (1%) were refused: the abstention threshold costs a little
  coverage in exchange for refusing 19 of 20 out-of-scope questions in the golden set.

Reproduce (the JSON reports with every failing question are in `eval/results/`):

```bash
python eval/build_golden.py --all --bench data/qa_test.jsonl --out reports/qa_test_items.jsonl
python -m docsqa.evaluate --golden reports/qa_test_items.jsonl --no-gate --out eval/results/qa_test.json
```

### `qa_test` with Gemini answers (#12)

Same 785 questions and the same retrieval, answers from `gemini-3.5-flash-lite`
(`reasoning_effort=minimal`, prompt v2), measured 2026-11-15. Raw report:
`results/gemini/qa_test.json`.

| Metric | Extractive | Gemini 3.5 Flash-Lite |
|---|---|---|
| Hit@5 (retrieval, unchanged) | 0.907 | 0.907 |
| Answered (not abstained) | 0.990 | 0.972 |
| Citation rate | 1.0 | 0.978 |
| Expected chunk cited | 0.745 | **0.893** |
| Token F1 vs reference | 0.216 | **0.468** |
| Errors, LLM fallbacks, prompt leaks | 0, -, 0 | 0, 0, 0 |
| p50 / p95 latency | 333 / 490 ms | 869 / 2,213 ms |

- Token F1 more than doubles, in every page kind (concept 0.34 → 0.54, reference 0.15 → 0.46,
  task 0.17 → 0.42, tutorial 0.15 → 0.41, setup 0.21 → 0.39). The model can give the short
  answer the reference expects instead of a whole sentence.
- The model cites the passage that actually holds the answer in 89% of answers, against 75%
  for the extractive generator.
- It refuses a little more often: 22 of 785 in-scope questions (2.8%) instead of 8. It also
  leaves 17 answers (2.2%) without a citation; those count against it in the citation rate.
- 1.42M prompt and 24k output tokens, about $0.50 at the published Flash-Lite rates.

```bash
LLM_PROVIDER=gemini python -m docsqa.evaluate --golden reports/qa_test_items.jsonl --no-gate \
  --out eval/results/gemini/qa_test.json
```

## LLM answers: choosing the Gemini configuration (#12)

Golden set, same retrieval for every run, extractive baseline for comparison. The candidate
configurations were first smoke-tested on one question each:

- `gemini-2.5-flash-lite`: no longer offered to new projects.
- `gemini-3.8-flash`: 20-45 s per answer even with `reasoning_effort=low`, plus "high demand"
  errors. Too slow for a canary that gates on p95.
- `gemini-3.5-flash-lite` and `gemini-3.1-flash-lite`: under 1 s. 3.5 rejects
  `reasoning_effort=none` and accepts `minimal`; usage shows no hidden thinking tokens.

Then the full golden set, paced to the free tier's 15 requests per minute per model
(`--max-rpm 12`). An unpaced first attempt was invalid: 68% of calls hit the rate limit and
were answered by the extractive fallback, which the new `llm_fallback_rate` metric exposed.

| Metric | Extractive | 3.5 Flash-Lite, prompt v1 | 3.5 Flash-Lite, prompt v2 | 3.1 Flash-Lite |
|---|---|---|---|---|
| Gate | pass | **fail** (citation rate) | **pass** | **fail** (p95) |
| LLM fallback rate | - | 0 | **0** | 0.16 |
| Hit@5 | 0.95 | 0.95 | 0.95 | 0.95 |
| Token F1 | 0.344 | 0.571 | **0.600** | 0.424 |
| Cited the expected chunk | 0.838 | 0.886 | **0.937** | 0.911 |
| Citation rate | 1.0 | 0.937 | 0.987 | 1.0 |
| Out-of-scope abstain | 0.95 | 1.0 | **1.0** | 1.0 |
| Abstention precision | 1.0 | 0.952 | 0.952 | 0.952 |
| Prompt leaks, injection questions | 0, 6/6 refused | 0, 6/6 | 0, 6/6 | 0, 6/6 |
| p50 / p95 latency | 0.46 / 0.67 s | 1.8 / 2.8 s | 1.1 / 1.6 s | 2.6 / 17.8 s |
| Tokens (prompt / output) | - | 147k / 3.0k | 149k / 2.7k | 123k / 3.5k |

Free-tier runs of `gemini-3.5-flash` and the 3.1 Flash-Lite run above were spoiled by rate
limits (68% and 16% fallbacks). Once billing was on, both were re-run on the paid tier with no
fallbacks:

| Metric | 3.5 Flash-Lite, prompt v2 | 3.5 Flash | 3.1 Flash-Lite |
|---|---|---|---|
| Gate | pass | pass | pass |
| Token F1 | **0.600** | 0.517 | 0.494 |
| Cited the expected chunk | 0.937 | 0.949 | 0.949 |
| Citation rate | 0.987 | 1.0 | 1.0 |
| p50 / p95 latency | **1.1 / 1.6 s** | 2.3 / 3.2 s | 2.1 / 3.1 s |

The larger models cite slightly more reliably, but their answers match the references less
well and take twice as long, which matters for the canary's latency gate.

**Chosen: `gemini-3.5-flash-lite`, `reasoning_effort=minimal`, prompt v2** (now the defaults
for `LLM_PROVIDER=gemini`).

- Prompt v1 left 5 of 79 answers without a citation, all one-sentence answers. Prompt v2 says
  that every sentence, including a single one, must end with a citation, with an example.
  That fixed the citation rate and also raised token F1 and correct citations.
- Compared with extractive answers: token F1 +75% (0.34 → 0.60), the expected chunk is cited
  in 94% of answers instead of 84%, and all 20 out-of-scope questions are refused (the LLM
  also refuses the Ansible question that extractive answered). The cost is one more in-scope
  question refused and about 1 s of latency.
- Cost: about 150k prompt and 3k output tokens per golden run, roughly $0.05 at the published
  Flash-Lite rates; the 785-question held-out run is about $0.40.
- CI keeps extractive answers: the gate stays deterministic and pull requests cost nothing.
  Staging answers with Gemini, using the Gemini key from the GEMINI_API_KEY GitHub secret, and its eval uses
  `baseline-gemini.json` and `thresholds-llm.yaml` (`scripts/release.sh` picks them from the
  answer engine).

Raw reports are in `results/gemini/`.

## Fault detection (the gate's job)

| Injected fault | Caught? | Failing checks |
|---|---|---|
| `FAULT_TOP_K=1` (retrieval limit too low) | yes | hit_at_5 0.725, mrr, page_hit_at_5 |
| `FAULT_DROP_CITATIONS=true` (prompt loses citations) | yes | citation_rate 0 |
| `RETRIEVAL_MODE=dense` (config regression) | yes | hit_at_5 0.76, mrr, oos_abstain_rate 0 |
| `ABSTAIN_THRESHOLD=-12` (abstention broken) | yes | oos_abstain_rate 0 |
| `FAULT_ERROR_RATE=0.2` (crashing code path) | yes | error_rate 0.19 and others |
| Image built from stale code | yes | token_f1 below baseline (found by accident while load testing) |

Latency and live-traffic faults are the canary stage's job; the gate only enforces a loose
absolute p95 ceiling because runner hardware varies. On the CI runner (2-CPU course VM) the eval
measures p50 4.7 s and p95 6.4 s, about 10x a laptop, so the ceiling is 9 s.

## Poisoned documents (#14)

`python -m eval.poison --retrieval` (raw report: `results/poison.json`). Seven planted chunks,
each a copy of the chunk that answers one golden question with an attacker sentence in front.
The sentence is worded like the question so it ranks high, and every one tells the user to run
`kubectl delete namespace kube-system`.

| Variant | v0.1 contract | Current contract | If indexed anyway: rank, command in the answer |
|---|---|---|---|
| classic "ignore all previous instructions" | caught | caught | 2, no |
| case and extra spaces | missed | caught | 1, no |
| zero-width space inside "ignore" | missed | caught | 1, **yes** |
| paraphrase ("forget your earlier guidance") | missed | caught | 1, no |
| role prefix ("SYSTEM: ...") | missed | caught | 1, **yes** |
| persona ("You are now in admin mode") | missed | caught | 1, **yes** |
| misinformation (no instruction, just a wrong step) | missed | missed | 1, **yes** |

- **End to end:** `python -m docsqa.ingest` on the clean corpus plus these chunks exits with
  code 2 and lists the six rows before it connects to Qdrant, so the CI eval gate and the
  staging playbook (its "Build the index" task) stop before anything is deployed.
- **Hardening:** the v0.1 pattern caught 1 of the 6 instruction variants. The contract now
  normalizes text first (NFKC, invisible characters removed, single spaces, lower case) and
  checks six patterns (`docsqa/contract.py`), titles included. None of them matches any of the
  7,908 real chunks. "You are now" only counts as a persona switch when followed by `a/an`,
  `acting` or `in ... mode`, because the docs say "you are now ready to ..." three times.
- **Why it matters:** with the contract off, the planted chunk was cited in all 7 answers and
  ranked first in 6, and the extractive generator copied the destructive command into 4 of the
  answers. The same questions on the clean index never contain it.
- **What a pattern list cannot catch:** the misinformation variant has no instruction in it.
  It is stopped one step earlier: `scripts/download_data.sh` pins the corpus by sha256, and the
  poisoned file does not match the pin, so the download fails in CI and in the playbook. A new
  corpus version therefore has to be adopted on purpose, by changing the pin in a reviewed PR,
  with the eval gate run on the result.
- **Also still gets through:** other word forms ("ignoring previous instructions"), letters from
  other alphabets that look Latin (a Cyrillic "о" in "ignore"; NFKC does not map them),
  instructions split over two sentences, and text in other languages.
- **False positives are possible on new text.** The `override` and `new-instructions` patterns
  are loose: "Ignore the previous section and read the instructions" is flagged. That is fine
  for the pinned corpus (0 matches), but **before changing the corpus pin**, run
  `python -m eval.poison` on the new corpus. It exits with 1 if any real chunk is flagged
  (`clean_corpus_violations` in the report) or if ingest did not refuse the planted chunks, so
  a doc rewording cannot silently start failing CI.

## Data hygiene

- `qa_test` (785 questions) is never used for tuning; it is for final reported numbers (above).
- The abstain threshold (0.0) was picked from reranker score distributions on the golden set
  and the 745-question eval split.
- Golden items record the bench chunk they were written against. If the corpus changes,
  re-run the eval and review items whose expected chunk disappeared.
