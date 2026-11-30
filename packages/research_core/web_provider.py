"""DeepSeek's standalone Search and Fetch APIs."""

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from time import monotonic

import httpx

from .web_urls import public_url


PROVIDER_URL = "https://api.deepseek.com"
MAX_SEARCH_BYTES = 512 * 1024
MAX_FETCH_BYTES = 1024 * 1024
MAX_MARKDOWN_BYTES = 256 * 1024


class WebError(RuntimeError):
    def __init__(self, code: str, message: str, *, retryable: bool = False, status_code: int | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.status_code = status_code


@dataclass(frozen=True)
class SearchHit:
    url: str
    title: str
    snippet: str
    published_at: datetime | None


@dataclass(frozen=True)
class FetchedPage:
    title: str
    markdown: str


class DeepSeekWebProvider:
    def __init__(self, api_key: str, *, transport: httpx.AsyncBaseTransport | None = None, timeout: float = 12):
        self._api_key = api_key
        self.cache_identity = sha256((PROVIDER_URL + "\0" + api_key).encode()).hexdigest()
        self._transport = transport
        self._timeout = timeout

    async def search(self, query: str, count: int, *, deadline: float | None = None) -> list[SearchHit]:
        if not isinstance(query, str) or not 1 <= len(query) <= 128 or not query.strip():
            raise WebError("INVALID_ARGUMENT", "网页搜索词须为 1 至 128 字符。")
        if type(count) is not int or not 1 <= count <= 50:
            raise WebError("INVALID_ARGUMENT", "网页搜索条数须为 1 至 50。")
        payload = await self._post(
            "search", {"query": query, "count": count, "need_content": False}, MAX_SEARCH_BYTES, deadline,
        )
        rows = payload.get("results")
        if not isinstance(rows, list) or len(rows) > count:
            raise _invalid_response()
        items = []
        for row in rows:
            if not isinstance(row, dict) or not all(isinstance(row.get(key), str) for key in ("title", "snippet", "url")):
                raise _invalid_response()
            for key in ("title", "snippet", "url"):
                _utf8_size(row[key])
            items.append(SearchHit(
                url=row["url"], title=row["title"], snippet=row["snippet"], published_at=_published_at(row.get("date")),
            ))
        return items

    async def fetch(self, url: str, *, deadline: float | None = None) -> FetchedPage:
        try:
            target = public_url(url)
        except ValueError:
            raise WebError("OUT_OF_SCOPE", "只能读取公开 HTTP(S) 网页。") from None
        payload = await self._post("fetch", {"url": target.canonical}, MAX_FETCH_BYTES, deadline)
        title, markdown = payload.get("title"), payload.get("content")
        if not isinstance(title, str) or not isinstance(markdown, str):
            raise _invalid_response()
        if not markdown.strip():
            raise WebError("NO_CONTENT", "网页未返回可读正文。")
        _utf8_size(title)
        if _utf8_size(markdown) > MAX_MARKDOWN_BYTES:
            raise _too_large()
        return FetchedPage(title=title, markdown=markdown)

    async def _post(self, operation: str, payload: dict, max_bytes: int, deadline: float | None) -> dict:
        if not self._api_key:
            raise WebError("PROVIDER_UNAVAILABLE", "网页服务尚未配置。")
        remaining = min(self._timeout, deadline - monotonic()) if deadline is not None else self._timeout
        if remaining <= 0:
            raise _timeout_error()
        try:
            async with asyncio.timeout(remaining):
                async with httpx.AsyncClient(
                    base_url=PROVIDER_URL, transport=self._transport, trust_env=False, follow_redirects=False,
                    timeout=remaining,
                    headers={"Authorization": f"Bearer {self._api_key}", "Accept-Encoding": "identity"},
                ) as client:
                    async with client.stream("POST", f"/v1/tools/{operation}", json=payload) as response:
                        if response.status_code != 200:
                            raise _provider_failure(operation, response.status_code)
                        body = bytearray()
                        async for chunk in response.aiter_bytes():
                            if len(body) + len(chunk) > max_bytes:
                                raise _too_large()
                            body.extend(chunk)
        except (TimeoutError, httpx.TimeoutException):
            raise _timeout_error() from None
        except httpx.RequestError:
            raise WebError("PROVIDER_UNAVAILABLE", "暂时无法联系网页服务。", retryable=True) from None

        try:
            value = json.loads(body)
        except (ValueError, UnicodeError, RecursionError):
            raise _invalid_response() from None
        if not isinstance(value, dict):
            raise _invalid_response()
        return value


def _published_at(value) -> datetime | None:
    if not isinstance(value, str) or len(value) > 50:
        return None
    try:
        result = datetime.fromisoformat(value)
        return result.astimezone(UTC) if result.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _utf8_size(value: str) -> int:
    try:
        return len(value.encode("utf-8"))
    except UnicodeError:
        raise _invalid_response() from None


def _provider_failure(operation: str, status: int) -> WebError:
    if status in {408, 504}:
        return _timeout_error(status)
    if status == 429:
        return WebError("RATE_LIMITED", "网页服务请求过于频繁。", retryable=True, status_code=status)
    if operation == "fetch" and status == 403:
        return WebError("FETCH_BLOCKED", "网页服务拒绝读取此地址。", status_code=status)
    if operation == "fetch" and status == 404:
        return WebError("NO_CONTENT", "网页服务未能取得正文。", status_code=status)
    return WebError("PROVIDER_UNAVAILABLE", "网页服务暂时无法完成请求。", retryable=status >= 500, status_code=status)


def _timeout_error(status: int | None = None) -> WebError:
    return WebError("TIMEOUT", "网页服务请求超时。", retryable=True, status_code=status)


def _too_large() -> WebError:
    return WebError("RESPONSE_TOO_LARGE", "网页响应超过大小上限。")


def _invalid_response() -> WebError:
    return WebError("INVALID_PROVIDER_RESPONSE", "网页服务返回的结果格式无效。")
