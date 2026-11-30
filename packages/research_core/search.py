"""CPU retrieval models and local cosine search."""

import json
from collections.abc import Mapping, Sequence
from functools import cached_property
from os import environ
from pathlib import Path
from typing import Protocol

import numpy as np
from numpy.typing import NDArray

from .contracts import Evidence, SearchRequest, SearchResult


class TextEmbedder(Protocol):
    def embed_passages(self, texts: Sequence[str]) -> NDArray[np.float32]: ...

    def embed_query(self, query: str) -> NDArray[np.float32]: ...


BGE_ZH = "BAAI/bge-small-zh-v1.5"
MULTILINGUAL_MINILM = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
MINILM_RERANKER = "Xenova/ms-marco-MiniLM-L-6-v2"
_QUERY_PREFIX = {BGE_ZH: "为这个句子生成表示以用于检索相关文章：", MULTILINGUAL_MINILM: ""}
_DIMENSIONS = {BGE_ZH: 512, MULTILINGUAL_MINILM: 384}


class CpuTextEmbedder:
    def __init__(
        self, model_name: str, *, model_path: Path | None = None,
        cache_dir: Path | None = None, threads: int = 2,
    ) -> None:
        if model_name not in _QUERY_PREFIX:
            raise ValueError(f"Unsupported embedding model {model_name!r}. Choose from {list(_QUERY_PREFIX)}.")
        if threads < 1:
            raise ValueError("threads must be positive")
        self.model_name = model_name
        self.query_instruction = _QUERY_PREFIX[model_name]
        self.dimension = _DIMENSIONS[model_name]
        # Both supported exports use model_optimized.onnx. Catch a stale path
        # before opening a library under the wrong model name.
        if model_path is not None and (model_path / "config.json").is_file():
            config = json.loads((model_path / "config.json").read_text(encoding="utf-8"))
            if config.get("hidden_size") != self.dimension:
                raise ValueError(f"{model_path} does not match the {self.dimension}-dimensional model {model_name}")
        self.model_path = model_path
        self.cache_dir = cache_dir
        self.threads = threads

    @cached_property
    def _model(self):
        from fastembed import TextEmbedding

        return TextEmbedding(
            model_name=self.model_name,
            cache_dir=str(self.cache_dir) if self.cache_dir else None,
            specific_model_path=str(self.model_path) if self.model_path else None,
            threads=self.threads,
            providers=["CPUExecutionProvider"],
        )

    def embed_passages(self, texts: Sequence[str]) -> NDArray[np.float32]:
        vectors = np.asarray(list(self._model.embed(texts)), dtype=np.float32)
        if vectors.shape != (len(texts), self.dimension):
            raise ValueError(f"passage vectors do not match {self.model_name}")
        return vectors

    def embed_query(self, query: str) -> NDArray[np.float32]:
        vector = next(self._model.embed(self.query_instruction + query))
        if vector.shape != (self.dimension,):
            raise ValueError(f"query vector does not match {self.model_name}")
        return vector


class BgeSmallZhEmbedder(CpuTextEmbedder):
    model_name = BGE_ZH
    query_instruction = _QUERY_PREFIX[BGE_ZH]

    def __init__(
        self, *, model_path: Path | None = None, cache_dir: Path | None = None, threads: int = 2,
    ) -> None:
        super().__init__(
            BGE_ZH, model_path=model_path or _environment_path("RESEARCH_EMBED_MODEL_PATH"),
            cache_dir=cache_dir or _environment_path("RESEARCH_EMBED_CACHE_DIR"), threads=threads,
        )


def configured_path(root: Path, values: Mapping[str, str | None], key: str) -> Path | None:
    value = values.get(key)
    return root / Path(value).expanduser() if value else None


def configured_embedder(root: Path, values: Mapping[str, str | None]) -> CpuTextEmbedder:
    model_name = values.get("RESEARCH_EMBED_MODEL") or BGE_ZH
    model_path = configured_path(root, values, "RESEARCH_EMBED_MODEL_PATH")
    cache = configured_path(root, values, "RESEARCH_EMBED_CACHE_DIR")
    threads = int(values.get("RESEARCH_RETRIEVAL_THREADS") or "2")
    if model_name == BGE_ZH:
        existing = root / "runtime/fastembed-cache/fast-bge-small-zh-v1.5"
        if model_path is None and (existing / "model_optimized.onnx").is_file():
            model_path = existing
        return BgeSmallZhEmbedder(model_path=model_path, cache_dir=cache, threads=threads)
    return CpuTextEmbedder(model_name, model_path=model_path, cache_dir=cache, threads=threads)


