"""Workbench HTTP API, lane workers, and combined development entrypoint."""

import argparse
import asyncio
import fcntl
import json
import os
import re
import socket
import sqlite3
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Annotated, Literal

import psycopg
import uvicorn
from dotenv import dotenv_values
from fastapi import APIRouter, FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from psycopg_pool import PoolTimeout
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from starlette.datastructures import Headers, UploadFile
from starlette.exceptions import HTTPException
from starlette.formparsers import MultiPartException
from starlette.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.staticfiles import StaticFiles

from research_core import DeepSeekWebProvider, Library, LibraryError, WebError, WebResearch, WebScope

from research_core.library import workbench_data_dir
from research_core.observability import service_logging

from apps.observability import ObservedApplication, SSE_READS, metrics_response
from apps.rate_limit import RateExceeded, RateLimiter, rate_response

from .__main__ import tailscale_host
from .event_notifications import EventNotifications
from .mutation_lock import MutationLock
from .auth import Identifier, OwnedTask, User, auth_router, session_token
from .agent_tools import AgentTools, document_citation, web_citation
from .pdf_preview import preview_metadata
from .report_routes import report_router
from .task_store import TaskError, TaskStore, encode
from .worker import CANCELLED, TaskWorker, public_record


ROOT = Path(__file__).resolve().parents[2]
UPLOAD_BODY_LIMIT = 20 * 1024 * 1024 + 64 * 1024
JSON_BODY_LIMIT = 64 * 1024
STATUS = {
    "NOT_FOUND": 404,
    "UNAUTHORIZED": 401,
    "FORBIDDEN": 403,
    "OUT_OF_SCOPE": 403,
    "CONFLICT": 409,
    "RATE_LIMITED": 429,
    "FILE_TOO_LARGE": 413,
    "SOURCE_UNAVAILABLE": 503,
}
FILE_TYPES = {
    "pdf": ("application/pdf", "inline"),
    "txt": ("text/plain", "inline"),
    "md": ("text/plain", "inline"),
    "markdown": ("text/plain", "inline"),
    "docx": ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", "attachment"),
}

QuestionText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class NewKnowledgeBase(Input):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class NewConversation(Input):
    knowledge_base_id: Identifier


