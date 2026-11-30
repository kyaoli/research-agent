"""Task-authenticated adapter from runner tool calls to the Python business capabilities."""

from __future__ import annotations

import asyncio
import re
import secrets
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from hashlib import file_digest
from hmac import compare_digest
from typing import Annotated, TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator

from research_core import Library, LibraryError, observability
from research_core.research import RESEARCH_FETCH_URLS, RESEARCH_TOOLS

from .task_store import TaskError, TaskStore, encode, notebook_observation


if TYPE_CHECKING:
    from research_core import WebResearch


MAX_TOOL_CALLS = 12
MAX_EVIDENCE = 64
MAX_TOOL_TEXT = 900
CHECKPOINT_WEB_FRESHNESS = timedelta(hours=24)
MAX_OBSERVATION_BYTES = 32_000
WEB_TOOLS = frozenset(("search_web", "fetch_web_source"))
Identifier = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"^\S+$")]
Query = Annotated[str, StringConstraints(min_length=1, max_length=500, pattern=r"\S")]
WebQuery = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"\S")]


class ToolInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class SearchDocuments(ToolInput):
    query: Query
    document_ids: list[Identifier] = Field(default_factory=list, max_length=20)
    limit: int = Field(default=5, ge=1, le=8)


class ReadSource(ToolInput):
    source_id: Identifier
    cursor: int | None = Field(default=None, ge=0, le=2**53 - 1)
    limit: int = Field(default=3, ge=1, le=5)
    query: Query | None = None


class SearchWeb(ToolInput):
    query: WebQuery
    count: int = Field(default=5, ge=1, le=5)


class FetchWebSource(ToolInput):
    candidate_id: Identifier | None = None
    url: Annotated[str, StringConstraints(min_length=1, max_length=2048)] | None = None
    query: Query | None = None

    @model_validator(mode="after")
    def exactly_one_source(self):
        if (self.candidate_id is None) == (self.url is None):
            raise ValueError("Supply exactly one source")
        return self


Subquestion = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Finding = Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)]
NoteText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=600)]
CitationLabel = Annotated[str, StringConstraints(pattern=r"^E[1-9][0-9]?$")]


class NoteEntry(ToolInput):
    subquestion: Subquestion
    finding: Finding = ""
    gap: NoteText = ""
    conflict: NoteText = ""
    citations: list[CitationLabel] = Field(default_factory=list, max_length=8)


class UpdateResearchNotes(ToolInput):
    entries: list[NoteEntry] = Field(min_length=1, max_length=6)


class ReadResearchNotes(ToolInput):
    subquestion: Subquestion | None = None


RESEARCH_INPUTS = {
    "update_research_notes": UpdateResearchNotes,
    "read_research_notes": ReadResearchNotes,
}


TOOL_INPUTS = {
    "search_documents": SearchDocuments,
    "read_source": ReadSource,
    "search_web": SearchWeb,
    "fetch_web_source": FetchWebSource,
}


def observation(*, evidence=(), candidates=(), truncated=False, degraded=False, next_cursor=None, error=None) -> dict:
    if error:
        status = "error"
    elif not evidence and not candidates:
        status = "empty"
    elif truncated or degraded:
        status = "partial"
    else:
        status = "ok"
    return {
        "status": status, "evidence": list(evidence), "candidates": list(candidates),
        "truncated": truncated, "degraded": degraded, "next_cursor": next_cursor, "error": error,
    }


def tool_error(code: str, message: str, retryable: bool = False) -> dict:
    return observation(error={"code": code, "message": message, "retryable": retryable})


def document_citation(item, document, *, label: str, text: str) -> dict:
    return {
        "label": label, "evidence_id": item.evidence_id, "document_id": document.id,
        "source_kind": "document", "source_id": item.source_id, "snapshot_id": item.snapshot_id,
        "filename": document.filename, "title": item.title, "text": text,
        "locators": [loc.model_dump(mode="json", exclude_none=True) for loc in item.locators],
        "file_url": f"/api/documents/{document.id}/file", "url": None, "fetched_at": None,
    }


