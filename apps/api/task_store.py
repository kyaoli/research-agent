"""Transactional state for stage-1 conversations, tasks, and committed run events."""

import json
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from functools import partial
from time import monotonic
from uuid import uuid4

from research_core import observability
from research_core.pipeline_metrics import model_event, task_transition

from .business_store import BusinessStore, Connection, TaskError, now


TERMINAL = frozenset(("succeeded", "failed", "cancelled", "interrupted"))
RETRYABLE = TERMINAL - {"succeeded"}
TASK_FIELDS = (
    "id", "knowledge_base_id", "kind", "status", "stage", "created_at", "error", "result",
    "document_id", "conversation_id", "retry_of", "resume_of",
)
CHECKPOINT_SCHEMA = 1
_execution_lease = ContextVar("execution_lease", default=None)


class LeaseLost(TaskError):
    def __init__(self):
        super().__init__("LEASE_LOST", "此执行者的租约已失效。")


@contextmanager
def execution_lease(task_id: str, owner: str):
    # asyncio.to_thread copies this context into each synchronous store operation.
    token = _execution_lease.set((task_id, owner))
    try:
        yield
    finally:
        _execution_lease.reset(token)


def encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def notebook_observation(version: int, notes: list[dict], labels: dict[str, str]) -> dict:
    return {
        "status": "ok", "evidence": [], "candidates": [], "truncated": False,
        "degraded": False, "next_cursor": None, "error": None,
        "notebook": {"version": version, "notes": [
            {**note, "citations": [labels[key] for key in note["evidence_ids"] if key in labels]}
            for note in notes
        ]},
    }


def public_task(row: Mapping) -> dict:
    task = {field: row[field] for field in TASK_FIELDS}
    for field in ("error", "result"):
        if task[field] is not None:
            task[field] = json.loads(task[field])
    if row["kind"] == "answer":
        options = question_options(json.loads(row["payload"]))
        task.update({key: options[key] for key in ("mode", "allow_web", "web_domains", "web_date_from", "web_date_to")})
    return task


def question_options(payload: dict) -> dict:
    """Compare public request fields, keeping legacy question rows readable."""
    return {
        "question": payload["question"],
        "document_ids": sorted(set(payload["document_ids"])),
        "mode": payload.get("mode", "rag"),
        "allow_web": payload.get("allow_web", False),
        "web_domains": sorted(set(payload.get("web_domains", []))),
        "web_date_from": payload.get("web_date_from"),
        "web_date_to": payload.get("web_date_to"),
    }


