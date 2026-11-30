"""Bounded research tools shared by both MCP transports."""

import asyncio
import json
from collections import OrderedDict
from collections.abc import Collection, Mapping, Sequence
from threading import Lock
from typing import Annotated

from pydantic import Field, StringConstraints, ValidationError, model_validator

from research_core import Library, LibraryError, WebError, WebResearch, WebScope
from research_core.contracts import ContractModel, Query, SearchRequest, SourceReadRequest

MAX_RESULT_BYTES = 32_000
MAX_SOURCE_ANCHORS = 1024
Identifier = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"^\S+$")]
WebQuery = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"\S")]


class ListKnowledgeBases(ContractModel):
    cursor: int = Field(default=0, ge=0, le=2**31 - 1)
    limit: int = Field(default=20, ge=1, le=50)


class ListDocuments(ListKnowledgeBases):
    knowledge_base_id: Identifier


class SearchDocuments(SearchRequest):
    knowledge_base_id: Identifier
    document_ids: list[Identifier] = Field(default_factory=list, max_length=20)


class ReadSource(SourceReadRequest):
    source_id: Identifier
    knowledge_base_id: Identifier | None = None


class SearchWeb(ContractModel):
    query: WebQuery
    count: int = Field(default=5, ge=1, le=5)


class FetchWebSource(ContractModel):
    candidate_id: Identifier | None = None
    url: Annotated[str, StringConstraints(min_length=1, max_length=2048)] | None = None
    query: Query | None = None

    @model_validator(mode="after")
    def exactly_one_target(self):
        if (self.candidate_id is None) == (self.url is None):
            raise ValueError("Supply one candidate_id or url")
        return self


TOOL_INPUTS = {
    "list_knowledge_bases": ListKnowledgeBases,
    "list_documents": ListDocuments,
    "search_documents": SearchDocuments,
    "read_source": ReadSource,
    "search_web": SearchWeb,
    "fetch_web_source": FetchWebSource,
}
TOOL_DESCRIPTIONS = {
    "list_knowledge_bases": "List the knowledge bases in the server-authorized scope, with offset pagination.",
    "list_documents": "List authorized documents in one knowledge base, with offset pagination.",
    "search_documents": "Search one authorized knowledge base. Optional document_ids narrow the server's scope.",
    "read_source": (
        "Read passages by source_id or evidence_id from a result (pass either in source_id). "
        "For documents supply knowledge_base_id. Source IDs start at the beginning and evidence IDs "
        "focus on the matched passage. Use next_cursor to continue. Web reads use this session's snapshot."
    ),
    "search_web": "Search public web candidates within the server's configured domains and dates. Requires web access.",
    "fetch_web_source": (
        "Read and save a web snapshot from this session's candidate_id or a server-approved URL. Requires web access."
    ),
}

_ERROR_MESSAGES = {
    "UNKNOWN_TOOL": "Unknown research tool.",
    "INVALID_ARGUMENT": "Invalid tool arguments. Check the tool's input schema.",
    "OUT_OF_SCOPE": "The requested resource is outside the authorized scope or unavailable.",
    "WEB_DISABLED": "Web access is disabled for this server.",
    "NOT_FOUND": "The requested source is unavailable in this scope.",
    "SOURCE_UNAVAILABLE": "The requested source is temporarily unavailable.",
    "NO_CONTENT": "The provider returned no readable page content.",
    "TIMEOUT": "The web request timed out.",
    "RATE_LIMITED": "The request rate or concurrency limit was reached.",
    "FETCH_BLOCKED": "The provider declined to fetch this page.",
    "PROVIDER_UNAVAILABLE": "The web provider is unavailable.",
    "INVALID_PROVIDER_RESPONSE": "The provider returned an invalid response.",
    "RESPONSE_TOO_LARGE": "The result exceeds the size limit. Request fewer items if possible.",
    "INTERNAL_ERROR": "The research service could not complete the request.",
}


def tool_error(code: str, *, retryable: bool = False) -> dict:
    if code not in _ERROR_MESSAGES:
        code = "INTERNAL_ERROR"
    return {
        "status": "error", "error": {"code": code, "message": _ERROR_MESSAGES[code], "retryable": retryable},
        "truncated": False, "degraded": False, "next_cursor": None,
    }


