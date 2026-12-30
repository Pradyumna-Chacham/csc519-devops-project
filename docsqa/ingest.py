"""Build the Qdrant index from the corpus.

    python -m docsqa.ingest --corpus data/corpus.jsonl [--recreate] [--limit N]

Steps: load JSONL -> data contract -> embed (dense + BM25) -> upsert. Point ids are derived
from chunk ids, so re-running is idempotent. Writes a manifest (corpus hash, models, counts)
next to the corpus so a release can record exactly which index it was evaluated against.
"""

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

import numpy as np
from qdrant_client import QdrantClient, models

from docsqa.config import Settings, get_settings
from docsqa.contract import MIN_ROWS, check_corpus
from docsqa.retrieval import DENSE, SPARSE, Models, make_client, passage_text, point_id


def load_jsonl(path: Path) -> list[dict]:
    with path.open() as f:
        return [json.loads(line) for line in f if line.strip()]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def ensure_collection(client: QdrantClient, s: Settings, dim: int, recreate: bool) -> None:
    exists = client.collection_exists(s.collection)
    if exists and recreate:
        client.delete_collection(s.collection)
        exists = False
    if not exists:
        client.create_collection(
            s.collection,
            vectors_config={DENSE: models.VectorParams(size=dim, distance=models.Distance.COSINE)},
            # IDF is computed by Qdrant at query time, which is what makes these BM25 scores.
            sparse_vectors_config={SPARSE: models.SparseVectorParams(modifier=models.Modifier.IDF)},
        )


def embed_rows(rows: list[dict], m: Models, log=print) -> tuple[list, list]:
    """Dense vectors and (indices, values) sparse vectors for every row."""
    texts = [passage_text(r["title"], r["text"]) for r in rows]
    t0 = time.perf_counter()
    dense = [d.astype(np.float32) for d in m.dense.embed(texts, batch_size=64)]
    log(f"  dense embeddings: {len(dense)} in {time.perf_counter() - t0:.0f}s")
    sparse = [(e.indices, e.values) for e in m.sparse.embed(texts, batch_size=64)]
    return dense, sparse


def cache_path(cache_dir: Path, corpus_sha: str, s: Settings) -> Path:
    key = hashlib.sha256(f"{corpus_sha}|{s.dense_model}|{s.sparse_model}".encode()).hexdigest()
    return cache_dir / f"embeddings-{key[:16]}.npz"


def load_or_embed(rows: list[dict], m: Models, cache: Path | None, log=print):
    """Embedding the full corpus takes minutes on CPU; CI caches the result by content hash."""
    if cache and cache.exists():
        # Read each array once: every z[...] lookup on an NpzFile decompresses the whole array
        # again, and doing that per row took ~1.9 GB and OOM-killed ingest on the 3 GB CI VM.
        with np.load(cache) as z:
            dense, indices, values, offsets = (
                z["dense"],
                z["sparse_indices"],
                z["sparse_values"],
                z["sparse_offsets"],
            )
        if len(dense) == len(rows):
            sparse = [
                (indices[a:b], values[a:b]) for a, b in zip(offsets[:-1], offsets[1:], strict=True)
            ]
            log(f"  loaded embeddings from {cache}")
            return list(dense), sparse
    dense, sparse = embed_rows(rows, m, log)
    if cache:
        cache.parent.mkdir(parents=True, exist_ok=True)
        offsets = np.cumsum([0] + [len(i) for i, _ in sparse])
        np.savez_compressed(
            cache,
            dense=np.stack(dense),
            sparse_indices=np.concatenate([i for i, _ in sparse]).astype(np.int64),
            sparse_values=np.concatenate([v for _, v in sparse]).astype(np.float32),
            sparse_offsets=offsets,
        )
        log(f"  saved embeddings to {cache}")
    return dense, sparse


def ingest(
    rows: list[dict],
    s: Settings,
    client: QdrantClient | None = None,
    model_store: Models | None = None,
    recreate: bool = False,
    batch_size: int = 256,
    cache: Path | None = None,
    log=print,
) -> int:
    client = client or make_client(s)
    m = model_store or Models(s)
    dense_all, sparse_all = load_or_embed(rows, m, cache, log)
    ensure_collection(client, s, len(dense_all[0]), recreate)

    total = 0
    for start in range(0, len(rows), batch_size):
        batch = rows[start : start + batch_size]
        dense = dense_all[start : start + batch_size]
        sparse = sparse_all[start : start + batch_size]
        points = [
            models.PointStruct(
                id=point_id(r["id"]),
                vector={
                    DENSE: d.tolist(),
                    SPARSE: models.SparseVector(indices=sp[0].tolist(), values=sp[1].tolist()),
                },
                payload={
                    "chunk_id": r["id"],
                    "page_id": r["page_id"],
                    "url": r["url"],
                    "title": r["title"],
                    "section": r.get("section", ""),
                    "page_kind": r.get("page_kind", ""),
                    "text": r["text"],
                },
            )
            for r, d, sp in zip(batch, dense, sparse, strict=True)
        ]
        client.upsert(s.collection, points=points, wait=True)
        total += len(points)
    log(f"  upserted {total} points into {s.collection}")
    return total


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--corpus", type=Path, default=Path("data/corpus.jsonl"))
    ap.add_argument("--recreate", action="store_true", help="drop and rebuild the collection")
    ap.add_argument("--limit", type=int, default=None, help="only ingest the first N rows")
    ap.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="reuse/save embeddings here, keyed by corpus hash and model names",
    )
    ap.add_argument(
        "--skip-if-complete",
        action="store_true",
        help="exit early if the collection already has every row",
    )
    args = ap.parse_args(argv)
    s = get_settings()

    rows = load_jsonl(args.corpus)[: args.limit]
    report = check_corpus(rows, min_rows=1 if args.limit else MIN_ROWS)
    if not report.ok:
        print(f"DATA CONTRACT FAILED ({len(report.violations)} shown):", file=sys.stderr)
        for v in report.violations:
            print(f"  - {v}", file=sys.stderr)
        return 2
    print(f"data contract ok: {report.rows} rows")

    client = make_client(s)
    if args.skip_if_complete and client.collection_exists(s.collection) and not args.recreate:
        count = client.count(s.collection, exact=True).count
        if count == len(rows):
            print(f"collection {s.collection} already has {count} points; skipping")
            return 0

    t0 = time.perf_counter()
    corpus_sha = sha256_file(args.corpus)
    cache = cache_path(args.cache_dir, corpus_sha, s) if args.cache_dir and not args.limit else None
    n = ingest(rows, s, client=client, recreate=args.recreate, cache=cache)
    manifest = {
        "collection": s.collection,
        "corpus": str(args.corpus),
        "corpus_sha256": corpus_sha,
        "rows": n,
        "dense_model": s.dense_model,
        "sparse_model": s.sparse_model,
        "seconds": round(time.perf_counter() - t0, 1),
    }
    out = args.corpus.with_name("index_manifest.json")
    out.write_text(json.dumps(manifest, indent=2))
    print(json.dumps(manifest, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