class TaskStore(BusinessStore):
    def create_conversation(self, kb_id: str, *, owner_id: str = "demo") -> dict:
        record = (uuid4().hex, kb_id, "新对话", now(), owner_id)
        with self.connection(write=True) as db:
            db.execute("INSERT INTO conversations(id,knowledge_base_id,title,created_at,owner_id) VALUES (?, ?, ?, ?, ?)", record)
            return {"id": record[0], "knowledge_base_id": kb_id, "title": record[2], "created_at": record[3]}

    def list_conversations(self, kb_id: str, *, owner_id: str = "demo") -> list[dict]:
        with self.connection() as db:
            rows = db.execute(
                "SELECT id, knowledge_base_id, title, created_at FROM conversations WHERE knowledge_base_id=? AND owner_id=? ORDER BY created_at DESC",
                (kb_id, owner_id),
            )
            return [dict(row) for row in rows]

    def get_conversation(self, conversation_id: str, *, messages: bool = False, owner_id: str | None = None) -> dict:
        with self.connection() as db:
            result = dict(self._conversation(db, conversation_id, owner_id))
            result.pop("owner_id")
            if messages:
                rows = db.execute(
                    """SELECT id, role, content, created_at, task_id, citations, status
                       FROM messages WHERE conversation_id=? ORDER BY created_at,""" + ("ordinal" if db.postgres else "rowid"),
                    (conversation_id,),
                )
                result["messages"] = [dict(row, citations=json.loads(row["citations"])) for row in rows]
            return result

    def enqueue_ingest(self, kb_id: str, document_id: str, *, reindex: bool, owner_id: str = "demo") -> dict:
        with self.connection(write=True) as db:
            db.lock_document(document_id)
            existing = db.execute(
                """SELECT * FROM tasks WHERE document_id=? AND owner_id=? AND status IN ('queued', 'running')
                   ORDER BY created_at DESC LIMIT 1""",
                (document_id, owner_id),
            ).fetchone()
            if existing:
                return public_task(existing)
            return self._insert_task(
                db, kb_id, "ingest", {"document_id": document_id, "reindex": reindex}, document_id=document_id, owner_id=owner_id,
            )

    def last_ingest(self, document_id: str) -> dict | None:
        with self.connection() as db:
            task = db.execute(
                "SELECT * FROM tasks WHERE document_id=? ORDER BY created_at DESC LIMIT 1", (document_id,),
            ).fetchone()
            return public_task(task) if task else None

    def question_receipt(self, conversation_id: str, request_key: str) -> str:
        with self.connection() as db:
            row = db.execute(
                "SELECT id FROM tasks WHERE conversation_id=? AND request_key=?",
                (conversation_id, request_key),
            ).fetchone()
            if row is None:
                raise TaskError("NOT_FOUND", "尚未找到这次提交。")
            return row["id"]

    def enqueue_question(
        self, conversation_id: str, question: str, document_ids: list[str], *, request_key: str | None,
        options: dict | None = None,
    ) -> dict:
        request = question_options({**(options or {}), "question": question, "document_ids": document_ids})
        with self.connection(write=True) as db:
            conversation = self._conversation(db, conversation_id)
            if request_key:
                prior = db.execute(
                    "SELECT * FROM tasks WHERE conversation_id=? AND request_key=?",
                    (conversation_id, request_key),
                ).fetchone()
                if prior:
                    if question_options(json.loads(prior["payload"])) != request:
                        raise TaskError("CONFLICT", "这次提交的标识已用于另一条问题。")
                    return public_task(prior)
            else:
                pending = db.execute(
                    """SELECT * FROM tasks WHERE conversation_id=? AND kind='answer'
                       AND status IN ('queued', 'running') ORDER BY created_at""",
                    (conversation_id,),
                )
                prior = next((row for row in pending if question_options(json.loads(row["payload"])) == request), None)
                if prior:
                    return public_task(prior)
            task = self._insert_task(
                db, conversation["knowledge_base_id"], "answer", request,
                conversation_id=conversation_id, request_key=request_key, owner_id=conversation["owner_id"],
            )
            db.execute(
                """UPDATE conversations SET title=? WHERE id=? AND title='新对话'
                   AND (SELECT COUNT(*) FROM messages WHERE conversation_id=? AND role='user')=1""",
                (question[:60], conversation_id, conversation_id),
            )
            return task

    @staticmethod
    def _conversation(db: Connection, conversation_id: str, owner_id: str | None = None):
        sql = "SELECT * FROM conversations WHERE id=?"
        params = (conversation_id,)
        if owner_id is not None:
            sql += " AND owner_id=?"
            params += (owner_id,)
        row = db.execute(sql + db.for_update, params).fetchone()
        if row is None:
            raise TaskError("NOT_FOUND", "对话不存在。")
        return row

    @staticmethod
    def _row(db: Connection, task_id: str, owner_id: str | None = None):
        live = "(lease_expires_at IS NULL OR lease_expires_at > clock_timestamp())" if db.postgres else "1"
        sql = f"SELECT *, {live} AS lease_live FROM tasks WHERE id=?"
        params = (task_id,)
        if owner_id is not None:
            sql += " AND owner_id=?"
            params += (owner_id,)
        row = db.execute(sql + db.for_update, params).fetchone()
        if row is None:
            raise TaskError("NOT_FOUND", "任务不存在。")
        if db.for_update and row["lease_expires_at"] is not None:
            # SELECT ... FOR UPDATE can evaluate its projection *before* waiting
            # for a lock. Recheck the database clock after we own the row.
            row["lease_live"] = db.execute(
                "SELECT lease_expires_at > clock_timestamp() AS live FROM tasks WHERE id=?", (task_id,),
            ).fetchone()["live"]
        lease = _execution_lease.get()
        if lease and lease[0] == task_id and row["status"] == "running":
            if row["leased_by"] != lease[1] or not row["lease_live"]:
                raise LeaseLost()
        return row

    def _insert_task(
        self, db: Connection, kb_id: str, kind: str, payload: dict, *, owner_id: str,
        conversation_id: str | None = None, document_id: str | None = None,
        request_key: str | None = None, retry_of: str | None = None, resume_of: str | None = None,
    ) -> dict:
        task_id, created = uuid4().hex, now()
        if db.postgres and kind == "answer" and payload.get("mode") in {"agent", "research"}:
            # Different conversations can submit for the same owner concurrently.
            # Serialize admission only for this owner, after idempotency checks.
            db.execute("SELECT pg_advisory_xact_lock(hashtextextended(?, 1))", (owner_id,))
            active = db.execute("""SELECT COUNT(*) AS n FROM tasks
                WHERE owner_id=? AND lane='slow' AND status IN ('queued','running')""", (owner_id,)).fetchone()
            if active["n"] >= self.slow_quota:
                raise TaskError("RATE_LIMITED", "此账号的查证或深研在途任务已达上限，请稍后重试。")
        db.execute(
            """INSERT INTO tasks (id, knowledge_base_id, kind, status, stage, created_at, payload,
                   conversation_id, document_id, request_key, retry_of, resume_of, owner_id, request_id)
               VALUES (?, ?, ?, 'queued', 'queued', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (task_id, kb_id, kind, created, encode(payload), conversation_id, document_id, request_key, retry_of, resume_of, owner_id,
             observability.request_id() or task_id),
        )
        if conversation_id and retry_of is None:
            db.execute(
                "INSERT INTO messages(id,conversation_id,role,content,created_at,task_id,citations,status) VALUES (?, ?, 'user', ?, ?, ?, '[]', 'completed')",
                (uuid4().hex, conversation_id, payload["question"], created, task_id),
            )
        occurred_at = self._event(db, task_id, "progress", {"stage": "queued"})
        task = self._row(db, task_id)
        self._transition(db, task, "task.dispatched", "queued", occurred_at)
        return public_task(task)

    @staticmethod
    def _transition(db, task, name, status, occurred_at, *, worker_id=None):
        # Freeze scalar fields only. Never attach the prompt, result or DB row to a log.
        mode = "ingest" if task["kind"] == "ingest" else json.loads(task["payload"]).get("mode", "rag")
        db.telemetry_after_commit.append(partial(
            task_transition, name, request_id=task["request_id"] or task["id"], task_id=task["id"],
            worker_id=worker_id or task["leased_by"], lane=task["lane"], mode=mode, status=status,
            created_at=task["created_at"], occurred_at=occurred_at,
        ))

    @staticmethod
    def _event(db: Connection, task_id: str, event_type: str, data: dict) -> str:
        occurred_at = now()
        db.execute(
            """INSERT INTO run_events
               SELECT ?, COALESCE(MAX(seq), 0)+1, ?, ?, ? FROM run_events WHERE task_id=?""",
            (task_id, event_type, encode(data), occurred_at, task_id),
        )
        db.changed_tasks.add(task_id)
        return occurred_at

    def list_tasks(self, kb_id: str | None, *, owner_id: str = "demo") -> list[dict]:
        with self.connection() as db:
            if kb_id is None:
                rows = db.execute("SELECT * FROM tasks WHERE owner_id=? ORDER BY created_at DESC", (owner_id,))
            else:
                rows = db.execute(
                    "SELECT * FROM tasks WHERE knowledge_base_id=? AND owner_id=? ORDER BY created_at DESC", (kb_id, owner_id),
                )
            return [public_task(row) for row in rows]

    def get_task(self, task_id: str, *, owner_id: str | None = None) -> dict:
        with self.connection() as db:
            return public_task(self._row(db, task_id, owner_id))

    def research_work(self, task_id: str, *, entries=None, evidence=(), deadline=None) -> dict:
        from research_core.research import RESEARCH_MAX_NOTES, partial_report

        writing = entries is not None or bool(evidence)
        with self.connection(write=writing) as db:
            task = self._row(db, task_id)
            payload = json.loads(task["payload"])
            if payload.get("mode") != "research":
                raise TaskError("NOT_FOUND", "研究任务不存在。")
            if writing:
                if task["status"] != "running" or task["cancel_requested"] or not task["lease_live"]:
                    raise TaskError("CANCELLED", "任务已取消。")
                if deadline is not None and monotonic() >= deadline:
                    raise TaskError("DEADLINE_EXCEEDED", "研究已超过任务时限。")
            row = db.execute("SELECT data FROM research_work WHERE task_id=?", (task_id,)).fetchone()
            work = json.loads(row["data"]) if row else {"version": 0, "notes": [], "evidence": []}
            if writing:
                grants = {item["evidence_id"]: item for item in work["evidence"]}
                grants.update({item["evidence_id"]: item for item in evidence})
                notes = {item["subquestion"]: item for item in work["notes"]}
                for entry in entries or ():
                    key = entry["subquestion"]
                    if not set(entry.get("evidence_ids", ())) <= grants.keys():
                        raise TaskError("INVALID_CITATION", "笔记只能引用当前任务取得的资料。")
                    initial = {"subquestion": key, "finding": "", "gap": "", "conflict": "", "evidence_ids": []}
                    notes[key] = {**notes.get(key, initial), **entry}
                if len(notes) > RESEARCH_MAX_NOTES:
                    raise TaskError("INVALID_ARGUMENT", f"本次任务最多记录 {RESEARCH_MAX_NOTES} 个子问题。")
                work.update(notes=list(notes.values()), evidence=list(grants.values()))
                if entries is not None:
                    work["version"] += 1
                    notebook = notebook_observation(
                        work["version"], work["notes"], {key: item["label"] for key, item in grants.items()},
                    )
                    if len(encode(notebook).encode("utf-8")) > 32_000:
                        raise TaskError("INVALID_ARGUMENT", "研究笔记太长；请缩短已有笔记或减少新增内容。")
                db.execute(
                    "INSERT INTO research_work VALUES (?, ?) ON CONFLICT(task_id) DO UPDATE SET data=excluded.data",
                    (task_id, encode(work)),
                )
                if "frozen_document_ids" in payload:
                    checkpoint = {
                        "stage": "notes_saved" if entries is not None else "source_saved",
                        "scope": question_options(payload),
                        "document_ids": payload["frozen_document_ids"],
                        "work": work,
                    }
                    db.execute(
                        """INSERT INTO research_checkpoints VALUES (?, ?, ?, ?)
                           ON CONFLICT(task_id) DO UPDATE SET schema_version=excluded.schema_version,
                               created_at=excluded.created_at, data=excluded.data""",
                        (task_id, CHECKPOINT_SCHEMA, now(), encode(checkpoint)),
                    )
            result = json.loads(task["result"]) if task["result"] else {}
            report = result.get("report")
            scope = {
                "document_ids": payload.get("frozen_document_ids", payload["document_ids"]),
                **{key: payload.get(key, default) for key, default in (
                    ("allow_web", False), ("web_domains", []), ("web_date_from", None), ("web_date_to", None)
                )},
            }
            if report is None and task["status"] in {"failed", "interrupted"}:
                error = json.loads(task["error"]) if task["error"] else {}
                report = partial_report(
                    error.get("message", "研究未能完成，已保留任务中保存的资料。"),
                    goal=payload["question"], scope=scope,
                )
            return {
                "goal": payload["question"],
                "scope": scope,
                **work, "report": report,
            }

    def queue_counts(self) -> dict[tuple[str, str], int]:
        with self.connection() as db:
            rows = db.execute("""SELECT lane,status,count(*) AS n FROM tasks
                                 WHERE status IN ('queued','running') GROUP BY lane,status""")
            return {(row["lane"], row["status"]): row["n"] for row in rows}

    def claim(self, lane: str, *, leased_by: str | None = None, lease_seconds: float = 30) -> dict | None:
        # "answer" is retained for legacy offline callers; service loops select an exact lane.
        if lane not in {"answer", "fast", "slow", "ingest"}:
            raise ValueError("Unknown worker lane")
        scope = "kind=?" if lane == "answer" else "lane=?"
        with self.connection(write=True) as db:
            task = db.execute(
                f"""SELECT * FROM tasks WHERE {scope} AND status='queued' AND cancel_requested=0
                    ORDER BY created_at,id LIMIT 1""" + (" FOR UPDATE SKIP LOCKED" if db.postgres else ""),
                (lane,),
            ).fetchone()
            if task is None:
                return None
            task_id = task["id"]
            stage = "indexing" if task["kind"] == "ingest" else "retrieving"
            if db.postgres:
                db.execute("""UPDATE tasks SET status='running', stage=?, leased_by=?,
                              lease_expires_at=clock_timestamp() + ? * interval '1 second' WHERE id=?""",
                           (stage, leased_by or uuid4().hex, lease_seconds, task_id))
            else:
                db.execute("UPDATE tasks SET status='running', stage=? WHERE id=?", (stage, task_id))
            occurred_at = self._event(db, task_id, "progress", {"stage": stage})
            claimed = self._row(db, task_id)
            self._transition(db, claimed, "task.claimed", "running", occurred_at, worker_id=leased_by)
            return {**public_task(claimed), "payload": json.loads(task["payload"]), "owner_id": task["owner_id"],
                    "lane": task["lane"], "worker_id": leased_by or claimed["leased_by"],
                    "request_id": task["request_id"] or task_id}

    def renew(self, task_id: str, owner: str, seconds: float) -> bool:
        with self.connection(write=True) as db:
            db.execute("SELECT id FROM tasks WHERE id=?" + db.for_update, (task_id,))
            renewed = db.execute("""UPDATE tasks SET lease_expires_at=clock_timestamp() + ? * interval '1 second'
                WHERE id=? AND leased_by=? AND status='running' AND lease_expires_at > clock_timestamp()""",
                                 (seconds, task_id, owner))
            return renewed.rowcount == 1

    def events_after(self, task_id: str, after: int) -> tuple[list[dict], bool]:
        with self.connection() as db:
            task = self._row(db, task_id)
            rows = db.execute(
                """SELECT * FROM run_events WHERE task_id=? AND seq>? ORDER BY seq LIMIT 100""",
                (task_id, after),
            ).fetchall()
            events = [dict(row, data=json.loads(row["data"])) for row in rows]
            return events, task["status"] in TERMINAL and len(events) < 100

    def trace(self, task_id: str) -> list[dict]:
        with self.connection() as db:
            self._row(db, task_id)
            rows = db.execute(
                """SELECT * FROM run_events WHERE task_id=? AND type IN (
                       'checkpoint.restored', 'graph.decision', 'model.started', 'model.completed', 'tool.started', 'tool.completed',
                       'completed', 'failed', 'cancelled', 'interrupted') ORDER BY seq""",
                (task_id,),
            )
            return [dict(row, data=json.loads(row["data"])) for row in rows]

    def bind_agent_scope(self, task_id: str, document_ids: list[str]) -> None:
        with self.connection(write=True) as db:
            task = self._row(db, task_id)
            payload = json.loads(task["payload"])
            if task["status"] != "running" or task["cancel_requested"] or not task["lease_live"]:
                raise TaskError("CANCELLED", "任务已取消。")
            if task["resume_of"] and payload["frozen_document_ids"] != document_ids:
                raise TaskError("CONFLICT", "续跑不能更改原任务的文档范围。")
            payload["frozen_document_ids"] = document_ids
            db.execute("UPDATE tasks SET payload=? WHERE id=?", (encode(payload), task_id))

    def reserve_model_permit(self, task_id: str, deadline: float) -> None:
        from research_core.research import RESEARCH_MODELS

        with self.connection(write=True) as db:
            task = self._row(db, task_id)
            payload = json.loads(task["payload"])
            if payload.get("mode") != "research":
                raise TaskError("OUT_OF_SCOPE", "此任务没有研究模型许可。")
            if task["status"] != "running" or task["cancel_requested"] or not task["lease_live"]:
                raise TaskError("CANCELLED", "任务已停止。")
            if monotonic() >= deadline:
                raise TaskError("DEADLINE_EXCEEDED", "研究已超过任务时限。")
            issued = payload.get("model_permits", 0)
            if issued >= RESEARCH_MODELS:
                raise TaskError("BUDGET_EXCEEDED", "已达到研究模型调用上限。")
            payload["model_permits"] = issued + 1
            db.execute("UPDATE tasks SET payload=? WHERE id=?", (encode(payload), task_id))

    def tool_task_active(self, task_id: str) -> bool:
        with self.connection() as db:
            task = self._row(db, task_id)
            return task["status"] == "running" and not task["cancel_requested"] and bool(task["lease_live"])

    def record(self, task_id: str, event_type: str, data: dict, *, stage: str | None = None) -> None:
        with self.connection(write=True) as db:
            task = self._row(db, task_id)
            if task["status"] != "running":
                return
            if stage is not None and task["cancel_requested"]:
                return
            if stage is not None:
                db.execute("UPDATE tasks SET stage=? WHERE id=?", (stage, task_id))
            self._event(db, task_id, event_type, data)
            if event_type in {"model.completed", "graph.decision"}:
                db.telemetry_after_commit.append(partial(model_event, event_type, data))

    def request_cancel(self, task_id: str) -> dict:
        with self.connection(write=True) as db:
            task = self._row(db, task_id)
            if task["status"] not in TERMINAL and not task["cancel_requested"]:
                db.execute("UPDATE tasks SET cancel_requested=1, stage='cancel_requested' WHERE id=?", (task_id,))
                self._event(db, task_id, "progress", {"stage": "cancel_requested"})
                if task["status"] == "queued" and task["kind"] == "answer":
                    self._finalize(db, task, "cancelled", error={"code": "CANCELLED", "message": "任务已取消。"})
            return public_task(self._row(db, task_id))

    def stop_requested(self, task_id: str) -> bool:
        with self.connection() as db:
            task = self._row(db, task_id)
            return bool(task["cancel_requested"]) or task["status"] in TERMINAL

    def unclaimed_cancellations(self) -> list[dict]:
        with self.connection() as db:
            tasks = db.execute("SELECT * FROM tasks WHERE status='queued' AND cancel_requested=1")
            return [{**public_task(task), "payload": json.loads(task["payload"])} for task in tasks]

    def recoverable_tasks(self) -> list[dict]:
        with self.connection() as db:
            tasks = db.execute("SELECT * FROM tasks WHERE status IN ('queued', 'running')")
            return [{**public_task(task), "payload": json.loads(task["payload"])} for task in tasks]

    def recover_one(self, reconcile, interrupted: dict, cancelled: dict) -> bool:
        """Hold one expired row through filesystem reconciliation and terminal commit."""
        with self.connection(write=True) as db:
            task = db.execute("""SELECT * FROM tasks WHERE
                    (status='running' AND (lease_expires_at IS NULL OR lease_expires_at <= clock_timestamp()))
                    OR (status='queued' AND cancel_requested=1)
                ORDER BY created_at,id LIMIT 1 FOR UPDATE SKIP LOCKED""").fetchone()
            if task is None:
                return False
            status, error = ("cancelled", cancelled) if task["cancel_requested"] else ("interrupted", interrupted)
            self._settle(db, task, status, error, reconcile)
            if task["status"] == "running":
                self._transition(db, task, "task.lease_recovered", status, now())
            return True

    def settle_stopped(self, task_id: str, status: str, error: dict, reconcile, cancelled: dict) -> None:
        with self.connection(write=True) as db:
            task = self._row(db, task_id)
            if task["status"] in TERMINAL:
                return
            if task["cancel_requested"]:
                status, error = "cancelled", cancelled
            self._settle(db, task, status, error, reconcile)

    def _settle(self, db, task, status, error, reconcile):
        if task["kind"] == "ingest":
            document = reconcile({**public_task(task), "payload": json.loads(task["payload"])}, status, error["message"])
            if document is not None:
                self._finalize(db, task, "succeeded", result=document)
                return
        self._finalize(db, task, status, error=error)

    def finish(
        self, task_id: str, status: str, *, result: dict | None = None, error: dict | None = None,
        already_published: bool = False, deadline: float | None = None,
    ) -> dict:
        with self.connection(write=True) as db:
            task = self._row(db, task_id)
            if task["status"] not in TERMINAL:
                if task["cancel_requested"] and not already_published and status != "interrupted":
                    status = "cancelled"
                    result = None
                    error = {"code": "CANCELLED", "message": "任务已取消。"}
                if status == "succeeded" and deadline is not None and monotonic() >= deadline:
                    status = "failed"
                    result = None
                    error = {"code": "DEADLINE_EXCEEDED", "message": "查证超过任务时限。"}
                self._finalize(db, task, status, result=result, error=error)
            return public_task(self._row(db, task_id))

    def _finalize(
        self, db: Connection, task: Mapping, status: str, *,
        result: dict | None = None, error: dict | None = None,
    ) -> None:
        stage = "completed" if status == "succeeded" else status
        db.execute(
            "UPDATE tasks SET status=?, stage=?, error=?, result=?, leased_by=NULL, lease_expires_at=NULL WHERE id=?",
            (status, stage, encode(error) if error else None, encode(result) if result is not None else None, task["id"]),
        )
        if status == "succeeded" and task["kind"] == "answer":
            db.execute(
                "INSERT INTO messages(id,conversation_id,role,content,created_at,task_id,citations,status) VALUES (?, ?, 'assistant', ?, ?, ?, ?, 'completed')",
                (uuid4().hex, task["conversation_id"], result["answer"], now(), task["id"], encode(result["citations"])),
            )
        occurred_at = self._event(db, task["id"], stage, error or {"stage": stage})
        self._transition(db, task, "task.terminal", status, occurred_at)

    def retry(self, task_id: str, *, regenerate: bool = False) -> dict:
        with self.connection(write=True) as db:
            task = self._row(db, task_id)
            payload = json.loads(task["payload"])
            if regenerate:
                if task["status"] != "succeeded" or payload.get("mode") != "research":
                    raise TaskError("CONFLICT", "只能重新生成已完成的研究报告。")
            elif task["status"] not in RETRYABLE:
                raise TaskError("CONFLICT", "只能重试失败、取消或中断的任务。")
            prior = db.execute("SELECT * FROM tasks WHERE retry_of=?", (task_id,)).fetchone()
            if prior is not None and prior["resume_of"] is not None:
                raise TaskError("CONFLICT", "此任务已有续跑尝试，请从最新尝试继续操作。")
            if task["document_id"] and prior is None:
                db.lock_document(task["document_id"])
                prior = db.execute(
                    "SELECT * FROM tasks WHERE document_id=? AND owner_id=? AND status IN ('queued', 'running')",
                    (task["document_id"], task["owner_id"]),
                ).fetchone()
            if prior is not None:
                return public_task(prior)
            if not regenerate:
                payload.pop("frozen_document_ids", None)
            payload.pop("model_permits", None)
            return self._insert_task(
                db, task["knowledge_base_id"], task["kind"], payload,
                conversation_id=task["conversation_id"], document_id=task["document_id"], retry_of=task_id, owner_id=task["owner_id"],
            )

    def attempts(self, task_id: str) -> list[dict]:
        with self.connection() as db:
            root = self._row(db, task_id)
            while root["retry_of"]:
                root = self._row(db, root["retry_of"])
            attempts = [public_task(root)]
            while child := db.execute("SELECT * FROM tasks WHERE retry_of=?", (attempts[-1]["id"],)).fetchone():
                attempts.append(public_task(child))
            return attempts

    def resume_ancestors(self, task_id: str) -> tuple[str, ...]:
        with self.connection() as db:
            lineage = []
            row = self._row(db, task_id)
            while row["resume_of"]:
                lineage.append(row["resume_of"])
                row = self._row(db, row["resume_of"])
            return tuple(lineage)

    def web_retry_ancestors(self, task_id: str) -> tuple[str, ...]:
        with self.connection() as db:
            task = self._row(db, task_id)
            if task["kind"] != "answer" or task["resume_of"]:
                return ()
            scope = question_options(json.loads(task["payload"]))
            lineage = []
            row = task
            while row["retry_of"]:
                row = self._row(db, row["retry_of"])
                if (row["status"] not in RETRYABLE or row["kind"] != "answer"
                        or row["conversation_id"] != task["conversation_id"]
                        or row["knowledge_base_id"] != task["knowledge_base_id"]
                        or question_options(json.loads(row["payload"])) != scope):
                    break
                lineage.append(row["id"])
            return tuple(lineage)

    def _checkpoint(self, db: Connection, task: Mapping) -> dict:
        if task["status"] not in RETRYABLE or json.loads(task["payload"]).get("mode") != "research":
            raise TaskError("CONFLICT", "只能续跑失败、取消或中断的研究任务。")
        row = db.execute("SELECT * FROM research_checkpoints WHERE task_id=?", (task["id"],)).fetchone()
        if row is None or row["schema_version"] != CHECKPOINT_SCHEMA:
            raise TaskError("CONFLICT", "没有兼容的研究检查点，可以重新尝试。")
        payload = json.loads(task["payload"])
        try:
            checkpoint = json.loads(row["data"])
            matches = (
                checkpoint["stage"] in {"source_saved", "notes_saved"}
                and isinstance(checkpoint["work"]["notes"], list)
                and isinstance(checkpoint["work"]["evidence"], list)
                and isinstance(checkpoint["work"]["version"], int)
                and checkpoint["scope"] == question_options(payload)
                and isinstance(checkpoint["document_ids"], list)
                and checkpoint["document_ids"] == payload.get("frozen_document_ids")
            )
        except (KeyError, TypeError, ValueError):
            matches = False
        if not matches:
            raise TaskError("CONFLICT", "检查点与原研究范围不一致，可以重新尝试。")
        return {**checkpoint, "created_at": row["created_at"]}

    def resume_checkpoint(self, task_id: str) -> dict:
        with self.connection() as db:
            prior = db.execute("SELECT resume_of FROM tasks WHERE retry_of=?", (task_id,)).fetchone()
            if prior is not None and prior["resume_of"] != task_id:
                raise TaskError("CONFLICT", "此任务已有新的重试尝试，请从最新尝试继续操作。")
            return self._checkpoint(db, self._row(db, task_id))

    def resume_receipt(self, task_id: str) -> dict | None:
        with self.connection() as db:
            child = db.execute(
                "SELECT * FROM tasks WHERE retry_of=? AND resume_of=?", (task_id, task_id),
            ).fetchone()
            return public_task(child) if child is not None else None

    def resume(self, task_id: str) -> dict:
        with self.connection(write=True) as db:
            task = self._row(db, task_id)
            prior = db.execute("SELECT * FROM tasks WHERE retry_of=?", (task_id,)).fetchone()
            if prior is not None:
                if prior["resume_of"] == task_id:
                    return public_task(prior)
                raise TaskError("CONFLICT", "此任务已有新的重试尝试，请从最新尝试继续操作。")
            checkpoint = self._checkpoint(db, task)
            payload = json.loads(task["payload"])
            payload.pop("model_permits", None)
            child = self._insert_task(
                db, task["knowledge_base_id"], "answer", payload,
                conversation_id=task["conversation_id"], retry_of=task_id, resume_of=task_id, owner_id=task["owner_id"],
            )
            db.execute("INSERT INTO research_work VALUES (?, ?)", (child["id"], encode(checkpoint["work"])))
            created = checkpoint.pop("created_at")
            db.execute("INSERT INTO research_checkpoints VALUES (?, ?, ?, ?)",
                       (child["id"], CHECKPOINT_SCHEMA, created, encode(checkpoint)))
            self._event(db, child["id"], "checkpoint.restored", {
                "resumed_from": task_id,
                "stage": checkpoint["stage"],
                "evidence_count": len(checkpoint["work"]["evidence"]),
                "note_count": len(checkpoint["work"]["notes"]),
            })
            return child

    def task_payload(self, task_id: str) -> dict:
        with self.connection() as db:
            return json.loads(self._row(db, task_id)["payload"])
