"""Stage-0 HTTP adapter for the Python document search capability."""

import hmac
import time
from collections.abc import Callable

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException

from research_core import SearchRequest, SearchResult


CORPUS_DOCUMENT_IDS = ("battery-text-pdf", "battery-scan-pdf", "battery-docx")
SEARCH_PATH = "/internal/capabilities/search_documents"
MAX_REQUEST_BYTES = 64 * 1024


def error_response(status: int, code: str, message: str, *, retryable: bool = False) -> JSONResponse:
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None
    return JSONResponse(
        {"schema_version": "1", "error": {"code": code, "message": message, "retryable": retryable}},
        status_code=status,
        headers=headers,
    )


def create_app(search: Callable[[SearchRequest], SearchResult], *, service_token: str) -> FastAPI:
    if not service_token or not service_token.isascii() or any(char.isspace() for char in service_token):
        raise ValueError("RESEARCH_SERVICE_TOKEN must be an ASCII bearer token without whitespace.")

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)

    @app.exception_handler(HTTPException)
    async def routing_error(_: Request, exc: HTTPException) -> JSONResponse:
        if exc.status_code == 405:
            return error_response(405, "METHOD_NOT_ALLOWED", "This method is not supported.")
        return error_response(404, "NOT_FOUND", "Capability not found.")

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post(SEARCH_PATH)
    async def search_documents(request: Request) -> JSONResponse:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(token.encode(), service_token.encode()):
            return error_response(401, "UNAUTHORIZED", "Valid service credentials are required.")

        deadline_header = request.headers.get("x-research-deadline-ms")
        deadline = None
        if deadline_header is not None:
            if not (0 < len(deadline_header) <= 16 and deadline_header.isascii() and deadline_header.isdecimal()):
                return error_response(400, "INVALID_ARGUMENT", "Expected a Unix timestamp in milliseconds.")
            deadline = int(deadline_header)
            if _expired(deadline):
                return _timeout()

        if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
            return error_response(415, "INVALID_ARGUMENT", "Expected application/json.")

        body = bytearray()
        async for chunk in request.stream():
            if _expired(deadline):
                return _timeout()
            if len(body) + len(chunk) > MAX_REQUEST_BYTES:
                return error_response(413, "INVALID_ARGUMENT", "Search request exceeds the byte limit.")
            body.extend(chunk)
        try:
            payload = SearchRequest.model_validate_json(bytes(body))
        except ValidationError:
            return error_response(400, "INVALID_ARGUMENT", "Search request does not match the contract.")

        scope = set(payload.document_ids or CORPUS_DOCUMENT_IDS)
        if not scope.issubset(CORPUS_DOCUMENT_IDS):
            return error_response(403, "OUT_OF_SCOPE", "Requested documents are outside the authorized scope.")

        if _expired(deadline):
            return _timeout()
        scoped_request = payload.model_copy(update={"document_ids": sorted(scope)})
        try:
            result = await run_in_threadpool(search, scoped_request)
            if _expired(deadline):
                return _timeout()
            response = result.model_dump(mode="json", exclude_none=True)
            SearchResult.model_validate(response)
            if (
                result.query != payload.query
                or len(result.results) > payload.limit
                or any(item.document_id not in scope for item in result.results)
            ):
                raise ValueError("Search result violates the capability scope or limit.")
            return JSONResponse(response)
        except Exception:
            return error_response(503, "SOURCE_UNAVAILABLE", "Document search is unavailable.", retryable=True)

    return app


def _expired(deadline: int | None) -> bool:
    return deadline is not None and deadline <= time.time_ns() // 1_000_000


def _timeout() -> JSONResponse:
    return error_response(408, "TIMEOUT", "Search deadline elapsed.", retryable=True)
