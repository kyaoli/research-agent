"""Run persisted document ingest, fixed Q&A, and Agent tasks."""

import asyncio
import json
import logging
import math
import os
import signal
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg_pool import PoolClosed

from research_core import Library, LibraryError, observability

from .agent_tools import AgentTools, MAX_TOOL_CALLS, citation_labels
from research_core.research import (
    RESEARCH_MODELS, RESEARCH_SECONDS, RESEARCH_TOOLS, covers_research_notes, matching_report_references,
    partial_report, valid_report_structure,
)
from .task_store import LeaseLost, TaskError, TaskStore, encode, execution_lease, notebook_observation


REFUSAL = "现有资料不足以回答这个问题。"
NO_ANSWER = "INSUFFICIENT_EVIDENCE"
MODEL_DEADLINE_MS = 110_000
AGENT_DEADLINE_SECONDS = 180
MAX_MODEL_ATTEMPTS = 6
MAX_MODEL_INPUT_BYTES = 15_000
MODEL_USAGE_KEYS = ("input_tokens", "output_tokens", "total_tokens", "cache_read_tokens", "cache_write_tokens")
MODEL_ERRORS = {
    "CANCELLED": "任务已取消。",
    "DEADLINE_EXCEEDED": "模型回答超时。",
    "EMPTY_MODEL_RESPONSE": "模型未返回有效回答。",
    "MODEL_OUTPUT_LIMIT": "模型回答超过输出上限。",
    "MODEL_INPUT_LIMIT": "模型请求超过输入上限。",
    "MODEL_REQUEST_FAILED": "模型服务暂时不可用。",
    "MODEL_TRANSPORT_FAILED": "连接模型服务时未收到 HTTP 响应。",
    "MODEL_PERMIT_UNAVAILABLE": "无法取得本次研究的模型调用许可。",
    "UNEXPECTED_TOOL_CALL": "模型返回了不受支持的工具调用。",
    "BUDGET_EXCEEDED": "查证达到模型、工具或证据额度，详见查证过程。",
    "RUN_FAILED": "模型未能完成查证，请查看查证过程。",
    "INVALID_REPORT": "模型生成的研究报告没有通过结构校验。",
    "INVALID_CITATION": "模型生成的报告使用了缺失或无效的引用。",
}
INTERRUPTED = {"code": "INTERRUPTED", "message": "应用重启时任务尚未完成，可以重新提交。"}
EXPIRED = {"code": "INTERRUPTED", "message": "执行者租约过期，已保存的研究记录可供重试或续跑。"}
CANCELLED = {"code": "CANCELLED", "message": "任务已取消。"}


async def supervise_database_loop(operation, *args) -> None:
    """Restart a scheduling loop after connectivity/transaction contention clears."""
    delay = 0.5
    while True:
        started = time.monotonic()
        try:
            await operation(*args)
            return
        except psycopg.OperationalError as error:
            code = error.sqlstate or ""
            transient = (not code or code.startswith(("08", "40", "53"))
                         or code in {"55P03", "57014", "57P01", "57P02", "57P03"})
            if isinstance(error, PoolClosed) or not transient:
                raise
            if time.monotonic() - started > 30:
                delay = 0.5
            logging.getLogger(__name__).warning("Worker database operation %s unavailable (%s), retry in %.1fs",
                                                operation.__name__, code or type(error).__name__, delay)
            await asyncio.sleep(delay)
            delay = min(8, delay * 2)


def public_record(record) -> dict:
    return record.model_dump(mode="json")


def source_url(document_id: str) -> str:
    return f"/api/documents/{document_id}/file"


