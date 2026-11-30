import sqlite3
from math import log2
from pathlib import Path

import numpy as np
import pytest


@pytest.fixture
def evaluation(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    import eval_public_retrieval

    return eval_public_retrieval


def test_binary_multiple_gold_and_first_relevant_after_eight(evaluation):
    ranking = [str(i) for i in range(1, 11)]
    result = evaluation.ranking_metrics(ranking, ["2", "7", "10", "missing"])
    assert result["recall_at_5"] == 1 / 4
    assert result["recall_at_8"] == 2 / 4
    assert result["mrr"] == result["mrr_at_8"] == 1 / 2
    ideal = sum(1 / log2(1 + rank) for rank in range(1, 5))
    assert result["ndcg_at_8"] == pytest.approx((1 / log2(3) + 1 / log2(8)) / ideal)
    late = evaluation.ranking_metrics(ranking, ["10"])
    assert late["mrr"] == 1 / 10 and late["mrr_at_8"] == late["ndcg_at_8"] == 0


def test_summary_separates_unanswerable_and_includes_their_latency(evaluation):
    def row(ranking, gold, ms):
        metrics = evaluation.ranking_metrics(ranking, gold) if gold else {}
        return dict(kind="answerable" if gold else "unanswerable", ranking=ranking, latency_ms=ms, **metrics)

    rows = [row(["a"], ["a", "b"], 1), row(["a"], ["a"], 2), row(["a"], [], 5), row([], [], 8)]
    summary = evaluation.summarize(rows)
    assert summary["queries"] == 4 and summary["answerable"] == 2
    assert summary["with_candidates"] == 3
    assert summary["recall_at_8"] == 0.75
    assert summary["p50_ms"] == 2 and summary["p95_ms"] == 8
    assert summary["unanswerable_candidate_rate"] == 0.5
    assert evaluation.summarize(rows[-2:])["mrr"] is None


@pytest.fixture
def dataset():
    return {
        "passages": [
            {"id": "p1", "scope": "A", "title": "", "text": "inspection"},
            {"id": "p2", "scope": "B", "title": "", "text": "inspection battery"},
            {"id": "p3", "scope": "A", "title": "", "text": "battery"},
        ],
        "queries": [
            {"id": "q", "scope": "A", "dataset": "sample", "language": "en", "query": "inspection",
             "relevant": ["p1"], "kind": "answerable"}
        ],
    }


@pytest.mark.parametrize("mutation", ["missing", "foreign", "duplicate", "false_negative"])
def test_dataset_contract_rejects_invalid_judgments(evaluation, dataset, mutation):
    q = dataset["queries"][0]
    if mutation == "missing":
        del q["relevant"]
    elif mutation == "foreign":
        q["relevant"] = ["p2"]
    elif mutation == "duplicate":
        q["relevant"] *= 2
    else:
        q["kind"] = "unanswerable"
    with pytest.raises(ValueError):
        evaluation.validate_dataset(dataset)


def test_modes_preserve_scope_and_reencode_each_query(evaluation, dataset, monkeypatch):
    class Embedder:
        query_calls = 0

        def embed_passages(self, texts):
            return np.array([[1., 0.] if text == "battery" else [0., 1.] for text in texts], dtype=np.float32)

        def embed_query(self, query):
            self.query_calls += 1
            return np.array([1., 0.], dtype=np.float32)

    def reverse(_model, query, texts):
        assert query == "inspection"
        assert sorted(texts) == ["battery", "inspection"]
        return [1, 0]

    monkeypatch.setattr(evaluation, "rerank_order", reverse)
    evaluation.validate_dataset(dataset)
    db = sqlite3.connect(":memory:")
    embedder = Embedder()
    try:
        index = evaluation.PassageIndex(db, dataset["passages"], embedder)
        results = evaluation.benchmark(
            index, dataset["queries"], modes=evaluation.MODES, threshold=None, compare_threshold=0.0,
            reranker=object(), rerank_depth=12,
        )
    finally:
        db.close()
    # Five dense-bearing variants each run once as warmup, then once timed.
    assert embedder.query_calls == 10
    rankings = {(v["mode"], v["threshold"]): v["queries"][0]["ranking"] for v in results}
    assert rankings["bm25", None] == ["p1"]
    assert rankings["vector", None] == ["p3", "p1"]
    assert rankings["vector", 0.0] == ["p3"]
    assert rankings["rrf", None] == ["p1", "p3"]
    assert rankings["rerank", None] == ["p3", "p1"]
    assert all("p2" not in ranking for ranking in rankings.values())
