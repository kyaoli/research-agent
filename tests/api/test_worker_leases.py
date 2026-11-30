"""Exercise lease, publication and admission races against independent PG sessions."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
import time

import pytest

from apps.api.task_store import LeaseLost, TaskError, TaskStore, execution_lease
from apps.api.worker import CANCELLED, EXPIRED, TaskWorker, public_record
from research_core import LibraryError
from tests.api.test_stage1 import library


@pytest.fixture
def store(postgres_dsn):
    store = TaskStore.postgres(postgres_dsn, slow_quota=2)
    try:
        yield store
    finally:
        store.close()


def question(store, conversation, key, mode="rag"):
    return store.enqueue_question(conversation, "source?", [], request_key=key, options={"mode": mode})


def expire(store, task_id):
    with store.connection(write=True) as db:
        db.execute("UPDATE tasks SET lease_expires_at=clock_timestamp()-interval '1 second' WHERE id=?", (task_id,))


def test_independent_lanes_skip_locked_and_keep_queued_on_startup(store, library):
    conversation = store.create_conversation("kb")["id"]
    slow = question(store, conversation, "slow", "research")
    first = question(store, conversation, "first-fast")
    second = question(store, conversation, "second-fast")
    ingest = store.enqueue_ingest("kb", "document", reindex=False)
    assert store.claim("slow", leased_by="research")["id"] == slow["id"]
    worker = TaskWorker(library, store, Path.cwd(), {}, asyncio.Lock())
    worker.recover()
    assert store.get_task(slow["id"])["status"] == "running"
    with store.connection(write=True) as db:
        db.execute("SELECT id FROM tasks WHERE id=? FOR UPDATE", (first["id"],))
        assert store.claim("fast", leased_by="fast-1")["id"] == second["id"]
    assert store.claim("fast", leased_by="fast-2")["id"] == first["id"]
    assert store.claim("ingest", leased_by="parser")["id"] == ingest["id"]
    assert store.claim("fast") is None


def test_concurrent_admission_and_idempotent_receipts(store):
    owner_a, owner_b = [store.demo_session()[0]["id"] for _ in range(2)]
    conversations = [store.create_conversation("kb", owner_id=owner_a)["id"] for _ in range(8)]

    def submit(conversation):
        try:
            return question(store, conversation, "stable-key", "agent")["id"]
        except TaskError as exc:
            assert exc.code == "RATE_LIMITED"
            return None

    with ThreadPoolExecutor(8) as threads:
        admitted = list(threads.map(submit, conversations))
    assert sum(bool(task_id) for task_id in admitted) == 2
    conversation = next(c for c, task_id in zip(conversations, admitted) if task_id)
    assert submit(conversation) in admitted
    assert question(store, store.create_conversation("kb", owner_id=owner_b)["id"], "bob", "research")
    assert question(store, conversations[0], "fast")
    store.request_cancel(store.question_receipt(conversation, "stable-key"))
    assert submit(conversations[admitted.index(None)])


def test_expired_lease_fences_publish_permit_and_only_one_reaper_finishes(store):
    conversation = store.create_conversation("kb")["id"]
    task_id = question(store, conversation, "stale", "research")["id"]
    store.claim("slow", leased_by="worker-a")
    assert store.renew(task_id, "worker-a", 10)
    assert not store.renew(task_id, "other", 10)
    expire(store, task_id)
    assert not store.renew(task_id, "worker-a", 10)
    assert not store.tool_task_active(task_id)
    with pytest.raises(TaskError):
        store.reserve_model_permit(task_id, float("inf"))
    with execution_lease(task_id, "worker-a"), pytest.raises(LeaseLost):
        store.finish(task_id, "succeeded", result={"answer": "stale", "citations": []})
    with ThreadPoolExecutor(6) as threads:
        changed = list(threads.map(lambda _: store.recover_one(None, EXPIRED, CANCELLED), range(6)))
    assert sum(changed) == 1
    assert [m["role"] for m in store.get_conversation(conversation, messages=True)["messages"]] == ["user"]
    with execution_lease(task_id, "worker-a"):
        assert store.finish(task_id, "succeeded", result={"answer": "stale", "citations": []})["status"] == "interrupted"
    events, complete = store.events_after(task_id, 0)
    assert complete and [e["type"] for e in events].count("interrupted") == 1


@pytest.mark.parametrize("operation", ["finish", "renew"])
def test_fence_rechecks_clock_after_waiting_for_unchanged_row(store, operation):
    task_id = question(store, store.create_conversation("kb")["id"], "blocked")["id"]
    store.claim("fast", leased_by="worker", lease_seconds=1.2)

    def write():
        if operation == "renew":
            assert not store.renew(task_id, "worker", 30)
        else:
            with execution_lease(task_id, "worker"), pytest.raises(LeaseLost):
                store.finish(task_id, "succeeded", result={"answer": "late", "citations": []})

    with ThreadPoolExecutor(1) as thread:
        with store.connection(write=True) as blocker:
            blocker.execute("SELECT id FROM tasks WHERE id=? FOR UPDATE", (task_id,))
            pending = thread.submit(write)
            # Wait until the SQL statement is actually blocked while the lease is live.
            while not blocker.execute("""SELECT EXISTS (SELECT 1 FROM pg_locks
                    WHERE pg_backend_pid()=ANY(pg_blocking_pids(pid))) AS blocked""").fetchone()["blocked"]:
                assert not pending.done()
                assert blocker.execute("SELECT lease_expires_at > clock_timestamp() AS live FROM tasks WHERE id=?",
                                       (task_id,)).fetchone()["live"]
                time.sleep(0.01)
            blocker.execute("""SELECT pg_sleep(GREATEST(0, EXTRACT(EPOCH FROM
                            (lease_expires_at - clock_timestamp())) + 0.1)) FROM tasks WHERE id=?""", (task_id,))
        pending.result(timeout=5)
    assert store.get_task(task_id)["status"] == "running"
    assert store.recover_one(None, EXPIRED, CANCELLED)


def test_background_heartbeat_keeps_long_running_task_live(store, library):
    async def scenario():
        worker = TaskWorker(library, store, Path.cwd(),
                            {"RESEARCH_LEASE_SECONDS": "0.6", "RESEARCH_HEARTBEAT_SECONDS": "0.08"}, asyncio.Lock())
        task_id = question(store, store.create_conversation("kb")["id"], "long")["id"]
        started = asyncio.Event()
        release = asyncio.Event()

        async def held_answer(task):
            started.set()
            await release.wait()
            await asyncio.to_thread(store.finish, task["id"], "succeeded", result={"answer": "done", "citations": []})

        worker.answer = held_answer
        async with asyncio.TaskGroup() as group:
            execution = group.create_task(worker.run("fast"))
            try:
                await asyncio.wait_for(started.wait(), 5)
                deadline = time.monotonic() + 1.4
                while time.monotonic() < deadline:
                    assert not await asyncio.to_thread(store.recover_one, None, EXPIRED, CANCELLED)
                    await asyncio.sleep(0.15)
                release.set()
                async with asyncio.timeout(5):
                    while (await asyncio.to_thread(store.get_task, task_id))["status"] == "running":
                        await asyncio.sleep(0.05)
                assert store.get_task(task_id)["status"] == "succeeded"
            finally:
                execution.cancel()

    asyncio.run(scenario())


def test_ingest_recovery_observes_publication_and_fences_late_child(store, library):
    kb = library.create_knowledge_base("index")
    worker = TaskWorker(library, store, Path.cwd(), {}, asyncio.Lock())
    for published in (True, False):
        doc, _ = library.register_upload(kb.id, "source.txt", BytesIO(f"test library {published}".encode()))
        task_id = store.enqueue_ingest(kb.id, doc.id, reindex=False)["id"]
        store.claim("ingest", leased_by="ingester")
        if published:
            expected = public_record(library.ingest(doc.id, attempt_id=task_id))
        expire(store, task_id)
        worker.recover_expired()
        task = store.get_task(task_id)
        if published:
            assert task["status"] == "succeeded" and task["result"] == expected
        else:
            assert task["status"] == "interrupted" and library.get_document(doc.id).status == "interrupted"
            with pytest.raises(LibraryError, match="尝试已结束"):
                library.ingest(doc.id, attempt_id=task_id)
            assert not library.ingest_published(doc.id, task_id)


def test_wake_is_after_commit_releases_connection_and_rollback_is_silent(postgres_dsn):
    store = TaskStore.postgres(postgres_dsn, pool_size=1)
    seen = []
    try:
        store.notify_event = lambda task_id: seen.append(store.events_after(task_id, 0)[0][-1]["seq"])
        task_id = question(store, store.create_conversation("kb")["id"], "key")["id"]
        with pytest.raises(RuntimeError), store.connection(write=True) as db:
            store._event(db, task_id, "progress", {})
            raise RuntimeError("rollback")
        assert seen == [1]
        store.request_cancel(task_id)  # cancellation and final event share one wakeup
        assert seen == [1, 3]
    finally:
        store.close()


def test_pool_exhaustion_recovers_queue_and_stops_uncertain_execution(postgres_dsn, library):
    async def scenario(store):
        worker = TaskWorker(library, store, Path.cwd(), {"RESEARCH_LEASE_SECONDS": "1",
                            "RESEARCH_HEARTBEAT_SECONDS": "0.1"}, asyncio.Lock())
        conv = store.create_conversation("kb")["id"]
        first = question(store, conv, "blocked")["id"]
        second = question(store, conv, "next")["id"]
        started, stopped = asyncio.Event(), asyncio.Event()

        async def answer(task):
            if task["id"] == first:
                started.set()
                try:
                    await asyncio.Future()
                finally:
                    stopped.set()
            await asyncio.to_thread(store.finish, task["id"], "succeeded", result={"answer": "ok", "citations": []})

        worker.answer = answer
        async with asyncio.TaskGroup() as group:
            with store.connection():
                lane = group.create_task(worker.run("fast"))
                reaper = group.create_task(worker.maintain())
                async with asyncio.timeout(4):
                    while store.pool.get_stats().get("requests_errors", 0) < 2:
                        await asyncio.sleep(0.03)
            try:
                await asyncio.wait_for(started.wait(), 5)
                with store.connection():
                    await asyncio.wait_for(stopped.wait(), 3)
                async with asyncio.timeout(6):
                    while (await asyncio.to_thread(store.get_task, first))["status"] != "interrupted":
                        await asyncio.sleep(0.05)
                    while (await asyncio.to_thread(store.get_task, second))["status"] != "succeeded":
                        await asyncio.sleep(0.05)
                messages = store.get_conversation(conv, messages=True)["messages"]
                assert [m["task_id"] for m in messages if m["role"] == "assistant"] == [second]
            finally:
                lane.cancel()
                reaper.cancel()

    store = TaskStore.postgres(postgres_dsn, pool_size=1)
    try:
        store.pool.timeout = 0.12
        asyncio.run(scenario(store))
    finally:
        store.close()


@pytest.mark.parametrize("committed", [False, True])
def test_uncertain_commit_never_replays_work_or_fails_lane(store, library, committed):
    import psycopg

    async def scenario():
        worker = TaskWorker(library, store, Path.cwd(), {"RESEARCH_LEASE_SECONDS": "0.7",
                            "RESEARCH_HEARTBEAT_SECONDS": "0.1"}, asyncio.Lock())
        conv = store.create_conversation("kb")["id"]
        first = question(store, conv, "ambiguous")["id"]
        second = question(store, conv, "next")["id"]
        ran = []

        async def answer(task):
            ran.append(task["id"])
            if task["id"] != first or committed:
                await asyncio.to_thread(store.finish, task["id"], "succeeded", result={"answer": "ok", "citations": []})
            if task["id"] == first:
                raise psycopg.OperationalError("connection closed during publication")

        worker.answer = answer
        async with asyncio.TaskGroup() as group:
            lane = group.create_task(worker.run("fast"))
            reaper = group.create_task(worker.maintain())
            try:
                expected = "succeeded" if committed else "interrupted"
                async with asyncio.timeout(6):
                    while (await asyncio.to_thread(store.get_task, first))["status"] != expected:
                        await asyncio.sleep(0.05)
                    while (await asyncio.to_thread(store.get_task, second))["status"] != "succeeded":
                        await asyncio.sleep(0.05)
            finally:
                lane.cancel()
                reaper.cancel()
        assert ran == [first, second]
        messages = store.get_conversation(conv, messages=True)["messages"]
        assert [m["task_id"] for m in messages if m["role"] == "assistant"] == ([first, second] if committed else [second])

    asyncio.run(scenario())