class TaskWorker:
    def __init__(
        self, library: Library, store: TaskStore, root: Path, env: dict[str, str],
        mutation_lock: asyncio.Lock, ingest_timeout: int = 600, *,
        agent_tools: AgentTools | None = None, bridge_base_url: str | None = None,
    ):
        self.library = library
        self.store = store
        self.root = root
        self.env = env
        self.mutation_lock = mutation_lock
        self.ingest_timeout = ingest_timeout
        self.agent_tools = agent_tools
        self.bridge_base_url = bridge_base_url
        self.lease_seconds = float(env.get("RESEARCH_LEASE_SECONDS", 30))
        self.heartbeat_seconds = float(env.get("RESEARCH_HEARTBEAT_SECONDS", self.lease_seconds / 3))
        if not (math.isfinite(self.lease_seconds) and 0 < self.heartbeat_seconds < self.lease_seconds):
            raise ValueError("Heartbeat must be positive and shorter than the finite worker lease.")
        self.runner = (env.get("RESEARCH_RUNNER") or "langgraph").strip()
        if self.runner not in {"langgraph", "pi"}:
            raise ValueError("RESEARCH_RUNNER must be langgraph or pi.")

    def runner_command(self, entrypoint: str) -> list[str]:
        if self.runner == "langgraph":
            return [sys.executable, "-m", "apps.langgraph_runner", entrypoint]
        script = self.root / "apps" / "agent-runner" / "src" / f"{entrypoint}-cli.ts"
        return ["node", "--disable-warning=ExperimentalWarning", str(script)]

    def recover(self) -> None:
        if self.store.dsn is None:
            # Offline single-process fixtures retain the original restart semantics.
            for task in self.store.recoverable_tasks():
                self.finish_stopped(task, "interrupted", INTERRUPTED)
        else:
            self.recover_expired()

        # Registration and queue creation have separate owners. An upload whose
        # request died between those writes remains visible and can be retried.
        for kb in self.library.list_knowledge_bases():
            for doc in self.library.list_documents(kb.id):
                if doc.status in {"queued", "processing"} and self.store.last_ingest(doc.id) is None:
                    self.library.mark_ingest_stopped(doc.id, "interrupted", message=INTERRUPTED["message"])

    def recover_expired(self):
        while self.store.recover_one(self._reconcile_ingest, EXPIRED, CANCELLED):
            pass

    async def maintain(self) -> None:
        await supervise_database_loop(self._maintain)

    async def _maintain(self) -> None:
        while True:
            await asyncio.to_thread(self.recover_expired)
            await asyncio.sleep(min(self.heartbeat_seconds, 2))

    async def run(self, lane: str) -> None:
        await supervise_database_loop(self._run_lane, lane)

    async def _run_lane(self, lane: str) -> None:
        owner = f"{os.getpid()}:{lane}:{uuid4().hex}"
        next_cleanup = 0.0
        while True:
            if self.store.dsn is None and lane == "ingest":
                for stopped in await asyncio.to_thread(self.store.unclaimed_cancellations):
                    await asyncio.to_thread(self.finish_stopped, stopped, "cancelled", CANCELLED)
            task = await asyncio.to_thread(self.store.claim, lane, leased_by=owner, lease_seconds=self.lease_seconds)
            if task is None:
                if lane == "ingest" and time.monotonic() >= next_cleanup:
                    await self.clean_up_vectors()
                    next_cleanup = time.monotonic() + 30
                await asyncio.sleep(0.25)
                continue
            if self.store.dsn is None:
                await self.execute(task)
            else:
                with execution_lease(task["id"], owner):
                    work = asyncio.create_task(self.execute(task))
                    pulse = asyncio.create_task(self.heartbeat(task["id"], owner))
                    try:
                        done, _ = await asyncio.wait((work, pulse), return_when=asyncio.FIRST_COMPLETED)
                        for finished in done:
                            finished.result()
                    except LeaseLost:
                        # The reaper owns reconciliation after expiry. A stale worker
                        # must neither fail nor requeue the task.
                        pass
                    finally:
                        work.cancel()
                        pulse.cancel()
                        await asyncio.gather(work, pulse, return_exceptions=True)

    async def heartbeat(self, task_id: str, owner: str) -> None:
        while True:
            await asyncio.sleep(self.heartbeat_seconds)
            try:
                renewed = await asyncio.wait_for(
                    asyncio.to_thread(self.store.renew, task_id, owner, self.lease_seconds),
                    self.lease_seconds - self.heartbeat_seconds,
                )
            except TimeoutError:
                raise LeaseLost() from None
            if not renewed:
                raise LeaseLost()

    async def execute(self, task: dict) -> None:
        with observability.context(request_id=task.get("request_id") or task["id"], task_id=task["id"],
                                   lane=task.get("lane"), worker_id=task.get("worker_id")):
            await self._execute(task)

    async def _execute(self, task: dict) -> None:
        try:
            if task["kind"] == "ingest":
                await self.ingest(task)
            elif task["payload"].get("mode") in {"agent", "research"}:
                await self.research(task)
            else:
                await self.answer(task)
        except (LeaseLost, psycopg.Error):
            # A lost commit acknowledgement has an unknown outcome. Stop the
            # execution and let the reaper observe the durable publication state.
            raise
        except (TaskError, LibraryError) as error:
            status = "cancelled" if error.code == "CANCELLED" else "failed"
            await asyncio.to_thread(self.finish_stopped, task, status, {"code": error.code, "message": error.message})
        except Exception:
            await asyncio.to_thread(self.finish_stopped, task, "failed",
                                    {"code": "TASK_FAILED", "message": "任务执行失败，可以在任务面板重试。"})

    async def clean_up_vectors(self) -> None:
        try:
            await asyncio.to_thread(self.library.cleanup_vectors)
        except (LibraryError, OSError):
            # The library keeps unfinished cleanup in its durable outbox.
            pass

    def _reconcile_ingest(self, task: dict, status: str, message: str) -> dict | None:
        document_id = task["payload"]["document_id"]
        try:
            document = self.library.mark_ingest_stopped(
                document_id, status, attempt_id=task["id"], message=message,
            )
            if self.library.ingest_published(document_id, task["id"]):
                return public_record(document)
        except LibraryError as error:
            if error.code != "NOT_FOUND":
                raise
        return None

    def finish_stopped(self, task: dict, status: str, error: dict) -> None:
        self.store.settle_stopped(task["id"], status, error, self._reconcile_ingest, CANCELLED)

    async def ensure_active(self, task_id: str) -> None:
        if await asyncio.to_thread(self.store.stop_requested, task_id):
            raise TaskError(**CANCELLED)

    async def ingest(self, task: dict) -> None:
        document_id = task["payload"]["document_id"]
        command = [
            sys.executable, "-m", "research_core", "ingest", "--root", str(self.root),
            "--document-id", document_id, "--attempt-id", task["id"],
        ]
        if task["payload"]["reindex"]:
            command.append("--reindex")
        if task["retry_of"]:
            command.append("--reuse-parse")
        status, _ = await self.run_child(
            task["id"], command, timeout=self.ingest_timeout, stdin=None,
        )
        if await asyncio.to_thread(self.library.ingest_published, document_id, task["id"]):
            doc = await asyncio.to_thread(self.library.get_document, document_id)
            await asyncio.to_thread(
                self.store.finish, task["id"], "succeeded", result=public_record(doc), already_published=True,
            )
            return
        doc = await asyncio.to_thread(self.library.get_document, document_id)
        if status == 0 and not task["payload"]["reindex"] and doc.status == "ready":
            # A separate successful retry may have restored this document since
            # the original task failed. The core reuses that effective index.
            await asyncio.to_thread(self.store.finish, task["id"], "succeeded", result=public_record(doc))
            return
        if status != 0:
            # The core persists its safe error before exiting when possible.
            message = doc.error if isinstance(doc.error, str) else "文档处理失败。"
            raise TaskError("INGEST_FAILED", message)
        raise TaskError("INGEST_FAILED", "文档处理未提交索引。")

    async def answer(self, task: dict) -> None:
        started = time.monotonic()
        task_id = task["id"]
        payload = task["payload"]
        question = payload["question"]
        await self.ensure_active(task_id)
        search = await asyncio.to_thread(
            self.library.search, task["knowledge_base_id"], question, payload["document_ids"], 8,
            owner_id=task.get("owner_id"),
        )
        retrieval_ms = elapsed(started)
        await self.ensure_active(task_id)
        model_input, sources = prepare_question(question, search.results)
        usage, generation_ms, first_token_ms, answer = None, 0, None, NO_ANSWER
        if sources:
            await asyncio.to_thread(self.store.record, task_id, "progress", {"stage": "generating"}, stage="generating")
            generation_start = time.monotonic()

            async def record(event) -> None:
                nonlocal first_token_ms
                event_type, data = event.get("type"), event.get("data")
                if not isinstance(data, dict):
                    return
                if event_type == "text.delta" and isinstance(data.get("delta"), str):
                    if first_token_ms is None and data["delta"].strip():
                        first_token_ms = elapsed(started)
                    await asyncio.to_thread(self.store.record, task_id, event_type, {"delta": data["delta"]})
                elif event_type in {"model.started", "model.completed", "graph.decision"}:
                    await asyncio.to_thread(self.store.record, task_id, event_type, data)

            exit_code, events = await self.run_child(
                task_id,
                self.runner_command("qa"),
                timeout=MODEL_DEADLINE_MS / 1000 + 5,
                stdin=encode(model_input).encode("utf-8"),
                on_event=record,
            )
            generation_ms = elapsed(generation_start)
            terminal = events[-1] if events else None
            if exit_code or not terminal or terminal.get("type") != "run.completed":
                terminal_data = terminal.get("data", {}) if terminal else {}
                code = terminal_data.get("code") if isinstance(terminal_data, dict) else None
                code = code if isinstance(code, str) and code in MODEL_ERRORS else "MODEL_REQUEST_FAILED"
                raise TaskError(code, MODEL_ERRORS[code])
            result = terminal["data"]
            if result.get("model_attempts") != 1 or not isinstance(result.get("answer"), str):
                raise TaskError("MODEL_REQUEST_FAILED", "模型运行结果无效。")
            answer = result["answer"].strip()
            usage = next((event["data"].get("usage") for event in reversed(events)
                          if event.get("type") == "model.completed"), None)

        refused = answer == NO_ANSWER
        await asyncio.to_thread(self.store.record, task_id, "progress", {"stage": "validating"}, stage="validating")
        async with self.mutation_lock:
            if refused:
                answer, citations = REFUSAL, []
            else:
                citations = await asyncio.to_thread(
                    self.checked_citations, task["knowledge_base_id"], answer, sources,
                )
            result = {
                "answer": answer, "citations": citations, "refused": refused, "degraded": search.degraded,
                "timings": {
                    "retrieval_ms": retrieval_ms, "generation_ms": generation_ms,
                    "first_token_ms": first_token_ms, "total_ms": elapsed(started),
                },
                "usage": {key: usage.get(key) for key in MODEL_USAGE_KEYS} if isinstance(usage, dict) else None,
            }
            await asyncio.to_thread(self.store.finish, task_id, "succeeded", result=result)

    async def research(self, task: dict) -> None:
        started = time.monotonic()
        task_id = task["id"]
        payload = task["payload"]
        full_research = payload.get("mode") == "research"
        deadline = started + (RESEARCH_SECONDS if full_research else AGENT_DEADLINE_SECONDS)
        tools = self.agent_tools
        if not full_research and (tools is None or self.bridge_base_url is None):
            raise TaskError("SOURCE_UNAVAILABLE", "资料工具服务尚未配置。")

        async with self.mutation_lock:
            await self.ensure_active(task_id)
            if "frozen_document_ids" in payload:
                frozen = payload["frozen_document_ids"]
            else:
                docs = await asyncio.to_thread(self.library.list_documents, task["knowledge_base_id"])
                requested = set(payload["document_ids"])
                frozen = sorted(doc.id for doc in docs if doc.chunk_count and (not requested or doc.id in requested))
            await asyncio.to_thread(self.store.bind_agent_scope, task_id, frozen)
            if full_research and not frozen and not payload["allow_web"]:
                report = partial_report(
                    "没有可查文档且未开启联网", goal=payload["question"],
                    scope={"document_ids": frozen, "allow_web": False},
                )
                result = {
                    "answer": report["markdown"], "citations": [], "refused": True, "mode": "research",
                    "degraded": False, "report": report, "model_requests": 0, "tool_calls": 0,
                    "usage": None, "timings": {
                        "retrieval_ms": 0, "generation_ms": 0, "first_token_ms": None, "total_ms": elapsed(started),
                    },
                }
                await asyncio.to_thread(self.store.finish, task_id, "succeeded", result=result, deadline=deadline)
                return
        if tools is None or self.bridge_base_url is None:
            raise TaskError("SOURCE_UNAVAILABLE", "资料工具服务尚未配置。")
        await asyncio.to_thread(self.store.record, task_id, "progress", {"stage": "researching"}, stage="researching")

        first_token_ms = None
        waiting_for_model = False
        evidence_used = False

        async def record(event) -> None:
            nonlocal first_token_ms, waiting_for_model, evidence_used
            name, data = event.get("type"), event.get("data")
            if not isinstance(data, dict):
                return
            if name == "text.delta" and isinstance(data.get("delta"), str):
                if full_research:
                    return
                if not evidence_used:
                    return
                if first_token_ms is None and data["delta"].strip():
                    first_token_ms = elapsed(started)
                await asyncio.to_thread(self.store.record, task_id, name, {"delta": data["delta"]})
            elif name in {"model.started", "model.completed", "tool.started", "tool.completed", "graph.decision"}:
                if name == "tool.completed" and data.get("status") in {"ok", "partial"} and data.get("evidence_ids"):
                    waiting_for_model = True
                if name == "model.started" and waiting_for_model:
                    evidence_used = True
                await asyncio.to_thread(self.store.record, task_id, name, data)

        with tools.open_session(task, frozen, deadline) as session:
            restored_ids = set()
            checkpoint = None
            if task.get("resume_of"):
                async with self.mutation_lock:
                    await self.ensure_active(task_id)
                    work = await asyncio.to_thread(self.store.research_work, task_id)
                    await asyncio.to_thread(tools.restore_checkpoint, session, work)
                    restored_ids = set(session.ledger)
                    checkpoint = {
                        "notebook": notebook_observation(
                            work["version"], work["notes"],
                            {key: item["label"] for key, item in session.ledger.items()},
                        )["notebook"],
                        "evidence": [{**{key: item[key] for key in (
                            "evidence_id", "label", "text", "title", "source_id", "snapshot_id", "source_kind",
                            "fetched_at",
                        )}, "url": item["url"] if item["url"] and len(item["url"]) <= 300 else None}
                            for item in session.ledger.values()],
                    }
            remaining = max(0.0, deadline - time.monotonic())
            if remaining == 0:
                raise TaskError("DEADLINE_EXCEEDED", "查证超过任务时限。")
            model_input = {
                "question": payload["question"], "allow_web": session.allow_web,
                "bridge_url": f"{self.bridge_base_url}/internal/tasks/{task_id}/tools/",
                "bridge_token": session.token, "deadline_ms": int((time.time() + remaining) * 1000),
                "scope": {
                    "document_count": len(frozen), "web_domains": list(session.web_domains),
                    "web_date_from": payload["web_date_from"], "web_date_to": payload["web_date_to"],
                    "today_utc": datetime.now(UTC).date().isoformat(),
                },
            }
            if full_research:
                model_input["mode"] = "research"
                model_input["scope"]["explicit_documents"] = bool(payload["document_ids"])
                model_input["model_permit_url"] = f"{self.bridge_base_url}/internal/tasks/{task_id}/model-permit"
                if checkpoint is not None:
                    model_input["checkpoint"] = checkpoint
            exit_code, events = await self.run_child(
                task_id,
                self.runner_command("agent"),
                timeout=remaining, stdin=encode(model_input).encode("utf-8"), on_event=record,
            )
        terminal = events[-1] if events else None
        if exit_code or not terminal or terminal.get("type") != "run.completed":
            data = terminal.get("data", {}) if terminal else {}
            code = data.get("code") if isinstance(data, dict) else None
            code = code if isinstance(code, str) and code in MODEL_ERRORS else "MODEL_REQUEST_FAILED"
            raise TaskError(code, MODEL_ERRORS[code])
        final = terminal["data"]
        requested_models = sum(event.get("type") == "model.started" for event in events)
        called_tools = sum(event.get("type") == "tool.started" for event in events)
        if not 1 <= requested_models <= (RESEARCH_MODELS if full_research else MAX_MODEL_ATTEMPTS) or (
            called_tools > (RESEARCH_TOOLS if full_research else MAX_TOOL_CALLS)
        ):
            raise TaskError("BUDGET_EXCEEDED", MODEL_ERRORS["BUDGET_EXCEEDED"])
        if final.get("model_attempts") != requested_models or not isinstance(final.get("answer"), str):
            raise TaskError("RUN_FAILED", "模型运行结果无效。")
        answer = final["answer"].strip()
        model_results = [event["data"] for event in events if event.get("type") == "model.completed"]
        tool_results = [event["data"] for event in events if event.get("type") == "tool.completed"]
        circuit_open = any(
            event.get("type") == "graph.decision" and event["data"].get("node") == "circuit_breaker"
            for event in events
        )
        received = received_evidence(events, restored_ids) & set(final.get("evidence_ids", [])) & session.ledger.keys()
        refused = not received or answer == NO_ANSWER or answer.startswith(f"{NO_ANSWER}\n")
        await asyncio.to_thread(self.store.record, task_id, "progress", {"stage": "validating"}, stage="validating")
        async with self.mutation_lock:
            await self.ensure_active(task_id)
            if time.monotonic() >= deadline:
                raise TaskError("DEADLINE_EXCEEDED", "查证超过任务时限。")
            report = None
            if full_research:
                work = await asyncio.to_thread(self.store.research_work, task_id)
                report = await asyncio.to_thread(
                    self.checked_report, tools, session, received, answer, final.get("completion"), work, refused,
                )
                answer, citations = report["markdown"], report["citations"]
                refused = not citations
            elif refused:
                answer, citations = REFUSAL, []
                if not received and not frozen and not session.allow_web:
                    answer += "当前任务没有可查文档，联网未开启。"
                elif any(result["status"] == "error" for result in tool_results):
                    answer += "部分来源未能取得，详见查证过程。"
            else:
                citations = await asyncio.to_thread(tools.check_citations, session, received, answer)
            if time.monotonic() >= deadline:
                raise TaskError("DEADLINE_EXCEEDED", "查证超过任务时限。")
            result = {
                "answer": answer, "citations": citations, "refused": refused, "mode": payload.get("mode", "agent"),
                "degraded": circuit_open or any(result["degraded"] for result in tool_results),
                "timings": {
                    "retrieval_ms": sum(result["elapsed_ms"] for result in tool_results),
                    "generation_ms": sum(result["elapsed_ms"] for result in model_results),
                    "first_token_ms": first_token_ms, "total_ms": elapsed(started),
                },
                "usage": aggregate_usage(model_results),
                "model_requests": requested_models, "tool_calls": called_tools,
            }
            if report is not None:
                result["report"] = report
                await asyncio.to_thread(self.store.record, task_id, "progress", {"stage": "publishing"}, stage="publishing")
            await asyncio.to_thread(self.store.finish, task_id, "succeeded", result=result, deadline=deadline)

    @staticmethod
    def checked_report(tools, session, received, answer, completion, work, refused) -> dict:
        def fallback(reason):
            return partial_report(reason, goal=work.get("goal", ""), scope=work.get("scope"))

        if refused:
            return fallback("没有足够的可验证资料支持综合报告。")
        if completion not in ("complete", "partial") or not valid_report_structure(answer):
            return fallback("模型输出没有通过报告结构校验。")
        if not matching_report_references(answer):
            return fallback("报告正文引用与来源列表不一致。")
        try:
            citations = tools.check_citations(session, received, answer)
        except TaskError:
            return fallback("模型输出没有通过引用校验。")
        complete = completion == "complete" and covers_research_notes(answer, work["notes"], citations)
        return {
            "completion": "complete" if complete else "partial", "markdown": answer, "citations": citations,
            "reason": None if complete else "仍有资料不足、未解决的缺口或冲突，或报告未逐项呈现有引用的发现。",
        }

    def checked_citations(self, kb_id: str, answer: str, sources: dict) -> list[dict]:
        citations = []
        for label in citation_labels(answer, set(sources), maximum=8):
            item, text = sources[label]
            try:
                current = self.library.get_evidence(item.evidence_id)
                document = self.library.get_document(current.document_id)
                self.library.document_file(document.id)
            except LibraryError as error:
                if error.code != "NOT_FOUND":
                    raise
                raise TaskError("SOURCE_UNAVAILABLE", "回答使用的资料已不可用。") from None
            if document.knowledge_base_id != kb_id or current.document_id != item.document_id:
                raise TaskError("OUT_OF_SCOPE", "回答引用了资料库范围外的来源。")
            citations.append({
                "label": label, "evidence_id": item.evidence_id, "document_id": document.id,
                "filename": document.filename, "text": text,
                "locators": [loc.model_dump(mode="json", exclude_none=True) for loc in item.locators],
                "file_url": source_url(document.id),
            })
        return citations

    async def run_child(self, task_id: str, command: list[str], *, timeout: float, stdin: bytes | None, on_event=None):
        await self.ensure_active(task_id)
        deadline = time.monotonic() + timeout
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "apps.api.child_exec", str(os.getpid()), *command,
            cwd=self.root, env=self.env, stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, start_new_session=True,
        )
        events = []
        try:
            if stdin is not None:
                process.stdin.write(stdin)
                await process.stdin.drain()
                process.stdin.close()
            while True:
                await self.ensure_active(task_id)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TaskError("DEADLINE_EXCEEDED", "任务处理超时。")
                try:
                    line = await asyncio.wait_for(process.stdout.readline(), timeout=min(0.2, remaining))
                except TimeoutError:
                    continue
                if not line:
                    break
                if on_event is None:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    raise TaskError("MODEL_REQUEST_FAILED", "模型运行器返回无效事件。") from None
                if not isinstance(event, dict) or len(events) >= 10_000:
                    raise TaskError("MODEL_REQUEST_FAILED", "模型运行器事件无效或超过上限。")
                events.append(event)
                await on_event(event)
            exit_code = await asyncio.wait_for(process.wait(), timeout=max(0.1, deadline - time.monotonic()))
            return exit_code, events
        except TimeoutError:
            raise TaskError("DEADLINE_EXCEEDED", "任务处理超时。") from None
        finally:
            if process.returncode is None or on_event is not None:
                await terminate(process, on_event=on_event)