def web_citation(item, *, label: str, text: str) -> dict:
    raw = item.model_dump(mode="json", exclude_none=True)
    return {
        "label": label, "evidence_id": raw["evidence_id"], "document_id": None,
        "source_kind": "web", "source_id": raw["source_id"], "snapshot_id": raw["snapshot_id"],
        "filename": raw["title"], "title": raw["title"], "text": text, "locators": raw["locators"],
        "file_url": None, "url": raw["url"], "fetched_at": raw["fetched_at"],
        "published_at": raw.get("published_at"),
    }


def question_urls(question: str) -> tuple[str, ...]:
    urls = re.findall(r"""https?://(?:\[[0-9a-f:.]+\])?[^\s<>{}\[\]"']*""", question, re.IGNORECASE)
    return tuple(dict.fromkeys(value.rstrip(".,;!?，。；！？、)") for value in urls))


def citation_labels(answer: str, allowed: set[str], *, maximum: int) -> list[str]:
    labels = re.findall(r"\[(E[0-9]+)\]", answer)
    candidates = re.findall(r"\[\s*(?:[eE][0-9]|ev:|web:)[^\]\n]*\]", answer)
    distinct = list(dict.fromkeys(labels))
    if len(distinct) > maximum:
        raise TaskError("BUDGET_EXCEEDED", "答案引用数量超过任务上限。")
    if not labels or len(labels) != len(candidates) or not set(labels) <= allowed:
        raise TaskError("INVALID_CITATION", "回答缺少有效引用，或引用了检索范围外的资料。")
    return distinct


@dataclass
class ToolSession:
    task_id: str
    kb_id: str
    document_ids: frozenset[str]
    allow_web: bool
    web_domains: tuple[str, ...]
    date_from: date | None
    date_to: date | None
    explicit_urls: tuple[str, ...]
    token: str = field(repr=False)
    deadline: float
    owner_id: str | None = None
    request_id: str | None = None
    worker_id: str | None = None
    research: bool = False
    calls: int = 0
    busy: bool = False
    ledger: dict[str, dict] = field(default_factory=dict)
    fetch_urls: set[str] = field(default_factory=set)
    resume_ancestors: tuple[str, ...] = ()
    web_retry_ancestors: tuple[str, ...] = ()


