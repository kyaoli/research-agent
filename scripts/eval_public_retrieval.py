"""Measure passage retrieval on locally prepared public judgments without a server or chat model."""

import argparse
import json
import os
import platform
import sqlite3
import sys
from collections import defaultdict
from hashlib import sha256
from importlib.metadata import version
from math import ceil, log2
from pathlib import Path
from statistics import mean
from time import perf_counter

import numpy as np

from research_core.library import _CANDIDATE_COUNT, _SCHEMA, _lexical_candidates
from research_core.library_index import lexical_query, lexical_terms, reciprocal_ranks
from research_core.search import CpuCrossEncoder, CpuTextEmbedder, _normalize, rerank_order


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from evaluation.retrieval.schema import validate_dataset


MODES = ("bm25", "vector", "rrf", "rerank")
MEASURES = ("recall_at_5", "recall_at_8", "mrr", "mrr_at_8", "ndcg_at_8")


def ranking_metrics(ranking, relevant):
    """Binary pooled judgments, averaged per answerable query; MRR uses the entire candidate list."""
    gold = set(relevant)
    if not gold or len(ranking) != len(set(ranking)):
        raise ValueError("metrics require positive judgments and distinct candidate IDs")
    ranks = [rank for rank, pid in enumerate(ranking, 1) if pid in gold]
    hits8 = [rank for rank in ranks if rank <= 8]
    ideal = sum(1 / log2(1 + rank) for rank in range(1, min(len(gold), 8) + 1))
    return {
        "recall_at_5": sum(rank <= 5 for rank in ranks) / len(gold),
        "recall_at_8": len(hits8) / len(gold),
        "mrr": 1 / ranks[0] if ranks else 0.0,
        "mrr_at_8": 1 / hits8[0] if hits8 else 0.0,
        "ndcg_at_8": sum(1 / log2(1 + rank) for rank in hits8) / ideal,
    }


class PassageIndex:
    def __init__(self, db, passages, embedder):
        self.db = db
        self.embedder = embedder
        self.text_by_id = {p["id"]: p["text"] for p in passages}
        self.by_scope = {}
        db.row_factory = sqlite3.Row
        db.executescript(_SCHEMA)
        db.executemany("INSERT INTO core_evidence_fts VALUES (?, ?, ?, ?)", (
            (" ".join(lexical_terms(p["text"])), " ".join(lexical_terms(p["title"])), p["scope"], p["id"])
            for p in passages
        ))
        if embedder is None:
            return
        # Group similar lengths to limit padding during CPU indexing. Keep stable ID tie-breaks at query time.
        vectors = {}
        ordered = sorted(passages, key=lambda p: len(p["text"]))
        for start in range(0, len(ordered), 16):
            batch = ordered[start:start + 16]
            encoded = _normalize(embedder.embed_passages([p["text"] for p in batch]))
            if encoded.ndim != 2:
                raise ValueError("expected a matrix of passage vectors")
            vectors.update(zip([p["id"] for p in batch], encoded, strict=True))
        groups = defaultdict(list)
        for p in passages:
            groups[p["scope"]].append(p["id"])
        for scope, ids in groups.items():
            ids.sort()
            self.by_scope[scope] = (ids, np.stack([vectors[pid] for pid in ids]))

    def lexical(self, scope, query):
        match = lexical_query(query)
        return _lexical_candidates(self.db, match, [scope], limit=_CANDIDATE_COUNT) if match else []

    def dense(self, scope, query, threshold):
        ids, matrix = self.by_scope[scope]
        vector = _normalize(self.embedder.embed_query(query))
        scores = np.clip(np.einsum("ij,j->i", matrix, vector), -1, 1)
        order = np.argsort(-scores, kind="stable")[:_CANDIDATE_COUNT]
        return [ids[i] for i in order if threshold is None or scores[i] > threshold]

    def search(self, scope, query, mode, threshold, reranker, rerank_depth):
        lexical = self.lexical(scope, query) if mode != "vector" else []
        if mode == "bm25":
            return lexical
        dense = self.dense(scope, query, threshold)
        if mode == "vector":
            return dense
        ranked = [pid for pid, _ in reciprocal_ranks(lexical, dense)]
        if mode == "rerank" and min(rerank_depth, len(ranked)) > 1:
            head = ranked[:rerank_depth]
            order = rerank_order(reranker, query, [self.text_by_id[pid] for pid in head])
            ranked = [head[i] for i in order] + ranked[len(head):]
        return ranked


def summarize(rows):
    answerable = [r for r in rows if r["kind"] == "answerable"]
    negatives = [r for r in rows if r["kind"] == "unanswerable"]
    times = sorted(r["latency_ms"] for r in rows)
    return {
        "queries": len(rows), "answerable": len(answerable), "unanswerable": len(negatives),
        **{key: mean(r[key] for r in answerable) if answerable else None for key in MEASURES},
        "with_candidates": sum(bool(r["ranking"]) for r in rows),
        "unanswerable_with_candidates": sum(bool(r["ranking"]) for r in negatives),
        "unanswerable_candidate_rate": mean(bool(r["ranking"]) for r in negatives) if negatives else None,
        "p50_ms": times[ceil(0.50 * len(times)) - 1], "p95_ms": times[ceil(0.95 * len(times)) - 1],
    }