async def terminate(process: asyncio.subprocess.Process, *, on_event=None) -> None:
    async def drain() -> None:
        while line := await process.stdout.readline():
            if on_event is not None:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get("type") in {
                    "model.started", "model.completed", "tool.started", "tool.completed",
                }:
                    try:
                        await on_event(event)
                    except (LeaseLost, psycopg.Error):
                        # Discard stale accounting but keep draining/reaping the child.
                        continue
        await process.wait()

    if process.returncode is None:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    pending = asyncio.create_task(drain())
    try:
        await asyncio.wait_for(asyncio.shield(pending), timeout=2)
    except TimeoutError:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await pending


def elapsed(started: float) -> int:
    return round((time.monotonic() - started) * 1000)


def received_evidence(events: list[dict], restored: set[str] | frozenset[str] = frozenset()) -> set[str]:
    pending, delivered = set(), set()
    restored_attempts = {}
    for event in events:
        if event["type"] == "tool.completed" and event["data"]["status"] in {"ok", "partial"}:
            pending.update(event["data"]["evidence_ids"])
        elif event["type"] == "model.started":
            delivered.update(pending)
            attempt = event["data"].get("attempt")
            restored_attempts[attempt] = restored.intersection(event["data"].get("checkpoint_evidence_ids", []))
            pending.clear()
        elif event["type"] == "model.completed" and event["data"].get("status") == "ok":
            delivered.update(restored_attempts.pop(event["data"].get("attempt"), ()))
    return delivered


def aggregate_usage(results: list[dict]) -> dict | None:
    usage = [result.get("usage") for result in results]
    if not usage or not any(item is not None for item in usage):
        return None
    return {
        key: sum(item[key] for item in usage) if all(item is not None and item.get(key) is not None for item in usage) else None
        for key in MODEL_USAGE_KEYS
    }


def prepare_question(question: str, results) -> tuple[dict, dict]:
    request = {"question": question, "evidence": [], "deadline_ms": MODEL_DEADLINE_MS}
    sources = {}
    for item in results:
        label = f"E{len(sources) + 1}"
        text = item.text[:1_200].strip()
        if not text:
            continue
        request["evidence"].append({"label": label, "text": text})
        if len(encode(request).encode("utf-8")) > MAX_MODEL_INPUT_BYTES:
            request["evidence"].pop()
            break
        sources[label] = (item, text)
    return request, sources