class NewQuestion(Input):
    conversation_id: Identifier
    question: QuestionText
    document_ids: list[Identifier] = Field(max_length=20)
    mode: Literal["rag", "agent", "research"] = "rag"
    allow_web: bool = False
    web_domains: list[Annotated[str, StringConstraints(min_length=1, max_length=253)]] = Field(
        default_factory=list, max_length=4,
    )
    web_date_from: Annotated[str, StringConstraints(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")] | None = None
    web_date_to: Annotated[str, StringConstraints(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")] | None = None

    @model_validator(mode="after")
    def validate_question_length(self):
        if self.mode != "research" and len(self.question) > 500:
            raise ValueError("文档问答和按需查证的问题最多 500 字符。")
        return self

    def options(self) -> dict:
        if not self.allow_web and (self.web_domains or self.web_date_from or self.web_date_to):
            raise TaskError("INVALID_ARGUMENT", "开启联网后才能设置站点和日期范围。")
        if self.allow_web and self.mode == "rag":
            raise TaskError("INVALID_ARGUMENT", "联网查证仅在 Agent 或研究模式可用。")
        try:
            scope = WebScope(
                domains=self.web_domains,
                date_from=date.fromisoformat(self.web_date_from) if self.web_date_from else None,
                date_to=date.fromisoformat(self.web_date_to) if self.web_date_to else None,
            )
        except ValueError:
            raise TaskError("INVALID_ARGUMENT", "网页日期须为有效日期。") from None
        return {
            "mode": self.mode, "allow_web": self.allow_web, "web_domains": list(scope.domains),
            "web_date_from": self.web_date_from, "web_date_to": self.web_date_to,
        }


def failure(status: int, code: str, message: str, *, headers: dict | None = None) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status, headers=headers)


class BodyLimit(MultiPartException):
    pass


class RequestBoundary:
    """Apply the workbench's host, origin, and payload limits before dispatch."""

    def __init__(self, app, host: str | None):
        self.app = app
        self.host = host

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        host = headers.get("host", "")
        if self.host is not None and host != self.host:
            return await failure(403, "UNTRUSTED_HOST", "请通过应用的 Tailscale 地址访问。")(scope, receive, send)
        method = scope["method"]
        if method not in {"GET", "HEAD", "OPTIONS"}:
            origin = headers.get("origin")
            if headers.get("sec-fetch-site") == "cross-site" or (
                origin is not None and origin != f"{scope['scheme']}://{host}"
            ):
                return await failure(403, "ORIGIN_REJECTED", "应用只接受来自本站的更改。")(scope, receive, send)

        upload = method == "POST" and scope["path"] == "/api/documents"
        limit = UPLOAD_BODY_LIMIT if upload else JSON_BODY_LIMIT
        length = headers.get("content-length", "")
        if length and (not length.isascii() or not length.isdecimal() or len(length) > 16 or int(length) > limit):
            return await failure(413, "FILE_TOO_LARGE", "请求超过大小限制。")(scope, receive, send)
        size = 0

        async def bounded_receive():
            nonlocal size
            message = await receive()
            if message["type"] == "http.request":
                size += len(message.get("body", b""))
                if size > limit:
                    if upload:
                        raise BodyLimit("UPLOAD_BODY_LIMIT")
                    raise HTTPException(413)
            return message

        async def send_private(message):
            if message["type"] == "http.response.start" and scope["path"].startswith("/api/"):
                headers = [(key, value) for key, value in message.get("headers", []) if key != b"cache-control"]
                message = {**message, "headers": [*headers, (b"cache-control", b"no-store, no-transform")]}
            await send(message)

        await self.app(scope, bounded_receive, send_private)


def bridge_router(tools: AgentTools, store: TaskStore) -> APIRouter:
    router = APIRouter()

    @router.post("/internal/tasks/{task_id}/model-permit")
    async def model_permit(request: Request, task_id: Identifier):
        session = tools.authorize(task_id, request.headers.get("authorization", ""))
        if session is None or not session.research:
            return failure(401, "UNAUTHORIZED", "需要本次研究的服务凭证。")
        try:
            await asyncio.to_thread(store.reserve_model_permit, task_id, session.deadline)
        except TaskError as error:
            return failure(429 if error.code == "BUDGET_EXCEEDED" else 409, error.code, error.message)
        return {"ok": True}

    @router.post("/internal/tasks/{task_id}/tools/{name}")
    async def agent_tool(request: Request, task_id: Identifier, name: Identifier):
        session = tools.authorize(task_id, request.headers.get("authorization", ""))
        if session is None:
            return failure(401, "UNAUTHORIZED", "需要本次运行的服务凭证。")
        if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
            return failure(415, "INVALID_ARGUMENT", "工具参数须使用 JSON。")
        try:
            payload = await request.json()
        except ValueError:
            payload = None
        return await tools.execute(session, name, payload, request.is_disconnected)

    return router


class WorkbenchApp(ObservedApplication, FastAPI):
    pass


def create_stage1_app(
    library: Library,
    *,
    root: Path = ROOT,
    store: TaskStore | None = None,
    env: dict[str, str] | None = None,
    host: str | None = None,
    serve_web: bool = True,
    start_workers: bool = True,
    worker_only: bool = False,
    slots: dict[str, int] | None = None,
    web_research: WebResearch | None = None,
) -> FastAPI:
    config = env if env is not None else dict(os.environ)
    owns_store = store is None
    if store is None:
        if not config.get("RESEARCH_DATABASE_URL"):
            raise ValueError("需要配置 PostgreSQL 业务库 RESEARCH_DATABASE_URL。")
        store = TaskStore.postgres(
            config["RESEARCH_DATABASE_URL"], pool_size=int(config.get("RESEARCH_PG_POOL_SIZE") or 8),
            slow_quota=int(config.get("RESEARCH_USER_SLOW_QUOTA") or 2),
        )
    if store.dsn is not None:
        store.bind_library(library.namespace)
    mutation_lock = MutationLock(library.data_dir / ".mutation.lock")
    notifications = EventNotifications(config.get("RESEARCH_REDIS_URL"), library.namespace)
    store.notify_event = notifications.publish
    rate = RateLimiter(config, library.namespace)
    web = web_research if web_research is not None else WebResearch(
        library.data_dir, DeepSeekWebProvider(api_key=config.get("DEEPSEEK_API_KEY", "")), cache=library.cache,
    )
    tools = AgentTools(library, store, web)
    base_url = f"http://{host}" if host is not None else None
    worker = TaskWorker(library, store, root, config, mutation_lock, agent_tools=tools, bridge_base_url=base_url)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        try:
            # A shared lock permits peers but excludes offline migration/backup tools.
            with (library.data_dir / ".workbench.lock").open("a") as live:
                fcntl.flock(live, fcntl.LOCK_SH | fcntl.LOCK_NB)
                async with asyncio.TaskGroup() as group:
                    jobs = []
                    if notifications.url and not worker_only:
                        jobs.append(group.create_task(notifications.listen()))
                    if start_workers:
                        async with mutation_lock:
                            await asyncio.to_thread(worker.recover)
                        if store.dsn is None:
                            lanes = {"ingest": 1, "answer": 1}
                        else:
                            lanes = slots if slots is not None else {"fast": 1, "slow": 1, "ingest": 1}
                            jobs.append(group.create_task(worker.maintain()))
                        for lane, count in lanes.items():
                            jobs.extend(group.create_task(worker.run(lane)) for _ in range(count))
                    try:
                        yield
                    finally:
                        for job in jobs:
                            job.cancel()
        finally:
            notifications.close()
            rate.close()
            if owns_store:
                store.close()

    app = WorkbenchApp(
        lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False,
    )
    app.add_middleware(RequestBoundary, host=host)
    app.state.task_store = store
    app.state.rate_limiter = rate
    app.add_exception_handler(RateExceeded, rate_response)
    app.include_router(bridge_router(tools, store))
    app.state.task_worker = worker
    app.state.agent_tools = tools

    @app.exception_handler(TaskError)
    @app.exception_handler(LibraryError)
    @app.exception_handler(WebError)
    async def domain_error(_: Request, error: TaskError | LibraryError | WebError):
        if error.code == "NOT_FOUND":
            return failure(404, "NOT_FOUND", "没有找到该内容。")
        return failure(STATUS.get(error.code, 400), error.code, error.message)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_: Request, __: RequestValidationError):
        return failure(422, "INVALID_ARGUMENT", "请求格式与接口约定不符。")

    @app.exception_handler(HTTPException)
    async def http_error(_: Request, error: HTTPException):
        if error.status_code == 404:
            return failure(404, "NOT_FOUND", "没有找到该内容。")
        if error.status_code == 413 or error.detail == "UPLOAD_BODY_LIMIT":
            return failure(413, "FILE_TOO_LARGE", "请求超过大小限制。")
        if error.status_code == 405:
            return failure(405, "METHOD_NOT_ALLOWED", "请求方法不受支持。", headers=error.headers)
        return failure(error.status_code, "INVALID_ARGUMENT", "请求格式无效。")

    @app.exception_handler(PoolTimeout)
    async def store_busy(_: Request, __: PoolTimeout):
        return failure(503, "SOURCE_UNAVAILABLE", "业务数据库繁忙，请稍后重试。", headers={"Retry-After": "1"})

    @app.exception_handler(Exception)
    async def unexpected_error(_: Request, __: Exception):
        return failure(500, "INTERNAL_ERROR", "应用暂时无法完成请求。")

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/metrics")
    def metrics():
        return metrics_response(store)

    if worker_only:
        return app
    app.include_router(auth_router(store, library))

    @app.get("/api/knowledge-bases")
    def list_knowledge_bases(user: User):
        return {"items": [public_record(item) for item in library.list_knowledge_bases(owner_id=user["id"])]}

    @app.post("/api/knowledge-bases", status_code=201)
    def create_knowledge_base(body: NewKnowledgeBase, user: User):
        rate.check("write", user["id"])
        return public_record(library.create_knowledge_base(body.name, owner_id=user["id"]))

    @app.get("/api/knowledge-bases/{knowledge_base_id}")
    def get_knowledge_base(knowledge_base_id: Identifier, user: User):
        return public_record(library.require_knowledge_base(knowledge_base_id, user["id"]))

    @app.api_route("/api/knowledge-bases/{knowledge_base_id}", methods=["PUT", "PATCH", "DELETE"])
    def change_knowledge_base(knowledge_base_id: Identifier, user: User):
        library.require_knowledge_base(knowledge_base_id, user["id"], write=True)
        raise HTTPException(405, headers={"Allow": "GET"})

    @app.get("/api/documents")
    def list_documents(knowledge_base_id: Identifier, user: User):
        library.require_knowledge_base(knowledge_base_id, user["id"])
        return {"items": [public_record(item) for item in library.list_documents(knowledge_base_id)]}

    def register_and_enqueue(kb_id: str, upload: UploadFile, owner_id: str):
        library.require_knowledge_base(kb_id, owner_id, write=True)
        rate.check("write", owner_id)
        doc, duplicate = library.register_upload(kb_id, upload.filename or "", upload.file)
        if duplicate and doc.status in {"ready", "processing"}:
            task = store.last_ingest(doc.id)
        else:
            try:
                task = store.enqueue_ingest(kb_id, doc.id, reindex=False, owner_id=owner_id)
            except (psycopg.Error, sqlite3.Error) as exc:
                # A lost commit acknowledgement is possible. Leave any started generation alone.
                library.mark_enqueue_interrupted(doc.id)
                raise TaskError("SOURCE_UNAVAILABLE", "入库任务未确认，请重新上传相同文件。") from exc
        return {"document": public_record(doc), "task_id": task["id"] if task else None, "duplicate": duplicate}

    @app.post("/api/documents", status_code=201)
    async def upload_document(request: Request, user: User):
        if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "multipart/form-data":
            return failure(415, "INVALID_ARGUMENT", "请使用文件上传表单。")
        async with request.form(max_files=1, max_fields=1, max_part_size=4096) as form:
            kb_id, upload = form.get("knowledge_base_id"), form.get("file")
            if not isinstance(kb_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", kb_id) or not isinstance(upload, UploadFile):
                return failure(422, "INVALID_ARGUMENT", "请选择资料库和一个文档。")
            async with mutation_lock:
                return await asyncio.to_thread(register_and_enqueue, kb_id, upload, user["id"])

    @app.delete("/api/documents/{document_id}")
    async def delete_document(document_id: Identifier, user: User):
        async with mutation_lock:
            await asyncio.to_thread(library.require_document, document_id, user["id"], write=True)
            await asyncio.to_thread(rate.check, "write", user["id"])
            await asyncio.to_thread(library.delete_document, document_id)
            task = await asyncio.to_thread(store.last_ingest, document_id)
            if task and task["status"] in {"queued", "running"}:
                await asyncio.to_thread(store.request_cancel, task["id"])
        return {"status": "deleted"}

    @app.post("/api/documents/{document_id}/reindex", status_code=202)
    async def reindex_document(document_id: Identifier, user: User):
        async with mutation_lock:
            doc = await asyncio.to_thread(library.require_document, document_id, user["id"], write=True)
            await asyncio.to_thread(rate.check, "write", user["id"])
            task = await asyncio.to_thread(store.enqueue_ingest, doc.knowledge_base_id, doc.id, reindex=True, owner_id=user["id"])
        return {"document": public_record(doc), "task_id": task["id"]}

    @app.get("/api/documents/{document_id}/file")
    @app.head("/api/documents/{document_id}/file")
    def original_document(document_id: Identifier, user: User):
        document = library.require_document(document_id, user["id"])
        path = library.document_file(document_id)
        content_type, disposition = FILE_TYPES[document.format]
        return FileResponse(
            path, media_type=content_type, filename=document.filename, content_disposition_type=disposition,
            headers={"X-Content-Type-Options": "nosniff", "X-Frame-Options": "SAMEORIGIN", "Cache-Control": "no-store"},
        )

    @app.post("/api/conversations", status_code=201)
    def create_conversation(body: NewConversation, user: User):
        library.require_knowledge_base(body.knowledge_base_id, user["id"])
        rate.check("write", user["id"])
        return store.create_conversation(body.knowledge_base_id, owner_id=user["id"])

    @app.get("/api/conversations")
    def list_conversations(knowledge_base_id: Identifier, user: User):
        library.require_knowledge_base(knowledge_base_id, user["id"])
        return {"items": store.list_conversations(knowledge_base_id, owner_id=user["id"])}

    @app.get("/api/conversations/{conversation_id}")
    def get_conversation(conversation_id: Identifier, user: User):
        return store.get_conversation(conversation_id, messages=True, owner_id=user["id"])

    def require_scope(conversation_id: str, document_ids: list[str], owner_id: str):
        conversation = store.get_conversation(conversation_id, owner_id=owner_id)
        kb_id = conversation["knowledge_base_id"]
        library.require_knowledge_base(kb_id, owner_id)
        visible = [library.require_document(document_id, owner_id) for document_id in set(document_ids)]
        if any(document.knowledge_base_id != kb_id for document in visible):
            raise TaskError("OUT_OF_SCOPE", "所选文档不在当前资料库内。")

    @app.post("/api/questions", status_code=202)
    async def ask(
        body: NewQuestion,
        user: User,
        request_key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=128)] = None,
    ):
        options = body.options()
        async with mutation_lock:
            await asyncio.to_thread(require_scope, body.conversation_id, body.document_ids, user["id"])
            await asyncio.to_thread(rate.check, "question", user["id"])
            task = await asyncio.to_thread(
                store.enqueue_question, body.conversation_id, body.question, body.document_ids,
                request_key=request_key, options=options,
            )
        return {"task_id": task["id"], "conversation_id": body.conversation_id}

    @app.get("/api/questions/receipt")
    async def question_receipt(
        user: User,
        conversation_id: Identifier,
        request_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)],
    ):
        async with mutation_lock:
            await asyncio.to_thread(store.get_conversation, conversation_id, owner_id=user["id"])
            task_id = await asyncio.to_thread(store.question_receipt, conversation_id, request_key)
        return JSONResponse({"task_id": task_id, "conversation_id": conversation_id}, headers={"Cache-Control": "no-store"})

    @app.get("/api/tasks")
    def list_tasks(user: User, knowledge_base_id: Identifier | None = None):
        if knowledge_base_id:
            library.require_knowledge_base(knowledge_base_id, user["id"])
        return {"items": store.list_tasks(knowledge_base_id, owner_id=user["id"])}

    @app.get("/api/tasks/{task_id}")
    def get_task(task: OwnedTask):
        return task

    @app.get("/api/tasks/{task_id}/trace")
    def task_trace(task: OwnedTask):
        return {"items": store.trace(task["id"])}

    @app.get("/api/tasks/{task_id}/research")
    def task_research(task: OwnedTask):
        return store.research_work(task["id"])

    @app.post("/api/tasks/{task_id}/cancel")
    async def cancel_task(task: OwnedTask, user: User):
        task_id = task["id"]
        async with mutation_lock:
            if task["kind"] == "ingest":
                await asyncio.to_thread(library.require_knowledge_base, task["knowledge_base_id"], user["id"], write=True)
            await asyncio.to_thread(rate.check, "write", user["id"])
            task = await asyncio.to_thread(store.request_cancel, task_id)
            if task.get("mode") != "research":
                tools.revoke(task_id)
            if task["kind"] == "ingest" and task["status"] == "queued":
                task["payload"] = {"document_id": task["document_id"]}
                await asyncio.to_thread(worker.finish_stopped, task, "cancelled", CANCELLED)
                task = await asyncio.to_thread(store.get_task, task_id)
        return task

    @app.post("/api/tasks/{task_id}/retry", status_code=202)
    async def retry_task(task: OwnedTask, user: User):
        task_id = task["id"]
        async with mutation_lock:
            if task["kind"] == "ingest":
                await asyncio.to_thread(library.require_document, task["document_id"], user["id"], write=True)
            else:
                payload = await asyncio.to_thread(store.task_payload, task_id)
                await asyncio.to_thread(require_scope, task["conversation_id"], payload["document_ids"], user["id"])
            await asyncio.to_thread(rate.check, "write" if task["kind"] == "ingest" else "question", user["id"])
            return await asyncio.to_thread(store.retry, task_id)

    @app.get("/api/tasks/{task_id}/resume")
    async def get_resume(task: OwnedTask):
        task_id = task["id"]
        async with mutation_lock:
            try:
                checkpoint = await asyncio.to_thread(tools.resume_checkpoint, task_id)
            except TaskError as error:
                if error.code != "CONFLICT":
                    raise
                return {"eligible": False, "reason": error.message, "checkpoint": None}
        return {"eligible": True, "reason": None, "checkpoint": {
            "stage": checkpoint["stage"], "created_at": checkpoint["created_at"],
            "evidence_count": len(checkpoint["work"]["evidence"]),
            "note_count": len(checkpoint["work"]["notes"]),
        }}

    @app.post("/api/tasks/{task_id}/resume", status_code=202)
    async def resume_task(task: OwnedTask, user: User):
        task_id = task["id"]
        async with mutation_lock:
            receipt = await asyncio.to_thread(store.resume_receipt, task_id)
            if receipt is not None:
                return receipt
            await asyncio.to_thread(tools.resume_checkpoint, task_id)
            await asyncio.to_thread(rate.check, "question", user["id"])
            return await asyncio.to_thread(store.resume, task_id)

    @app.get("/api/tasks/{task_id}/events")
    async def task_events(
        request: Request,
        task: OwnedTask,
        after: Annotated[int | None, Query(ge=0, le=2**53 - 1)] = None,
        last_event_id: Annotated[str | None, Header()] = None,
    ):
        task_id = task["id"]
        token = session_token(request)
        if after is None and last_event_id is not None:
            if re.fullmatch(r"[0-9]{1,16}", last_event_id) is None or int(last_event_id) > 2**53 - 1:
                return failure(422, "INVALID_ARGUMENT", "事件序号无效。")
            after = int(last_event_id)

        async def stream() -> AsyncIterator[str]:
            cursor = after or 0
            keepalive = time.monotonic() + 12
            reason = "initial"
            with notifications.watch(task_id) as wake:
                yield ": connected\n\n"
                while True:
                    wake.clear()
                    SSE_READS.labels(reason).inc()
                    events, done = await asyncio.to_thread(store.events_after, task_id, cursor)
                    if events or time.monotonic() >= keepalive:
                        try:
                            await asyncio.to_thread(store.session_user, token)
                        except TaskError as error:
                            if error.code != "UNAUTHORIZED":
                                raise
                            return
                    for event in events:
                        cursor = event["seq"]
                        yield f"id: {cursor}\ndata: {encode(event)}\n\n"
                        keepalive = time.monotonic() + 12
                    if done:
                        return
                    reason = "drain"
                    if not events:
                        if time.monotonic() >= keepalive:
                            yield ": heartbeat\n\n"
                            keepalive = time.monotonic() + 12
                        reason = await notifications.wait(wake, keepalive - time.monotonic())

        return StreamingResponse(
            stream(), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/evidence/{evidence_id}")
    def get_evidence(evidence_id: Annotated[str, StringConstraints(min_length=1, max_length=128)], user: User):
        if evidence_id.startswith("web:"):
            task_id = web.evidence_task_id(evidence_id)
            store.get_task(task_id, owner_id=user["id"])
            item = web.get_evidence(evidence_id, task_id=task_id)
            public = web_citation(item, label="", text=item.text)
            public.pop("label")
            public.update(item.model_dump(mode="json", include={"published_at", "content_sha256"}))
            return public
        item = library.get_evidence(evidence_id, owner_id=user["id"])
        doc = library.get_document(item.document_id)
        path = library.document_file(doc.id)
        public = document_citation(item, doc, label="", text=item.text)
        public.pop("label")
        return {**item.model_dump(mode="json", exclude_none=True), **public, **preview_metadata(item, doc, path)}

    app.include_router(report_router(store, library, config, mutation_lock, require_scope, rate))

    if serve_web:
        dist = root / Path(config.get("RESEARCH_WEB_DIST") or "apps/web/dist").expanduser()
        assets = dist / "assets"
        if assets.is_dir():
            app.mount("/assets", StaticFiles(directory=assets), name="assets")

        @app.get("/")
        def home():
            if (dist / "index.html").is_file():
                return FileResponse(dist / "index.html", media_type="text/html", headers={"Cache-Control": "no-cache"})
            return failure(503, "WEB_UNAVAILABLE", "网页还未构建。")

        @app.get("/workbench.svg")
        def workbench_icon():
            if (dist / "workbench.svg").is_file():
                return FileResponse(dist / "workbench.svg", media_type="image/svg+xml")
            return failure(404, "NOT_FOUND", "没有找到该内容。")

    return app


@service_logging()
def main(argv=()) -> int:
    try:
        return _main(argv)
    except Exception:
        # Server initialization can raise errors containing an invalid DSN or URL.
        print("工作台启动失败，请核对绑定地址、数据库和本地模型配置。", file=sys.stderr)
        return 1


def _main(argv) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", nargs="?", choices=("dev", "api", "worker"), default="dev")
    parser.add_argument("--port", type=int, help="HTTP port (workers default to a private ephemeral bridge port)")
    for lane in ("fast", "slow", "ingest"):
        parser.add_argument(f"--{lane}-workers", type=int, help=f"concurrent {lane} slots in this process")
    args = parser.parse_args(argv)
    config = {key: value for key, value in dotenv_values(ROOT / ".env").items() if value is not None}
    config.update(os.environ)
    try:
        local_host = tailscale_host()
        host = config.get("RESEARCH_BIND_HOST") or local_host
        worker_only = args.role == "worker"
        port = args.port
        if port is None:
            port = 0 if worker_only else int(config.get("RESEARCH_APP_PORT") or "18111")
        if host != local_host or not (1024 <= port <= 65535 or worker_only and port == 0):
            raise ValueError
        workbench_data_dir(ROOT, config)
        if not config.get("RESEARCH_DATABASE_URL"):
            print("需要配置 PostgreSQL 业务库 RESEARCH_DATABASE_URL。", file=sys.stderr)
            return 1
        library = Library.from_env(ROOT)
    except LibraryError as error:
        message = error.message if error.code == "MIGRATION_REQUIRED" else "资料库启动失败，请核对检索配置。"
        print(message, file=sys.stderr)
        return 1
    except (OSError, RuntimeError, ValueError):
        print("需要本机 Tailscale IPv4 和 1024 至 65535 之间的应用端口。", file=sys.stderr)
        return 1

    slots = {}
    for lane in ("fast", "slow", "ingest"):
        value = getattr(args, lane + "_workers")
        slots[lane] = value if value is not None else int(config.get(f"RESEARCH_{lane.upper()}_WORKERS") or 1)
    if min(slots.values()) < 0 or args.role != "api" and not any(slots.values()):
        parser.error("worker slot counts must be nonnegative and enable at least one lane")
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((host, port))
        port = listener.getsockname()[1]
        app = create_stage1_app(
            library, root=ROOT, env=config, host=f"{host}:{port}",
            start_workers=args.role != "api", worker_only=worker_only, slots=slots,
        )
        server = uvicorn.Server(uvicorn.Config(
            app, host=host, port=port, access_log=False, proxy_headers=False, use_colors=False,
            timeout_graceful_shutdown=10, limit_concurrency=64,
        ))
        server.run(sockets=[listener])
        if not server.started:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