def benchmark(index, queries, *, modes, threshold, compare_threshold, reranker, rerank_depth):
    configs = [(mode, threshold) for mode in modes]
    if compare_threshold is not None:
        configs.extend((mode, compare_threshold) for mode in modes if mode in ("vector", "rrf"))
    records = defaultdict(list)
    for mode, cutoff in configs:
        q = queries[0]
        index.search(q["scope"], q["query"], mode, cutoff, reranker, rerank_depth)

    for i, q in enumerate(queries):
        # Rotate the first mode; each timer covers its own retrieval, including fresh query encoding.
        start_at = i % len(configs)
        for mode, cutoff in configs[start_at:] + configs[:start_at]:
            start = perf_counter()
            ranking = index.search(q["scope"], q["query"], mode, cutoff, reranker, rerank_depth)
            ms = (perf_counter() - start) * 1000
            row = {
                "id": q["id"], "dataset": q["dataset"], "language": q["language"], "kind": q["kind"],
                "ranking": ranking, "latency_ms": ms,
            }
            if q["kind"] == "answerable":
                row.update(ranking_metrics(ranking, q["relevant"]))
            records[mode, cutoff].append(row)
    results = []
    for (mode, cutoff), rows in records.items():
        groups = defaultdict(list)
        for row in rows:
            groups[row["dataset"]].append(row)
        results.append({
            "mode": mode, "threshold": cutoff if mode != "bm25" else None, "summary": summarize(rows),
            "by_dataset": {key: summarize(group) for key, group in groups.items()}, "queries": rows,
        })
    return results


def _threshold(value):
    if value.lower() == "none":
        return None
    try:
        cutoff = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("expected none or a cosine threshold in [-1, 1]") from None
    if not -1 <= cutoff <= 1:
        raise argparse.ArgumentTypeError("cosine threshold must be in [-1, 1]")
    return cutoff


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=ROOT / "artifacts/retrieval-public/dataset.json")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--modes", choices=MODES, nargs="+", default=list(MODES))
    parser.add_argument("--embed-model", default="sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2")
    parser.add_argument("--embed-path", type=Path, default=ROOT / "runtime/retrieval-models/multilingual")
    parser.add_argument("--rerank-model", default="Xenova/ms-marco-MiniLM-L-6-v2")
    parser.add_argument("--rerank-path", type=Path, default=ROOT / "runtime/retrieval-models/reranker")
    parser.add_argument("--rerank-depth", type=int, default=12)
    parser.add_argument("--threads", type=int, default=2)
    parser.add_argument("--threshold", type=_threshold, default=None)
    parser.add_argument("--compare-threshold", type=float, help="also measure vector and RRF with this cosine threshold")
    args = parser.parse_args()
    if not 1 <= args.rerank_depth <= _CANDIDATE_COUNT or args.threads < 1:
        parser.error("use a positive thread count and rerank depth within candidate depth")
    if len(args.modes) != len(set(args.modes)):
        parser.error("each mode must appear once")
    if args.compare_threshold is not None and (
        not -1 <= args.compare_threshold <= 1 or args.compare_threshold == args.threshold
    ):
        parser.error("comparison threshold must be distinct and within [-1, 1]")
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TOKENIZERS_PARALLELISM"] = "false"
    payload = args.dataset.read_bytes()
    dataset = json.loads(payload)
    validate_dataset(dataset)
    embedder = reranker = None
    if any(mode != "bm25" for mode in args.modes):
        if not args.embed_path.is_dir():
            parser.error(f"prepare local embedding weights first: {args.embed_path}")
        embedder = CpuTextEmbedder(args.embed_model, model_path=args.embed_path, threads=args.threads)
    if "rerank" in args.modes:
        if not args.rerank_path.is_dir():
            parser.error(f"prepare local reranker weights first: {args.rerank_path}")
        reranker = CpuCrossEncoder(args.rerank_model, model_path=args.rerank_path, threads=args.threads)

    db = sqlite3.connect(":memory:")
    try:
        started = perf_counter()
        index = PassageIndex(db, dataset["passages"], embedder)
        index_seconds = perf_counter() - started
        print(f"Indexed {len(dataset['passages'])} passages in {index_seconds:.1f}s", flush=True)
        results = benchmark(index, dataset["queries"], modes=args.modes, threshold=args.threshold,
                            compare_threshold=args.compare_threshold, reranker=reranker, rerank_depth=args.rerank_depth)
    finally:
        db.close()
    output = {
        "dataset_sha256": sha256(payload).hexdigest(), "passages": len(dataset["passages"]),
        "queries": len(dataset["queries"]), "candidate_depth_per_branch": _CANDIDATE_COUNT,
        "embedding_model": args.embed_model if embedder else None, "rerank_model": args.rerank_model if reranker else None,
        "rerank_depth": args.rerank_depth if reranker else None, "model_threads": args.threads,
        "index_seconds": index_seconds, "python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
        "versions": {pkg: version(pkg) for pkg in ("numpy", "onnxruntime", "fastembed", "jieba")},
        "variants": results,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for variant in results:
        print(variant["mode"], variant["threshold"], json.dumps(variant["summary"]))


if __name__ == "__main__":
    main()