class AgentTools:
    def __init__(self, library: Library, store: TaskStore, web: WebResearch | None = None):
        self.library = library
        self.store = store
        self.web = web
        self.sessions: dict[str, ToolSession] = {}

    def _session(self, task: dict, document_ids: list[str], deadline: float) -> ToolSession:
        payload = task["payload"]
        return ToolSession(
            task_id=task["id"], kb_id=task["knowledge_base_id"], document_ids=frozenset(document_ids),
            allow_web=payload["allow_web"], web_domains=tuple(payload["web_domains"]),
            date_from=date.fromisoformat(payload["web_date_from"]) if payload["web_date_from"] else None,
            date_to=date.fromisoformat(payload["web_date_to"]) if payload["web_date_to"] else None,
            explicit_urls=question_urls(payload["question"]), token=secrets.token_urlsafe(32), deadline=deadline,
            request_id=task.get("request_id"), worker_id=task.get("worker_id"),
            owner_id=task.get("owner_id"), research=payload.get("mode") == "research",
            resume_ancestors=self.store.resume_ancestors(task["id"]) if task.get("resume_of") else (),
            web_retry_ancestors=self.store.web_retry_ancestors(task["id"]) if task.get("retry_of") and payload["allow_web"] else (),
        )

    @contextmanager
    def open_session(self, task: dict, document_ids: list[str], deadline: float):
        session = self._session(task, document_ids, deadline)
        self.sessions[task["id"]] = session
        try:
            yield session
        finally:
            self.sessions.pop(task["id"], None)

    def authorize(self, task_id: str, authorization: str) -> ToolSession | None:
        session = self.sessions.get(task_id)
        scheme, _, token = authorization.partition(" ")
        if session and scheme.lower() == "bearer" and compare_digest(token.encode(), session.token.encode()):
            return session
        return None

    def revoke(self, task_id: str) -> None:
        self.sessions.pop(task_id, None)

    def resume_checkpoint(self, task_id: str) -> dict:
        checkpoint = self.store.resume_checkpoint(task_id)
        task = {**self.store.get_task(task_id), "payload": self.store.task_payload(task_id)}
        session = self._session(task, checkpoint["document_ids"], float("inf"))
        self.restore_checkpoint(session, checkpoint["work"])
        return checkpoint

    def restore_checkpoint(self, session: ToolSession, work: dict) -> None:
        originals = {}
        for document_id in session.document_ids:
            try:
                document = self.library.get_document(document_id)
                originals[document_id] = self.library.document_file(document_id)
                if document.knowledge_base_id != session.kb_id or not document.chunk_count:
                    raise LibraryError("NOT_FOUND", "文档索引不可用。")
            except LibraryError:
                raise TaskError("CONFLICT", "原研究范围内的文档已不可用，可以重新尝试。") from None
        snapshots = {}
        try:
            for index, grant in enumerate(work["evidence"], 1):
                if grant["label"] != f"E{index}" or grant["evidence_id"] in session.ledger:
                    raise TaskError("CONFLICT", "检查点引用无效。")
                self._check_grant(session, grant, require_fresh=True)
                if grant["source_kind"] == "document":
                    document_id = grant["document_id"]
                    if document_id not in snapshots:
                        with originals[document_id].open("rb") as original:
                            snapshots[document_id] = f"sha256:{file_digest(original, 'sha256').hexdigest()}"
                    if snapshots[document_id] != grant["snapshot_id"]:
                        raise TaskError("CONFLICT", "检查点使用的原文快照已变更。")
                session.ledger[grant["evidence_id"]] = grant
            if any(not set(note["evidence_ids"]) <= session.ledger.keys() for note in work["notes"]):
                raise TaskError("CONFLICT", "检查点笔记引用无效。")
        except (TaskError, KeyError, OSError, TypeError, ValueError):
            raise TaskError("CONFLICT", "检查点资料已过期、被删除或与原范围不兼容，可以重新尝试。") from None

    async def execute(self, session: ToolSession, name: str, payload: dict, disconnected=None) -> dict:
        inactive = await self._inactive(session)
        if inactive:
            return inactive
        if session.busy:
            return tool_error("TOOL_BUSY", "同一任务一次只能执行一项工具调用。")
        if session.calls >= (RESEARCH_TOOLS if session.research else MAX_TOOL_CALLS):
            return tool_error("BUDGET_EXCEEDED", "工具调用次数达到任务上限。")
        session.calls += 1
        inputs = TOOL_INPUTS | RESEARCH_INPUTS if session.research else TOOL_INPUTS
        if name not in inputs or name in WEB_TOOLS and not session.allow_web:
            return tool_error("TOOL_NOT_ALLOWED", "本次任务未授权使用该工具。")
        try:
            arguments = inputs[name].model_validate(payload)
        except ValidationError:
            return tool_error("INVALID_ARGUMENT", "工具参数不符合约定。")

        session.busy = True
        try:
            # A runner reaches this method over a new HTTP request. The authenticated
            # session holds the original submission identity and originating worker.
            with observability.context(request_id=session.request_id or session.task_id, task_id=session.task_id,
                                       lane="slow", worker_id=session.worker_id):
                work = asyncio.create_task(self._run(session, arguments))
            try:
                while True:
                    remaining = session.deadline - time.monotonic()
                    if remaining <= 0:
                        return tool_error("DEADLINE_EXCEEDED", "工具超过任务时限。")
                    done, _ = await asyncio.wait((work,), timeout=min(0.25, remaining))
                    inactive = await self._inactive(session)
                    if inactive or disconnected is not None and await disconnected():
                        return inactive or tool_error("CANCELLED", "工具调用已停止。")
                    if done:
                        response, fragments = work.result()
                        prior = session.ledger.copy() if session.research else None
                        granted = self._grant(session, response, fragments)
                        if prior is not None and granted["evidence"]:
                            try:
                                await asyncio.to_thread(
                                    self.store.research_work, session.task_id, deadline=session.deadline,
                                    evidence=[session.ledger[item["evidence_id"]] for item in granted["evidence"]],
                                )
                            except Exception as error:
                                session.ledger = prior
                                if isinstance(error, TaskError):
                                    return tool_error(error.code, error.message)
                                return tool_error("TOOL_UNAVAILABLE", "未能保存本次取得的资料。", True)
                        return granted
            finally:
                if not work.done():
                    work.cancel()
                await asyncio.gather(work, return_exceptions=True)
        finally:
            session.busy = False

    async def _inactive(self, session: ToolSession) -> dict | None:
        if self.sessions.get(session.task_id) is not session:
            return tool_error("CANCELLED", "工具调用已停止。")
        active = await asyncio.to_thread(self.store.tool_task_active, session.task_id)
        if not active or self.sessions.get(session.task_id) is not session:
            return tool_error("CANCELLED", "工具调用已停止。")
        if time.monotonic() >= session.deadline:
            return tool_error("DEADLINE_EXCEEDED", "工具超过任务时限。")
        return None

    async def _run(self, session: ToolSession, arguments: ToolInput) -> tuple[dict, list[dict]]:
        from research_core import WebError, WebScope

        try:
            if isinstance(arguments, SearchDocuments):
                if not set(arguments.document_ids) <= session.document_ids:
                    return tool_error("OUT_OF_SCOPE", "所选文档不在当前任务的资料范围内。"), []
                return await asyncio.to_thread(self._search_documents, session, arguments)
            if isinstance(arguments, ReadSource):
                return await asyncio.to_thread(self._read_source, session, arguments)
            if isinstance(arguments, (UpdateResearchNotes, ReadResearchNotes)):
                return await asyncio.to_thread(self._notes, session, arguments), []
            if self.web is None:
                return tool_error("SOURCE_UNAVAILABLE", "DeepSeek 网页服务尚未配置。"), []

            scope = WebScope(domains=session.web_domains, date_from=session.date_from, date_to=session.date_to)
            if isinstance(arguments, SearchWeb):
                result = await self.web.search(
                    session.task_id, arguments.query, scope=scope, count=arguments.count, deadline=session.deadline,
                )
                candidates = [entry.model_dump(mode="json") for entry in result.candidates]
                return observation(candidates=candidates, truncated=result.truncated), []
            budget = {"before_fetch": lambda url: self._reserve_fetch(session, url)} if session.research else {}
            if session.resume_ancestors:
                budget["reuse_snapshot"] = lambda url, query: self._reuse_snapshot(session, url, query)
            elif session.web_retry_ancestors:
                budget["reuse_snapshot"] = lambda url, query: self.web.reuse_for_retry(
                    session.task_id, session.web_retry_ancestors, url, scope=scope,
                    maximum_age=CHECKPOINT_WEB_FRESHNESS, query=query, deadline=session.deadline,
                )
            result = await self.web.fetch(
                session.task_id, scope=scope, candidate_id=arguments.candidate_id, url=arguments.url,
                explicit_urls=session.explicit_urls, query=arguments.query, deadline=session.deadline, owner_id=session.owner_id,
                **budget,
            )
            return self._web_result(result)
        except WebError as error:
            return tool_error(error.code, error.message, error.retryable), []
        except (LibraryError, TaskError) as error:
            return tool_error(error.code, error.message), []
        except Exception:
            return tool_error("TOOL_UNAVAILABLE", "资料工具暂时无法完成请求。", True), []

    @staticmethod
    def _reserve_fetch(session: ToolSession, url: str) -> None:
        if url not in session.fetch_urls and len(session.fetch_urls) >= RESEARCH_FETCH_URLS:
            raise TaskError("BUDGET_EXCEEDED", "已达到不同网页的抓取上限。")
        session.fetch_urls.add(url)

    def _notes(self, session: ToolSession, arguments: UpdateResearchNotes | ReadResearchNotes) -> dict:
        entries = None
        grants = {item["label"]: evidence_id for evidence_id, item in session.ledger.items()}
        if isinstance(arguments, UpdateResearchNotes):
            entries = []
            for entry in arguments.entries:
                item = entry.model_dump(exclude_unset=True)
                if "citations" in item:
                    labels = item.pop("citations")
                    if not set(labels) <= grants.keys():
                        raise TaskError("INVALID_CITATION", "笔记引用了当前任务未取得的资料。")
                    item["evidence_ids"] = list(dict.fromkeys(grants[label] for label in labels))
                entries.append(item)
        work = self.store.research_work(session.task_id, entries=entries, deadline=session.deadline)
        labels = {evidence_id: label for label, evidence_id in grants.items()}
        notes = [
            note
            for note in work["notes"]
            if not isinstance(arguments, ReadResearchNotes) or arguments.subquestion in (None, note["subquestion"])
        ]
        return notebook_observation(work["version"], notes, labels)

    def _search_documents(self, session: ToolSession, arguments: SearchDocuments) -> tuple[dict, list[dict]]:
        result = self.library.search(
            session.kb_id, arguments.query, arguments.document_ids, arguments.limit,
            authorized_document_ids=session.document_ids, owner_id=session.owner_id,
        )
        fragments = [
            document_citation(item, self.library.get_document(item.document_id), label="", text=item.text)
            for item in result.results
        ]
        return observation(truncated=result.truncated, degraded=result.degraded), fragments

    def _read_source(self, session: ToolSession, arguments: ReadSource) -> tuple[dict, list[dict]]:
        grant = session.ledger.get(arguments.source_id)
        whole_source = grant is None
        if grant is None:
            grants = [item for item in session.ledger.values() if item["source_id"] == arguments.source_id]
            if not grants:
                return tool_error("OUT_OF_SCOPE", "只能继续阅读当前任务已获得的来源。"), []
            grant = grants[-1]
            if grant["source_kind"] == "web" and len({item["snapshot_id"] for item in grants}) > 1:
                return tool_error("INVALID_ARGUMENT", "该网页有多个快照，请使用对应的证据 ID 阅读。"), []
        options = {"cursor": arguments.cursor, "limit": arguments.limit, "query": arguments.query}
        if grant["source_kind"] == "web" and session.allow_web and self.web is not None:
            # The evidence ID anchors the exact fetched version even when the URL has changed.
            owner, _ = self._web_evidence(session, grant["evidence_id"])
            if whole_source and arguments.cursor is None and arguments.query is None:
                options["cursor"] = 0
            return self._web_result(self.web.read_source(owner, grant["evidence_id"], **options))
        if grant["source_kind"] != "document":
            return tool_error("OUT_OF_SCOPE", "本次任务没有授权读取该来源。"), []

        result = self.library.read_source(
            session.kb_id, grant["evidence_id"], authorized_document_ids=session.document_ids,
            whole_source=whole_source, **options,
        )
        fragments = [
            document_citation(item, self.library.get_document(item.document_id), label="", text=item.text)
            for item in result.evidence
        ]
        return observation(truncated=result.truncated, next_cursor=result.next_cursor), fragments

    @staticmethod
    def _web_result(result) -> tuple[dict, list[dict]]:
        response = observation(truncated=result.truncated, next_cursor=result.next_cursor)
        if result.reused:
            response["reused"] = True
        return response, [
            web_citation(item, label="", text=item.text) for item in result.evidence
        ]

    def _reuse_snapshot(self, session: ToolSession, canonical_url: str, query: str | None):
        from research_core.web_urls import public_url

        for grant in reversed(list(session.ledger.values())):
            if grant["source_kind"] == "web" and public_url(grant["url"]).canonical == canonical_url:
                owner, _ = self._web_evidence(session, grant["evidence_id"])
                if owner != session.task_id:
                    return self.web.read_source(owner, grant["evidence_id"], limit=3, query=query)
        return None

    def _web_evidence(self, session: ToolSession, evidence_id: str, *, require_fresh: bool = False):
        from research_core import WebError, WebScope
        from research_core.web_urls import public_url

        if not session.allow_web or self.web is None:
            raise TaskError("OUT_OF_SCOPE", "本次任务没有授权使用网页引用。")
        for owner in (session.task_id, *session.resume_ancestors):
            try:
                item = self.web.get_evidence(evidence_id, task_id=owner)
            except WebError:
                continue
            scope = WebScope(session.web_domains, session.date_from, session.date_to)
            if not scope.permits_host(public_url(item.url).hostname) or not scope.permits_date(item.published_at):
                raise TaskError("OUT_OF_SCOPE", "网页快照不在原任务允许的范围内。")
            if require_fresh or owner != session.task_id or session.web_retry_ancestors:
                age = datetime.now(UTC) - item.fetched_at
                if not timedelta(0) <= age < CHECKPOINT_WEB_FRESHNESS:
                    raise TaskError("SOURCE_UNAVAILABLE", "原任务的网页快照已过期。")
            return owner, item
        raise TaskError("SOURCE_UNAVAILABLE", "网页原文快照已不可用。")

    def _check_grant(self, session: ToolSession, grant: dict, *, require_fresh: bool = False) -> None:
        if grant["source_kind"] == "web":
            _, item = self._web_evidence(session, grant["evidence_id"], require_fresh=require_fresh)
        elif grant["source_kind"] == "document":
            try:
                item = self.library.get_evidence(
                    grant["evidence_id"], active_only=require_fresh or bool(session.resume_ancestors),
                )
                document = self.library.get_document(item.document_id)
                self.library.document_file(document.id)
            except LibraryError:
                raise TaskError("SOURCE_UNAVAILABLE", "回答引用的文档原文已不可用。") from None
            if document.knowledge_base_id != session.kb_id or document.id not in session.document_ids:
                raise TaskError("OUT_OF_SCOPE", "回答引用了当前任务范围外的文件。")
            if document.id != grant["document_id"]:
                raise TaskError("SOURCE_UNAVAILABLE", "回答使用的文档版本已变更。")
        else:
            raise TaskError("SOURCE_UNAVAILABLE", "原任务使用了不支持的资料类型。")
        if (item.snapshot_id != grant["snapshot_id"] or item.source_id != grant["source_id"]
                or item.text[:MAX_TOOL_TEXT] != grant["text"]):
            raise TaskError("SOURCE_UNAVAILABLE", "回答使用的原文快照版本已变更。")

    @staticmethod
    def _grant(session: ToolSession, response: dict, fragments: list[dict]) -> dict:
        if len(set(session.ledger) | {item["evidence_id"] for item in fragments}) > MAX_EVIDENCE:
            return tool_error("BUDGET_EXCEEDED", "本次任务的可引用原文片段达到上限。")
        model_evidence = []
        for item in fragments:
            evidence_id = item["evidence_id"]
            grant = session.ledger.get(evidence_id)
            grant = grant or {**item, "label": f"E{len(session.ledger) + 1}", "text": item["text"][:MAX_TOOL_TEXT]}
            visible = {
                key: grant[key] for key in (
                    "label", "evidence_id", "source_kind", "source_id", "document_id", "snapshot_id",
                    "title", "text", "url", "fetched_at",
                )
            } | {"locators": grant["locators"][:4]}
            if grant["source_kind"] == "web":
                visible["published_at"] = grant["published_at"]
            model_evidence.append(visible)
            if len(encode({**response, "evidence": model_evidence}).encode("utf-8")) > MAX_OBSERVATION_BYTES:
                model_evidence.pop()
                response["truncated"] = True
                break
            response["truncated"] |= len(grant["text"]) < len(item["text"]) or len(grant["locators"]) > 4
            session.ledger[evidence_id] = grant
        if model_evidence:
            response["status"] = "partial" if response["truncated"] or response["degraded"] else "ok"
            response["evidence"] = model_evidence
        return response

    def check_citations(self, session: ToolSession, received: set[str], answer: str) -> list[dict]:
        grants = {grant["label"]: grant for evidence_id, grant in session.ledger.items() if evidence_id in received}
        citations = []
        for label in citation_labels(answer, set(grants), maximum=32):
            grant = grants[label]
            self._check_grant(session, grant)
            citations.append(grant)
        return citations
