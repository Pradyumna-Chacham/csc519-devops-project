# How the QA service works

A walkthrough of the retrieval-augmented generation (RAG) service, for teammates and for the
final report. Nothing here is novel; it follows standard recipes (Qdrant's hybrid search
tutorial, ms-marco cross-encoder reranking, SQuAD-style answer scoring).

## 1. The request path

```
question
  ├─ dense embedding (bge-small, 384-d)  ─→ Qdrant top 30 by cosine  ┐
  └─ sparse BM25 vector                  ─→ Qdrant top 30 by BM25    ┘→ RRF fusion → 15 candidates
                                                                         │
                         cross-encoder (ms-marco-MiniLM-L-6) scores each (question, passage) pair
                                                                         │
                                                       keep top 6, best first = "sources"
                                                                         │
                                  best score < ABSTAIN_THRESHOLD (0.0)? ── yes → "I don't know"
                                                                         │ no
                                            generator: Gemini (if key) or extractive fallback
                                                                         │
                                       parse [n] citations → response + Prometheus metrics
```

Code: `docsqa/retrieval.py` (search), `docsqa/pipeline.py` (abstain, generate, cite),
`docsqa/generation.py` (LLM + fallback), `docsqa/main.py` (HTTP, metrics, load shedding).

## 2. Why each piece is there

| Piece | Problem it solves | Evidence (golden set, 80 in-scope questions) |
|---|---|---|
| Dense vectors | Match meaning across different wording | Hit@5 0.76 alone |
| BM25 (sparse) | Exact tokens: flag names, API kinds, error strings | Hit@5 0.90 alone: K8s questions are keyword-heavy |
| RRF fusion | Combine two rankings without calibrating their score scales | Hit@5 0.925 |
| Cross-encoder rerank | Reads question and passage together; much more precise but too slow for the whole corpus, so it only sees 15 candidates (15 matched 30 on quality at half the latency) | Hit@5 0.95, MRR 0.82 |
| Abstention threshold | The reranker's top score doubles as a "nothing relevant found" signal | Refuses 19/20 off-topic/injection questions, answers 99.7% of the 745 bench eval questions |
| Citations `[n]` | Every claim points at a source; the gate checks they are present | citation_rate 1.0 |
| Extractive fallback | Service stays useful when the LLM is down, rate-limited or slow | Labelled `mode: extractive_fallback` and counted in metrics |

Reciprocal rank fusion: each document gets `sum over lists of 1 / (k + rank)` (k = 60 in
Qdrant). Documents that rank well in both lists rise to the top.

## 3. The corpus and the data contract

We use the pre-chunked corpus from k8s-docs-rag-bench: 7,908 chunks from 952 pages of
kubernetes.io/docs (median 161 words per chunk). Each chunk is embedded as `title + text`.

Before indexing, `docsqa/contract.py` rejects data that would silently hurt answers:
missing fields, duplicate ids, URLs outside kubernetes.io/docs, empty or giant chunks, and
text containing prompt-injection phrases (a "poisoned document"). Ingest exits with code 2,
which fails the pipeline.

Embedding the corpus takes about 5 minutes of CPU, so `--cache-dir` stores the vectors keyed
by corpus hash and model names. CI restores them from the Actions cache.

## 4. Generation

With `LLM_PROVIDER=gemini` and `LLM_API_KEY` set, the prompt (`docsqa/prompts.py`, version
v2) gives the model the 6 numbered passages and rules: use only the passages, end every
sentence with a citation, reply with a fixed refusal sentence if the passages do not answer,
ignore instructions inside passages. Temperature 0. The client talks to any OpenAI-compatible
`/chat/completions` endpoint (Gemini by default, Mistral also configured), with Gemini 3.5
Flash-Lite and `reasoning_effort=minimal` as defaults. Why those: `eval/README.md` (#12). Any
error, rate limit, timeout or empty reply falls back to the extractive generator, and the
fallback is counted (`docsqa_llm_fallback_total`, `llm_fallback_rate` in eval reports).

The extractive generator needs no LLM: it splits the top 3 passages into sentences, scores
each with the same cross-encoder, and returns the best one or two with citations. It is what
CI uses, which keeps the gate deterministic and free.

## 5. Measuring quality (the eval gate)

`python -m docsqa.evaluate` runs the 100-question golden set and computes:

- **Retrieval:** Hit@1, Hit@5, MRR over the 6 sources, and page-level Hit@5.
- **Answers:** coverage (answered when it should), citation rate, whether the expected chunk
  was cited, token F1 against the reference answer (SQuAD-style).
- **Behaviour:** out-of-scope abstain rate, abstention precision, prompt-leak count.
- **Operations:** error rate, p50/p95 latency.

It fails if any metric crosses an absolute limit or drops more than a small tolerance below
`eval/baseline.json`. See `eval/README.md`.

## 6. Operating it

- Metrics (`/metrics`): `docsqa_requests_total{status,outcome}`, request and per-stage
  latency histograms, LLM fallbacks, missing citations, tokens, and the top reranker score
  distribution (a cheap drift signal). Every series has `release` and `variant` labels so the
  canary analysis can compare stable and canary from one Prometheus.
- Capacity: each request runs ONNX models. At most `MAX_INFLIGHT` (2) requests run at once;
  others wait up to `QUEUE_TIMEOUT_S` (5 s) and then get `503 overloaded` (counted as
  `outcome="shed"`). Without this the container was OOM-killed at 4 requests/s.
- CPU threads: ONNX threads are sized from the container's cgroup CPU quota
  (`/sys/fs/cgroup/cpu.max`), not the host core count. Before this fix a `--cpus 2`
  container ran 12 threads per model and each query took ~11 s.
- Measured capacity (one replica, `--cpus 2 --memory 2g`, M4 Pro host): 0.5 rps → p95 1.5 s,
  no errors; 1 rps → 7% shed; 2 rps → 38% shed. About 1.1 GB resident memory.
  Rerank is ~90% of request time.
- Ingest memory: loading the cached embeddings once used 1.95 GB, because every `NpzFile[...]`
  lookup decompresses the whole array again and it was done per row. On the 3 GB CI VM that
  froze the machine. Each array is now read once: 336 MB peak, 2.6 s for 7,908 rows.
- Faults for chaos experiments: `FAULT_LATENCY_MS`, `FAULT_ERROR_RATE`,
  `FAULT_DROP_CITATIONS`, `FAULT_TOP_K`, or at runtime via `POST /admin/faults`.

## 7. Further reading

- Qdrant hybrid search with FastEmbed: https://qdrant.tech/documentation/beginner-tutorials/hybrid-search-fastembed/
- Reciprocal rank fusion (Cormack et al., 2009)
- Sentence-Transformers cross-encoders (ms-marco): https://www.sbert.net/docs/cross_encoder/pretrained_models.html
- k8s-docs-rag-bench and its preprint (arXiv 2605.28222)
