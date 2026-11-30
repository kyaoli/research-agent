import json

import pytest

from evaluation.external import judge


def test_published_receipts_replay_without_a_model(monkeypatch, capsys):
    monkeypatch.setattr(judge.sys, "argv", ["judge", "--provider", "both", "--receipts"])

    def unexpected_client(*args, **kwargs):
        pytest.fail("replay attempted to start an HTTP client")

    monkeypatch.setattr(judge.httpx, "Client", unexpected_client)
    assert judge.main() == 0
    result = json.loads(capsys.readouterr().out)
    cpa, deepseek = (result["providers"][name] for name in ("cpa", "deepseek"))
    assert cpa["summary"]["agreement"]["joint_exact"]["matches"] == 11
    assert deepseek["summary"]["agreement"]["joint_exact"]["matches"] == 10
    assert result["between_judges"]["evidence"]["matches"] == 25
    assert sum(row["deterministic"]["citations"]["verified"] for row in cpa["rows"]) == 337


def test_receipts_reject_changed_blinded_input():
    rows = judge.load_corpus(judge.HERE / "results.json")
    rows[0]["material"]["markdown"] += "\nChanged"
    with pytest.raises(ValueError, match="Changed prompt input"):
        judge.replay_receipts(rows, judge.RECEIPTS, ("cpa",))
