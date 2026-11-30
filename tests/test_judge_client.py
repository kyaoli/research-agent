import json
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from evaluation.external.judge_client import Settings, score


MATERIAL = {
    "question": "What happened?",
    "gold": [{"id": "one", "criterion": "The task completed."}],
    "markdown": "The task completed [E1].",
    "excerpts": [{"label": "E1", "text": "The task completed."}],
}
GRADE = {
    "answer": "full",
    "evidence": True,
    "answer_reason": "Answers the question.",
    "evidence_reason": "The cited excerpt is direct.",
    "points": [{
        "id": "one", "coverage": "covered", "coverage_reason": "States completion.",
        "faithfulness": "supported", "faithfulness_reason": "E1 reports completion.", "labels": ["E1"],
    }],
    "flags": [],
}
SETTINGS = Settings("cpa", "https://judge.test/v1/chat/completions", "independent", "secret")


def completion(content=GRADE, finish="stop"):
    return httpx.Response(200, json={
        "choices": [{"finish_reason": finish, "message": {"content": json.dumps(content)}}],
        "usage": {"prompt_tokens": 30, "completion_tokens": 100, "total_tokens": 130},
    })


def test_retries_cache_and_offline_reparse(tmp_path):
    replies = iter([
        httpx.Response(429, headers={"Retry-After": "3"}),
        completion(dict(GRADE, evidence="true")),
        completion(),
    ])
    sent, delays = [], []

    def handler(request):
        sent.append(request)
        return next(replies)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        live = score(MATERIAL, SETTINGS, tmp_path, client, record_key="baseline", sleep=delays.append)
        replay = score(MATERIAL, SETTINGS, tmp_path, record_key="baseline", offline=True)
    assert replay == dict(live, cached=True)
    assert delays == [3, 2]
    assert [attempt["status"] for attempt in live["attempts"]] == ["http_429", "invalid_response", "ok"]
    assert live["judge"] == GRADE
    assert len(sent) == 3
    assert sent[0].headers["Authorization"] == "Bearer secret"
    assert b"baseline" not in sent[0].content and b"secret" not in sent[0].content
    cache = (tmp_path / f"{live['request_sha256']}.json").read_text()
    assert "secret" not in cache
    assert json.loads(cache)["attempts"][1]["raw_response"]
    assert score(MATERIAL, SETTINGS, tmp_path, record_key="candidate", offline=True)["error"] == "cache_miss"


def test_transport_exhaustion_requires_explicit_retry(tmp_path):
    calls = 0
    delays = []

    def handler(request):
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise httpx.ReadTimeout("sensitive exception detail", request=request)
        return completion()

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        failed = score(MATERIAL, SETTINGS, tmp_path, client, max_attempts=2, sleep=delays.append)
        assert score(MATERIAL, SETTINGS, tmp_path, client, max_attempts=2)["cached"]
        assert score(MATERIAL, SETTINGS, tmp_path, offline=True)["error"] == "no_valid_cached_grade"
        assert calls == 2 and delays == [1]
        assert failed["error"] == "transport_error" and failed["judge"] is None
        recovered = score(MATERIAL, SETTINGS, tmp_path, client, retry_failed=True)
        assert recovered["judge"] == GRADE
        assert len(recovered["attempts"]) == 3
    assert "sensitive exception detail" not in next(tmp_path.glob("*.json")).read_text()


@pytest.mark.parametrize("reply,status", [
    (httpx.Response(401), "http_401"),
    (completion(finish="length"), "invalid_response"),
    (httpx.Response(200, text="not JSON"), "invalid_response"),
])
def test_no_grade_for_invalid_or_incomplete_responses(tmp_path, reply, status):
    with httpx.Client(transport=httpx.MockTransport(lambda _: reply)) as client:
        result = score(MATERIAL, SETTINGS, tmp_path, client, max_attempts=1)
    assert result["judge"] is None and result["error"] == status


def test_permanent_http_error_does_not_use_remaining_attempts(tmp_path):
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(401))) as client:
        result = score(MATERIAL, SETTINGS, tmp_path, client, sleep=lambda _: pytest.fail("retried 401"))
    assert len(result["attempts"]) == 1


def test_identical_concurrent_requests_are_billed_once(tmp_path):
    with httpx.Client(transport=httpx.MockTransport(lambda _: completion())) as client:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: score(MATERIAL, SETTINGS, tmp_path, client), range(2)))
    assert sorted(item["cached"] for item in results) == [False, True]
    assert {item["request_sha256"] for item in results} == {results[0]["request_sha256"]}


def test_config_precedence_and_provider_payload(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text(
        "CPA_BASE_URL=https://file.test/v1/\nCPA_API_KEY=file-key\nJUDGE_CPA_MODEL=judge\n"
    )
    for key in ("CPA_BASE_URL", "CPA_API_KEY", "JUDGE_CPA_BASE_URL", "JUDGE_CPA_API_KEY", "JUDGE_CPA_MODEL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CPA_API_KEY", "environment-key")
    settings = Settings.load(tmp_path, "cpa")
    assert settings.endpoint == "https://file.test/v1/chat/completions"
    assert settings.model == "judge"
    assert settings.api_key == "environment-key" and "environment-key" not in repr(settings)
    assert Settings.load(tmp_path, "cpa", "override").model == "override"
    assert "thinking" not in settings.payload(MATERIAL)
    ds = Settings("deepseek", settings.endpoint, "deepseek-flash", "")
    assert ds.payload(MATERIAL)["thinking"] == {"type": "disabled"}
