"""Metrics follow committed business events even on duplicate requests and rollbacks."""

from contextlib import closing
from uuid import uuid4

from prometheus_client import REGISTRY
import pytest

from apps.api.task_store import TaskStore
from research_core import observability


def sample(name, **labels):
    return REGISTRY.get_sample_value(name, labels) or 0


def test_transition_metrics_follow_commits_and_exclude_duplicates(tmp_path, monkeypatch):
    trace = uuid4().hex
    owner = f"77:fast:{uuid4().hex}"
    labels = dict(lane="fast", mode="rag", status="succeeded")
    wait = sample("research_task_queue_wait_seconds_count", lane="fast")
    done = sample("research_task_duration_seconds_count", **labels)
    usage = sample("research_model_tokens_total", kind="input_tokens")
    breaks = sample("research_graph_circuit_breaks_total")
    logged = []
    monkeypatch.setattr("research_core.pipeline_metrics.event", lambda name, **fields: logged.append((name, fields)))
    store = TaskStore(tmp_path)
    conversation = store.create_conversation("kb")["id"]
    with observability.context(request_id=trace):
        task = store.enqueue_question(conversation, "private question", [], request_key="same")
        assert store.enqueue_question(conversation, "private question", [], request_key="same") == task
    task_id = task["id"]
    assert store.queue_counts() == {("fast", "queued"): 1}

    with pytest.raises(RuntimeError), store.connection(write=True) as db:
        store._insert_task(db, "kb", "ingest", {}, owner_id="demo")
        raise RuntimeError("rollback")

    claimed = store.claim("fast", leased_by=owner)
    assert claimed["request_id"] == trace and claimed["worker_id"] == owner
    assert store.claim("fast") is None
    assert store.queue_counts() == {("fast", "running"): 1}
    store.record(task_id, "graph.decision", {"node": "circuit_breaker"})
    store.record(task_id, "graph.decision", {"node": "model"})
    store.record(task_id, "model.completed", {"usage": {"input_tokens": 4, "unknown": "private"}})
    with pytest.raises(RuntimeError), store.connection(write=True) as db:
        store._finalize(db, store._row(db, task_id), "interrupted")
        raise RuntimeError("rollback")
    for _ in range(2):
        store.finish(task_id, "succeeded", result={"answer": "private answer", "citations": []})
    assert not store.queue_counts()
    assert sample("research_task_queue_wait_seconds_count", lane="fast") == wait + 1
    assert sample("research_task_duration_seconds_count", **labels) == done + 1
    assert sample("research_model_tokens_total", kind="input_tokens") == usage + 4
    assert sample("research_graph_circuit_breaks_total") == breaks + 1
    assert [name for name, _ in logged] == ["task.dispatched", "task.claimed", "task.terminal"]
    assert all(fields["task_id"] == task_id and fields["request_id"] == trace for _, fields in logged)
    assert "private" not in repr(logged)


def test_version_two_row_and_lease_recovery(postgres_dsn):
    from apps.api.worker import EXPIRED, CANCELLED

    with closing(TaskStore.postgres(postgres_dsn)) as store:
        task_id = store.enqueue_ingest("kb", "doc", reindex=False)["id"]
        with store.connection(write=True) as db:
            db.execute("ALTER TABLE tasks DROP COLUMN request_id")
            db.execute("UPDATE business_schema SET version=2")
    with closing(TaskStore.postgres(postgres_dsn)) as upgraded:
        claimed = upgraded.claim("ingest")
        assert claimed["id"] == claimed["request_id"] == task_id
        before = sample("research_lease_recoveries_total", lane="ingest")
        with upgraded.connection(write=True) as db:
            db.execute("UPDATE tasks SET lease_expires_at=clock_timestamp()-interval '1 second'")
        assert upgraded.recover_one(lambda *args: None, EXPIRED, CANCELLED)
        assert not upgraded.recover_one(lambda *args: None, EXPIRED, CANCELLED)
        assert sample("research_lease_recoveries_total", lane="ingest") == before + 1


def test_malformed_historical_clock_and_metrics_failure_do_not_affect_delivery(tmp_path, monkeypatch):
    store = TaskStore(tmp_path)
    task_id = store.enqueue_ingest("kb", "doc", reindex=False)["id"]
    with store.connection(write=True) as db:
        db.execute("UPDATE tasks SET request_id=NULL,created_at=? WHERE id=?", ("bad legacy timestamp", task_id))
    notified = []
    store.notify_event = notified.append
    count = sample("research_task_queue_wait_seconds_count", lane="ingest")
    assert store.claim("ingest")["request_id"] == task_id
    assert sample("research_task_queue_wait_seconds_count", lane="ingest") == count

    def broken_sink(*args, **kwargs):
        raise ValueError()

    monkeypatch.setattr("apps.api.task_store.task_transition", broken_sink)
    assert store.finish(task_id, "interrupted")["status"] == "interrupted"
    assert notified == [task_id, task_id]
    assert store.events_after(task_id, 0)[1]