def configured_threshold(values: Mapping[str, str | None]) -> float | None:
    raw = (values.get("RESEARCH_VECTOR_SCORE_THRESHOLD") or "0.55").strip().lower()
    if raw == "none":
        return None
    score = float(raw)
    if not -1 <= score <= 1:
        raise ValueError("RESEARCH_VECTOR_SCORE_THRESHOLD must be none or between -1 and 1")
    return score


class PassageReranker(Protocol):
    def score(self, query: str, passages: Sequence[str]) -> Sequence[float]: ...


class CpuCrossEncoder:
    def __init__(
        self, model_name: str = MINILM_RERANKER, *, model_path: Path | None = None,
        cache_dir: Path | None = None, threads: int = 2,
    ) -> None:
        if threads < 1:
            raise ValueError("threads must be positive")
        self.model_name = model_name
        self.model_path = model_path
        self.cache_dir = cache_dir
        self.threads = threads

    @cached_property
    def _model(self):
        from fastembed.rerank.cross_encoder import TextCrossEncoder

        return TextCrossEncoder(
            model_name=self.model_name,
            cache_dir=str(self.cache_dir) if self.cache_dir else None,
            specific_model_path=str(self.model_path) if self.model_path else None,
            threads=self.threads,
            providers=["CPUExecutionProvider"],
        )

    def score(self, query: str, passages: Sequence[str]) -> Sequence[float]:
        return list(self._model.rerank(query, passages))


def rerank_order(reranker: PassageReranker, query: str, passages: Sequence[str]) -> list[int]:
    """Sort pair scores descending, keeping the original order on ties."""
    scores = np.asarray(reranker.score(query, passages), dtype=np.float64)
    if scores.shape != (len(passages),) or not np.isfinite(scores).all():
        raise ValueError("reranker must return one finite score per passage")
    return sorted(range(len(passages)), key=scores.__getitem__, reverse=True)


class LocalDocumentSearch:
    def __init__(
        self,
        evidence: Sequence[Evidence],
        embedder: TextEmbedder | None = None,
        min_score: float | None = 0.55,
    ) -> None:
        if min_score is not None and not -1 <= min_score <= 1:
            raise ValueError("min_score must be between -1 and 1")
        self._evidence = tuple(item.model_copy(deep=True) for item in evidence)
        self._embedder = embedder if embedder is not None else BgeSmallZhEmbedder()
        self._min_score = min_score
        texts = [item.retrieval_text for item in self._evidence]
        if texts:
            vectors = self._embedder.embed_passages(texts)
            if vectors.ndim != 2 or len(vectors) != len(texts):
                raise ValueError("embedder must return one vector per evidence item")
            self._vectors = _normalize(vectors)
        else:
            self._vectors = np.empty((0, 0), dtype=np.float32)

    def search(self, request: SearchRequest) -> SearchResult:
        scope = set(request.document_ids)
        indices = [index for index, item in enumerate(self._evidence) if item.document_id in scope]
        if not indices:
            return SearchResult(query=request.query, results=[], truncated=False)

        query_vector = _normalize(self._embedder.embed_query(request.query))
        if query_vector.ndim != 1 or query_vector.shape[0] != self._vectors.shape[1]:
            raise ValueError("query vector must match the evidence vector dimension")
        scores = np.clip(self._vectors[indices] @ query_vector, -1, 1)
        ranked = sorted(
            ((float(score), index) for score, index in zip(scores, indices)
             if self._min_score is None or score >= self._min_score),
            key=lambda match: (-match[0], self._evidence[match[1]].evidence_id),
        )
        results = [
            self._evidence[index].model_copy(update={"score": score}, deep=True)
            for score, index in ranked[: request.limit]
        ]
        return SearchResult(query=request.query, results=results, truncated=len(ranked) > request.limit)


def _normalize(vectors: NDArray[np.float32]) -> NDArray[np.float32]:
    norms = np.linalg.norm(vectors, axis=-1, keepdims=True)
    if not np.isfinite(norms).all() or (norms == 0).any():
        raise ValueError("embeddings must have finite nonzero norms")
    return vectors / norms


def _environment_path(name: str) -> Path | None:
    value = environ.get(name)
    return Path(value).expanduser() if value else None
