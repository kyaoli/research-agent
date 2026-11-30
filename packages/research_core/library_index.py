"""Lexical and vector indexes used by the document library."""

import re
import unicodedata
from collections import defaultdict
from collections.abc import Sequence
from functools import cached_property
from uuid import UUID, uuid5

import jieba
from qdrant_client import QdrantClient, models
from qdrant_client.http.exceptions import UnexpectedResponse

from .contracts import Evidence
from .search import TextEmbedder


_QUERY_STOPWORDS = set(
    "a an and are at be by can could did do does for from had has have how in is it me of on or "
    "please s should tell than that the their then this to was were what when where which who why will with would "
    "的 了 吗 呢 是 和 与 或 为 在 有 多少 多久 什么 哪些 哪个 如何 怎么 请 问 是否 一共 还是".split()
)
_WORDS = re.compile(r"[^\W_]+", re.UNICODE)
_HAN = re.compile(r"[\u3400-\u9fff]")


def lexical_terms(text: str) -> list[str]:
    normalized = unicodedata.normalize("NFKC", text).casefold()
    segments = jieba.cut_for_search(normalized) if _HAN.search(normalized) else [normalized]
    return [word for segment in segments for word in _WORDS.findall(segment)]


def lexical_query(query: str) -> str | None:
    terms = list(dict.fromkeys(term for term in lexical_terms(query) if term not in _QUERY_STOPWORDS))
    # Only quote words emitted by the tokenizer. No input is interpreted as FTS syntax.
    return " OR ".join(f'"{term}"' for term in terms[:64]) or None


def focus_index(texts: Sequence[str], query: str, *, fallback: int = 0) -> int:
    """Choose the first passage with the best set of matching search terms."""
    terms = set(lexical_terms(query)) - _QUERY_STOPWORDS
    if not terms:
        return fallback
    weights = defaultdict(int)
    matches = []
    for text in texts:
        matching = terms.intersection(lexical_terms(text))
        matches.append(matching)
        for term in matching:
            weights[term] += 1
    return max(
        (index for index, matched in enumerate(matches) if matched),
        key=lambda index: sum(1 / weights[term] for term in matches[index]),
        default=fallback,
    )


def reciprocal_ranks(*rankings: Sequence[str]) -> list[tuple[str, float]]:
    scores = defaultdict(float)
    for ranking in rankings:
        for rank, evidence_id in enumerate(dict.fromkeys(ranking), start=1):
            scores[evidence_id] += 1 / (60 + rank)
    return sorted(scores.items(), key=lambda match: (-match[1], match[0]))


class QdrantIndex:
    def __init__(
        self, url: str, api_key: str | None, collection: str, namespace: str,
        *, score_threshold: float | None = 0.55,
    ):
        if score_threshold is not None and not -1 <= score_threshold <= 1:
            raise ValueError("score_threshold must be between -1 and 1")
        self.url = url
        self._api_key = api_key
        self.collection = collection
        self.namespace = namespace
        self.score_threshold = score_threshold

    @cached_property
    def client(self) -> QdrantClient:
        return QdrantClient(
            url=self.url, api_key=self._api_key, timeout=4, check_compatibility=False, trust_env=False,
        )

    def _prepare(self, dimension: int) -> None:
        if self.client.collection_exists(self.collection):
            return
        try:
            self.client.create_collection(
                self.collection, vectors_config=models.VectorParams(size=dimension, distance=models.Distance.COSINE),
            )
        except UnexpectedResponse as exc:
            if exc.status_code != 409:
                raise

        for name in ("namespace", "generation"):
            self.client.create_payload_index(
                self.collection, field_name=name, field_schema=models.PayloadSchemaType.KEYWORD, wait=True,
            )

    def add(self, generation_id: str, evidence: list[Evidence], embedder: TextEmbedder) -> None:
        for offset in range(0, len(evidence), 64):
            batch = evidence[offset : offset + 64]
            vectors = embedder.embed_passages([item.retrieval_text for item in batch])
            if vectors.ndim != 2 or len(vectors) != len(batch) or vectors.shape[1] == 0:
                raise ValueError("embedder must return one vector per evidence item")
            if offset == 0:
                self._prepare(vectors.shape[1])
            points = [
                models.PointStruct(
                    id=str(uuid5(UUID(generation_id), item.evidence_id)),
                    vector=vector.tolist(),
                    payload={"namespace": self.namespace, "generation": generation_id, "evidence_id": item.evidence_id},
                )
                for item, vector in zip(batch, vectors, strict=True)
            ]
            update = self.client.upsert(self.collection, points, wait=True, ordering=models.WriteOrdering.STRONG)
            if update.status != models.UpdateStatus.COMPLETED:
                raise RuntimeError("Qdrant did not finish indexing the evidence")

    def search(self, generations: list[str], vector: list[float], limit: int) -> list[str]:
        result = self.client.query_points(
            self.collection, query=vector, query_filter=self._filter(generations),
            score_threshold=self.score_threshold, limit=limit, with_payload=["evidence_id"],
        )
        return [point.payload["evidence_id"] for point in result.points]

    def remove(self, generation_id: str) -> None:
        try:
            update = self.client.delete(
                self.collection, models.FilterSelector(filter=self._filter([generation_id])),
                wait=True, ordering=models.WriteOrdering.STRONG,
            )
            if update.status != models.UpdateStatus.COMPLETED:
                raise RuntimeError("Qdrant did not finish clearing the generation")
        except UnexpectedResponse as exc:
            if exc.status_code != 404:
                raise

    def _filter(self, generations: list[str]) -> models.Filter:
        return models.Filter(must=[
            models.FieldCondition(key="namespace", match=models.MatchValue(value=self.namespace)),
            models.FieldCondition(key="generation", match=models.MatchAny(any=generations)),
        ])
