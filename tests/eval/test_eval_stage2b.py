import json
import sys
from pathlib import Path

import httpx
import pytest


@pytest.fixture
def evaluation(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    import eval_stage2b

    return eval_stage2b


@pytest.mark.parametrize("retry", [False, True])
def test_saved_failure_needs_execute_to_submit(evaluation, monkeypatch, tmp_path, capsys, retry):
    gold_path = evaluation.ROOT / "tests/fixtures/stage2b/gold.json"
    _, _, _, digest = evaluation.read_dataset(gold_path)
    output = tmp_path / "answers.json"
    base_url = "http://evaluation.invalid"
    saved = {"task_id": "saved-task", "status": "failed", "trace": []}
    output.write_text(json.dumps({
        "schema_version": 1, "base_url": base_url, "dataset_sha256": digest,
        "cases": {"b01:agent": {"mode": "agent", "attempts": [saved]}},
    }))
    args = ["eval_stage2b.py", "--base-url", base_url, "--output", str(output),
            "--only", "b01", "--mode", "agent"]
    monkeypatch.setattr(sys, "argv", [*args, "--retry-failed"] if retry else args)
    original_client = httpx.Client
    calls = []

    def observe(request):
        calls.append((request.method, request.url.path))
        assert calls == [("GET", "/api/tasks/saved-task")]
        return httpx.Response(200, json={"id": "saved-task", "status": "failed"})

    def client(**kwargs):
        assert not retry, "Parser should reject retry before opening an HTTP client"
        return original_client(transport=httpx.MockTransport(observe), **kwargs)

    monkeypatch.setattr(evaluation.httpx, "Client", client)
    if retry:
        original_output = output.read_bytes()
        with pytest.raises(SystemExit) as error:
            evaluation.main()
        assert error.value.code == 2
        assert "--retry-failed requires --execute" in capsys.readouterr().err
        assert not calls and output.read_bytes() == original_output
    else:
        evaluation.main()
        assert calls == [("GET", "/api/tasks/saved-task")]
        assert json.loads(output.read_text())["cases"]["b01:agent"]["attempts"] == [saved]


def test_session_token_is_bound_to_configured_evaluation_url(monkeypatch):
    from scripts.workbench_eval import evaluation_headers

    origin = "http://evaluation.test:18114"
    monkeypatch.setenv("RESEARCH_EVAL_SESSION_TOKEN", "fixture-session")
    monkeypatch.setenv("RESEARCH_EVAL_ORIGIN", origin)
    assert evaluation_headers(origin) == {"Authorization": "Bearer fixture-session"}
    for foreign in ("https://evaluation.test:18114", "http://evaluation.test:18113", "http://other.test:18114"):
        with pytest.raises(ValueError, match="RESEARCH_EVAL_ORIGIN"):
            evaluation_headers(foreign)