def _page(key: str, rows: list, *, truncated=False, degraded=False, next_cursor=None) -> dict:
    status = "partial" if truncated or degraded else "ok" if rows else "empty"
    return {
        "status": status, "error": None, key: rows, "truncated": truncated,
        "degraded": degraded, "next_cursor": next_cursor,
    }


def _fits(result: dict) -> bool:
    return len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) <= MAX_RESULT_BYTES


def _list_page(key: str, records: list, args: ListKnowledgeBases, *, fields: set[str]) -> dict:
    page = records[args.cursor:args.cursor + args.limit]
    rows = [record.model_dump(mode="json", include=fields) for record in page]
    while True:
        end = args.cursor + len(rows)
        more = bool(rows) and end < len(records)
        result = _page(key, rows, truncated=more, next_cursor=end if more else None)
        if _fits(result):
            return result
        if len(rows) <= 1:
            return tool_error("RESPONSE_TOO_LARGE")
        rows.pop()


def _passages(items, *, truncated: bool, degraded: bool = False, next_cursor=None) -> dict:
    rows = []
    for item in items:
        row = item.model_dump(
            mode="json", include={
                "source_id", "snapshot_id", "document_id", "evidence_id", "title", "text", "locators",
                "score", "url", "fetched_at", "published_at",
            }, exclude_none=True,
        )
        row["source_kind"] = "web" if item.document_id is None else "document"
        rows.append(row)
    return _page("evidence", rows, truncated=truncated, degraded=degraded, next_cursor=next_cursor)


