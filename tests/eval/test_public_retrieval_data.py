from pathlib import Path

import pytest


@pytest.fixture
def prep(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    from evaluation.retrieval import prepare
    return prepare


def test_qasper_native_labels_and_evidence_only_candidates(prep):
    def annotation(evidence):
        return {"unanswerable": False, "evidence": evidence}

    def query(qid, annotations):
        return {"question_id": qid, "question": "annotation-side query",
                "answers": [{"answer": a} for a in annotations]}

    paper = {
        "title": "Title",
        "full_text": [{"paragraphs": ["one", "two", "repeated", "repeated", " "]}],
        "qas": [
            query("positive", [annotation(["one", "two"]), annotation(["two"])]),
            query("negative", [{"unanswerable": True}, {"unanswerable": True}]),
            query("duplicate-text", [annotation(["repeated"])]),
            query("caption-only", [annotation(["figure 1"])]),
            query("empty-evidence", [annotation([])]),
            query("disagreement", [annotation(["one"]), {"unanswerable": True}]),
            query("missing-flag", [{"evidence": ["one"]}]),
            query("missing-evidence", [{"unanswerable": False}]),
            query("empty-annotations", []),
            {"question_id": "missing-annotations", "question": "missing"},
            {"question_id": "no-answer-field", "question": "missing", "answers": [{}]},
        ],
    }
    passages, queries = prep.paper_rows("test", paper)
    assert [p["text"] for p in passages] == ["one", "two", "repeated", "repeated"]
    assert all(set(p) == {"id", "text", "scope", "title"} for p in passages)
    assert {q["id"]: (q["kind"], q["relevant"]) for q in queries} == {
        "positive": ("answerable", ["qasper:test/0/0", "qasper:test/0/1"]), "negative": ("unanswerable", []),
    }


def test_cmrc_offsets_windows_and_incomplete_gold(prep):
    # Include a repeated span: only the source-annotated occurrence is relevant.
    text = "甲" * 100 + "。" + "乙" * 100 + "。甲甲"
    windows = list(prep.cmrc_windows(text))
    assert windows == [(0, 101), (101, len(text))]
    assert "".join(text[s:e] for s, e in windows) == text
    assert prep.cmrc_gold(text, windows, [{"text": "甲甲", "answer_start": 202}]) == {1}
    for invalid in ([], [{"text": "甲"}], [{"answer_start": 0}], [{"text": "甲", "answer_start": -1}],
                    [{"text": "。乙", "answer_start": 100}], [{"text": "甲", "answer_start": 101}]):
        assert prep.cmrc_gold(text, windows, invalid) is None


def test_scope_validation_rejects_foreign_gold(prep):
    corpus = {"passages": [{"id": "e1", "scope": "p1", "text": "a", "title": ""},
                           {"id": "e2", "scope": "p2", "text": "b", "title": ""}],
              "queries": [prep.question("q1", "p1", "qasper", "en", "question", ["e2"])]}
    with pytest.raises(ValueError, match="out-of-scope"):
        prep.validate_dataset(corpus)


def test_cmrc_question_without_answers_is_excluded(prep):
    source = {"data": [{"title": "标题", "paragraphs": [
        {"context": "正文", "id": "a", "qas": [{"question": "问题", "id": "q"}]},
    ]}]}
    passages, queries = prep.cmrc_slice(source)
    assert len(passages) == 1 and queries == []


def test_xquad_aligns_by_native_ids_and_excludes_source_language(monkeypatch, prep):
    from evaluation.retrieval import prepare_xquad as xquad

    def source(ctx, query):
        return {"data": [{"title": "English title", "paragraphs": [
            {"context": ctx, "qas": [{"id": "q", "question": query, "answers": [{"text": ctx, "answer_start": 0}]}]},
        ]}]}

    raw = {"xquad.en.json": source("English text", "English question"),
           "xquad.zh.json": source("中文内容", "中文问题")}
    monkeypatch.setattr(xquad, "load_pinned", lambda name, *_: raw[name])
    data = xquad.build(True)
    by_id = {p["id"]: p for p in data["passages"]}
    assert all(p["title"] == "" for p in by_id.values())
    assert {q["query"]: by_id[q["relevant"][0]]["text"] for q in data["queries"]} == {
        "中文问题": "English text", "English question": "中文内容",
    }
    raw["xquad.zh.json"]["data"][0]["paragraphs"][0]["qas"][0]["id"] = "different-id"
    with pytest.raises(ValueError, match="question IDs differ"):
        xquad.build(True)
