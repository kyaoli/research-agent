import numpy as np
import pytest
from pydantic import ValidationError

from research_core import Evidence, LocalDocumentSearch, Locator, SearchRequest


FIRST_TEXT = "设备 A 的电池续航为 12 小时。"
SECOND_TEXT = "设备 B 的电池续航为 8 小时。"


class SyntheticEmbedder:
    def embed_passages(self, texts):
        vectors = {
            FIRST_TEXT: [3, 0, 0],
            SECOND_TEXT: [1, 1, 0],
        }
        return np.array([vectors[text] for text in texts], dtype=np.float32)

    def embed_query(self, query):
        vectors = {"电池续航多久？": [1, 0, 0], "月球有多远？": [0, 0, 1]}
        return np.array(vectors[query], dtype=np.float32)


def make_evidence(document_id: str, text: str, page: int) -> Evidence:
    return Evidence(
        evidence_id=f"ev:{document_id}",
        source_id=document_id,
        snapshot_id=f"snap:{document_id}",
        document_id=document_id,
        title=document_id,
        text=text,
        retrieval_text=text,
        locators=[Locator(page_number=page)],
    )


def test_search_filters_scope_before_ranking_and_preserves_source_location():
    index = LocalDocumentSearch(
        [make_evidence("a", FIRST_TEXT, 2), make_evidence("b", SECOND_TEXT, 1)], SyntheticEmbedder()
    )
    result = index.search(SearchRequest(query="电池续航多久？", document_ids=["b"], limit=1))
    assert [item.text for item in result.results] == [SECOND_TEXT]
    assert result.results[0].snapshot_id == "snap:b"
    assert result.results[0].locators[0].page_number == 1
    assert result.truncated is False


def test_search_indicates_truncation_when_multiple_matches_fit_scope():
    index = LocalDocumentSearch(
        [make_evidence("a", FIRST_TEXT, 2), make_evidence("b", SECOND_TEXT, 1)], SyntheticEmbedder()
    )
    result = index.search(SearchRequest(query="电池续航多久？", document_ids=["a", "b"], limit=1))
    assert [item.text for item in result.results] == [FIRST_TEXT]
    assert result.results[0].score == 1.0
    assert result.truncated is True


def test_search_returns_empty_for_weak_matches_or_empty_scope():
    index = LocalDocumentSearch([make_evidence("a", FIRST_TEXT, 2)], SyntheticEmbedder())
    for request in (
        SearchRequest(query="月球有多远？", document_ids=["a"]),
        SearchRequest(query="电池续航多久？", document_ids=[]),
        SearchRequest(query="电池续航多久？", document_ids=["unknown"]),
    ):
        result = index.search(request)
        assert result.results == []
        assert result.truncated is False


def test_query_length_counts_original_input_before_trimming():
    query = "电池续航多久？"
    at_limit = query.rjust(500)
    assert SearchRequest(query=at_limit, document_ids=["a"]).query == query
    with pytest.raises(ValidationError):
        SearchRequest(query=" " + at_limit, document_ids=["a"])


def test_embedding_profiles_apply_their_own_query_prefix(tmp_path):
    from research_core.search import BGE_ZH, MULTILINGUAL_MINILM, CpuTextEmbedder

    class RecordingEncoder:
        def __init__(self, dimension):
            self.seen = []
            self.dimension = dimension

        def embed(self, text):
            self.seen.append(text)
            yield np.ones(self.dimension, dtype=np.float32)

    for model, dimension, prefix in [(BGE_ZH, 512, "为这个句子生成表示以用于检索相关文章："),
                                     (MULTILINGUAL_MINILM, 384, "")]:
        encoder = CpuTextEmbedder(model)
        encoder._model = RecordingEncoder(dimension)
        encoder.embed_passages(["source"])
        encoder.embed_query("question")
        assert encoder._model.seen == [["source"], prefix + "question"]

    (tmp_path / "config.json").write_text('{"hidden_size": 512}')
    with pytest.raises(ValueError, match="384"):
        CpuTextEmbedder(MULTILINGUAL_MINILM, model_path=tmp_path)


def test_cross_encoder_ties_preserve_rrf_order_and_reject_invalid_scores():
    from research_core.search import rerank_order

    class Reranker:
        def score(self, query, passages):
            return [float(p) for p in passages]

    assert rerank_order(Reranker(), "query", ["1", "2", "2"]) == [1, 2, 0]
    with pytest.raises(ValueError, match="finite score"):
        rerank_order(Reranker(), "query", ["inf"])


@pytest.mark.parametrize("value", ["nan", "inf", "-1.1", "1.1", "auto"])
def test_invalid_cosine_threshold_is_rejected(value):
    from research_core.search import configured_threshold

    with pytest.raises(ValueError):
        configured_threshold({"RESEARCH_VECTOR_SCORE_THRESHOLD": value})