class ResearchService:
    def __init__(
        self, library: Library, scope: Mapping[str, Collection[str]], *, owner_id: str,
        web: WebResearch | None = None,
        web_scope: WebScope | None = None, explicit_urls: Sequence[str] = (),
    ):
        self.library = library
        self.owner_id = owner_id
        self._search_lock = Lock()
        self._documents = {kb: frozenset(doc_ids) for kb, doc_ids in scope.items()}
        self.web = web
        self.web_scope = web_scope or WebScope()
        self.explicit_urls = tuple(explicit_urls)
        # The core reads documents by evidence anchor. Retain one observed anchor per source.
        self._anchors: OrderedDict[tuple[str, str, str], str] = OrderedDict()

    def close_session(self, owner: str) -> None:
        for key in [key for key in self._anchors if key[0] == owner]:
            del self._anchors[key]

    async def _scope(self, kb: str) -> frozenset[str]:
        if kb not in self._documents:
            raise LibraryError("OUT_OF_SCOPE", "Knowledge base outside server scope")
        try:
            await asyncio.to_thread(self.library.require_knowledge_base, kb, self.owner_id)
        except LibraryError as exc:
            if exc.code == "NOT_FOUND":
                raise LibraryError("OUT_OF_SCOPE", "Knowledge base outside server scope") from None
            raise
        return self._documents[kb]

    def _remember(self, owner: str, kb: str, result: dict) -> None:
        for item in result.get("evidence", ()):
            key = (owner, kb, item["source_id"])
            self._anchors[key] = item["evidence_id"]
            self._anchors.move_to_end(key)
            if len(self._anchors) > MAX_SOURCE_ANCHORS:
                self._anchors.popitem(last=False)

    def _search(self, args: SearchDocuments, allowed: frozenset[str]):
        # A cancelled asyncio.to_thread call may still be running CPU inference.
        # Keep the permit in that worker until the core actually returns.
        if not self._search_lock.acquire(blocking=False):
            return None
        try:
            return self.library.search(
                args.knowledge_base_id, args.query, args.document_ids, args.limit,
                authorized_document_ids=allowed, owner_id=self.owner_id,
            )
        finally:
            self._search_lock.release()

    async def call(self, name: str, arguments: dict, *, owner: str) -> dict:
        schema = TOOL_INPUTS.get(name)
        if schema is None:
            return tool_error("UNKNOWN_TOOL")
        try:
            args = schema.model_validate(arguments)
        except ValidationError:
            return tool_error("INVALID_ARGUMENT")
        try:
            result = await self._execute(args, owner)
            return result if _fits(result) else tool_error("RESPONSE_TOO_LARGE")
        except (LibraryError, WebError) as exc:
            return tool_error(exc.code, retryable=isinstance(exc, WebError) and exc.retryable)
        except Exception:
            # Backend exceptions can contain paths, URLs, credentials or raw document content.
            return tool_error("INTERNAL_ERROR")

    async def _execute(self, args: ContractModel, owner: str) -> dict:
        if isinstance(args, ListDocuments):
            allowed = await self._scope(args.knowledge_base_id)
            records = await asyncio.to_thread(self.library.list_documents, args.knowledge_base_id)
            return _list_page(
                "documents", [doc for doc in records if doc.id in allowed], args,
                fields={"id", "knowledge_base_id", "filename", "format", "status", "created_at", "chunk_count"},
            )
        if isinstance(args, ListKnowledgeBases):
            records = await asyncio.to_thread(self.library.list_knowledge_bases, owner_id=self.owner_id)
            return _list_page(
                "knowledge_bases", [kb for kb in records if kb.id in self._documents], args,
                fields={"id", "name", "created_at"},
            )
        if isinstance(args, SearchDocuments):
            kb = args.knowledge_base_id
            allowed = await self._scope(kb)
            result = await asyncio.to_thread(self._search, args, allowed)
            if result is None:
                return tool_error("RATE_LIMITED", retryable=True)
            response = _passages(result.results, truncated=result.truncated, degraded=result.degraded)
            # A ranked search has no continuation cursor. Keep the highest ranked complete passages.
            while not _fits(response) and len(response["evidence"]) > 1:
                response["evidence"].pop()
                response.update(status="partial", truncated=True)
            if _fits(response):
                self._remember(owner, kb, response)
            return response
        if isinstance(args, ReadSource):
            web_id = args.source_id.startswith(("web:", "web-source:", "web-snapshot:"))
            if not web_id:
                return await self._read_document(args, owner)
            if args.knowledge_base_id is not None:
                await self._scope(args.knowledge_base_id)
        if self.web is None:
            return tool_error("WEB_DISABLED")

        # All web candidate, snapshot and evidence lookups use the core's task-scoped APIs.
        # The MCP caller cannot supply this key and it is separate from workbench task IDs.
        task_id = "mcp:" + owner
        if isinstance(args, SearchWeb):
            result = await self.web.search(task_id, args.query, scope=self.web_scope, count=args.count)
            fields = {"candidate_id", "title", "url", "snippet", "published_at", "searched_at"}
            rows = [candidate.model_dump(mode="json", include=fields) for candidate in result.candidates]
            return _page("candidates", rows, truncated=result.truncated)
        if isinstance(args, FetchWebSource):
            result = await self.web.fetch(
                task_id, scope=self.web_scope, explicit_urls=self.explicit_urls, owner_id=self.owner_id, **args.model_dump(),
            )
        else:
            result = await asyncio.to_thread(
                self.web.read_source, task_id, args.source_id, cursor=args.cursor, limit=args.limit, query=args.query,
            )
        return _passages(result.evidence, truncated=result.truncated, next_cursor=result.next_cursor)

    async def _read_document(self, args: ReadSource, owner: str) -> dict:
        kb = args.knowledge_base_id
        if kb is None:
            return tool_error("INVALID_ARGUMENT")
        allowed = await self._scope(kb)
        whole_source = not args.source_id.startswith("ev:")
        anchor = args.source_id
        if whole_source:
            anchor = self._anchors.get((owner, kb, args.source_id))
            if anchor is None:
                return tool_error("OUT_OF_SCOPE")
        try:
            result = await asyncio.to_thread(
                self.library.read_source, kb, anchor, authorized_document_ids=allowed, whole_source=whole_source,
                cursor=args.cursor, limit=args.limit, query=args.query,
            )
        except LibraryError as exc:
            # A guessed ID must give the same response for hidden and nonexistent documents.
            if exc.code in {"NOT_FOUND", "OUT_OF_SCOPE"}:
                return tool_error("OUT_OF_SCOPE")
            raise
        response = _passages(result.evidence, truncated=result.truncated, next_cursor=result.next_cursor)
        if _fits(response):
            self._remember(owner, kb, response)
        return response
