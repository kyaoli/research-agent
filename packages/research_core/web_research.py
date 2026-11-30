"""Store task-scoped web candidates and references to immutable page snapshots."""

import asyncio
import json
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from time import monotonic
from typing import Literal
from uuid import uuid4

from pydantic import ValidationError

from . import observability
from .pipeline_metrics import WEB_FETCH, cache_event
from .contracts import ContractModel, Locator, SourceReadRequest
from .documents import _split_text, _text_chunks
from .library_index import focus_index
from .shared_cache import SharedCache, fingerprint
from .web_provider import DeepSeekWebProvider, WebError
from .web_urls import PublicURL, domain_matches, public_hostname, public_url


@dataclass(frozen=True)
class WebScope:
    domains: Sequence[str] = ()
    date_from: date | None = None
    date_to: date | None = None

    def __post_init__(self) -> None:
        if isinstance(self.domains, str) or len(self.domains) > 4:
            raise WebError("INVALID_ARGUMENT", "最多允许 4 个公网站点域名。")
        try:
            domains = tuple(dict.fromkeys(public_hostname(item) for item in self.domains))
        except (ValueError, AttributeError):
            raise WebError("INVALID_ARGUMENT", "站点限制须为公网站点域名。") from None
        object.__setattr__(self, "domains", domains)
        for bound in (self.date_from, self.date_to):
            if bound is not None and type(bound) is not date:
                raise WebError("INVALID_ARGUMENT", "网页日期须为有效日期。")
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise WebError("INVALID_ARGUMENT", "网页起始日期不能晚于截止日期。")

    def permits_host(self, host: str) -> bool:
        return not self.domains or any(domain_matches(host, domain) for domain in self.domains)

    def permits_date(self, published_at: datetime | None) -> bool:
        if self.date_from is None and self.date_to is None:
            return True
        if published_at is None:
            return False
        day = published_at.astimezone(UTC).date()
        return (not self.date_from or day >= self.date_from) and (not self.date_to or day <= self.date_to)

    def search_query(self, query: str) -> str:
        if not isinstance(query, str) or not query.strip():
            raise WebError("INVALID_ARGUMENT", "网页搜索词不能为空。")
        parts = [query.strip()]
        if self.domains:
            parts.append(" OR ".join(f"site:{domain}" for domain in self.domains))
        # The provider's after/before operators can exclude the boundary day.
        # Widen each bound by one day and enforce the exact inclusive UTC days locally.
        if self.date_from and self.date_from > date.min:
            parts.append(f"after:{self.date_from - timedelta(days=1)}")
        if self.date_to and self.date_to < date.max:
            parts.append(f"before:{self.date_to + timedelta(days=1)}")
        effective = " ".join(parts)
        if len(effective) > 128:
            raise WebError("INVALID_ARGUMENT", "搜索词加上站点和日期限制后须在 128 字符以内。")
        return effective


class WebCandidate(ContractModel):
    candidate_id: str
    title: str
    url: str
    snippet: str
    published_at: datetime | None
    searched_at: datetime


class WebSearchResult(ContractModel):
    candidates: list[WebCandidate]
    truncated: bool


class WebEvidence(ContractModel):
    evidence_id: str
    source_kind: Literal["web"] = "web"
    source_id: str
    snapshot_id: str
    document_id: None = None
    filename: str
    title: str
    text: str
    locators: list[Locator]
    file_url: None = None
    url: str
    fetched_at: datetime
    published_at: datetime | None
    content_sha256: str


class WebReadResult(ContractModel):
    evidence: list[WebEvidence]
    truncated: bool
    next_cursor: int | None
    snapshot_id: str
    source_id: str
    reused: bool = False


class CachedPage(ContractModel):
    title: str
    markdown: str
    fetched_at: datetime


class WebResearch:
    def __init__(self, data_dir: Path, provider: DeepSeekWebProvider, *, cache: SharedCache | None = None):
        self.cache = cache
        directory = Path(data_dir)
        directory.mkdir(parents=True, exist_ok=True)
        self.db_path = directory / "web.sqlite"
        self._provider = provider
        with self._connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(_SCHEMA)

    @contextmanager
    def _connection(self):
        db = sqlite3.connect(self.db_path, timeout=5)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db
        finally:
            db.close()

    async def search(
        self, task_id: str, query: str, *, scope: WebScope, count: int = 5, deadline: float | None = None,
    ) -> WebSearchResult:
        if type(count) is not int or not 1 <= count <= 5:
            raise WebError("INVALID_ARGUMENT", "每次最多返回 5 条网页候选。")
        hits = await self._provider.search(scope.search_query(query), count, deadline=deadline)
        searched_at = datetime.now(UTC)
        candidates = []
        rows = []
        seen = set()
        truncated = False
        for hit in hits:
            try:
                target = public_url(hit.url)
            except ValueError:
                continue
            if target.canonical in seen or not scope.permits_host(target.hostname) or not scope.permits_date(hit.published_at):
                continue
            seen.add(target.canonical)
            title = hit.title.strip() or target.hostname
            truncated = truncated or len(title) > 256 or len(hit.snippet) > 480
            candidate = WebCandidate(
                candidate_id=f"web-candidate:{uuid4().hex}", title=title[:256], url=target.original,
                snippet=hit.snippet[:480], published_at=hit.published_at, searched_at=searched_at,
            )
            candidates.append(candidate)
            rows.append((candidate.candidate_id, task_id, target.canonical, candidate.model_dump_json()))
        _check_deadline(deadline)
        with self._connection() as db:
            db.executemany("INSERT INTO web_candidates VALUES (?, ?, ?, ?)", rows)
        return WebSearchResult(candidates=candidates, truncated=truncated)

    async def fetch(
        self, task_id: str, *, scope: WebScope, candidate_id: str | None = None, url: str | None = None,
        explicit_urls: Sequence[str] = (), query: str | None = None, deadline: float | None = None,
        owner_id: str | None = None, before_fetch: Callable[[str], None] | None = None,
        reuse_snapshot: Callable[[str, str | None], WebReadResult | None] | None = None,
    ) -> WebReadResult:
        request = _read_request(None, 3, query)
        if (candidate_id is None) == (url is None):
            raise WebError("INVALID_ARGUMENT", "请选择网页候选或用户提供的链接。")
        if candidate_id is not None:
            candidate = self._candidate(task_id, candidate_id)
            target = _checked_url(candidate.url)
            published_at = candidate.published_at
        else:
            target = _checked_url(url)
            authorized_target = _explicitly_allowed(target, explicit_urls)
            if authorized_target is None:
                raise WebError("OUT_OF_SCOPE", "此链接未经本次任务授权，请先使用网页搜索。")
            target = authorized_target
            published_at = self._matching_date(task_id, target, scope)

        if not scope.permits_host(target.hostname):
            raise WebError("OUT_OF_SCOPE", "此网页超出本次任务允许的站点范围。")

        _check_deadline(deadline)
        if reuse_snapshot is not None:
            cached = reuse_snapshot(target.canonical, request.query)
            if cached is not None and cached.evidence and all(
                scope.permits_date(item.published_at) and _checked_url(item.url).canonical == target.canonical
                for item in cached.evidence
            ):
                return cached.model_copy(update={"reused": True})
        if not scope.permits_date(published_at):
            raise WebError("OUT_OF_SCOPE", "网页没有符合本次日期限制的发布时间，请先搜索并核对日期。")
        if before_fetch is not None:
            before_fetch(target.canonical)
        page = await self._fetch_page(target, scope, owner_id or task_id, deadline)
        fetched_at = page.fetched_at
        raw_title = page.title
        title = (raw_title.strip() or target.hostname)[:256]
        markdown = page.markdown
        paragraphs = [
            (chunk, [location.model_dump(mode="json", exclude_none=True) for location in locations])
            for text, _, locations in _text_chunks(markdown.replace("\r\n", "\n").replace("\r", "\n"), markdown=True)
            for chunk in _split_text(text, 1100)
        ]
        if not paragraphs:
            raise WebError("NO_CONTENT", "网页未返回可读正文。")
        source_id = "web-source:" + _sha(target.canonical)
        snapshot_id = "web-snapshot:" + _sha(json.dumps([target.canonical, raw_title, markdown], ensure_ascii=False))
        read_id = uuid4().hex
        content_hash = _sha(markdown)
        _check_deadline(deadline)
        with self._connection() as db:
            db.execute(
                "INSERT OR IGNORE INTO web_snapshots VALUES (?, ?, ?, ?, ?, ?)",
                (snapshot_id, source_id, title, content_hash, markdown, json.dumps(paragraphs, ensure_ascii=False)),
            )
            db.execute(
                "INSERT INTO web_reads VALUES (?, ?, ?, ?, ?, ?)",
                (read_id, task_id, snapshot_id, target.original, fetched_at.isoformat(),
                 published_at.isoformat() if published_at else None),
            )
            row = _snapshot_read(db, read_id, task_id)
            # Use the immutable stored passages even if a later parser version
            # splits the same returned Markdown differently.
            paragraphs = json.loads(row["paragraphs"])
            start = focus_index([item[0] for item in paragraphs], request.query) if request.query else 0
            _check_deadline(deadline)
        return _page_of_evidence(row, paragraphs, start, request.limit)

    async def _fetch_page(
        self, target: PublicURL, scope: WebScope, owner: str, deadline: float | None,
    ) -> CachedPage:
        async def fetch() -> CachedPage:
            started = monotonic()
            status = "error"
            try:
                page = await self._provider.fetch(target.canonical, deadline=deadline)
                status = "ok"
            except WebError as error:
                if error.code == "TIMEOUT":
                    status = "timeout"
                raise
            except asyncio.CancelledError:
                status = "cancelled"
                raise
            finally:
                WEB_FETCH.labels(status).observe(monotonic() - started)
                observability.event("web.fetch", status=status)
            return CachedPage(title=page.title, markdown=page.markdown, fetched_at=datetime.now(UTC))

        if self.cache is None:
            return await fetch()
        scope_id = fingerprint(
            owner, target.canonical, sorted(scope.domains), str(scope.date_from), str(scope.date_to),
            self._provider.cache_identity,
        )
        key = f"{self.cache.prefix}:web:{scope_id}"
        async with self.cache.async_slot(key, ttl=120, deadline=deadline) as slot:
            _check_deadline(deadline)
            if slot.value is not None:
                try:
                    page = CachedPage.model_validate_json(slot.value)
                except ValidationError:
                    cache_event("web", "degraded")
                else:
                    cache_event("web", "hit")
                    return page
            cache_event("web", "miss")
            page = await fetch()
            if slot.owns_lock:
                slot.publish = page.model_dump_json()
            return page

    def reuse_for_retry(
        self, task_id: str, ancestors: Sequence[str], canonical_url: str, *, scope: WebScope,
        maximum_age: timedelta, query: str | None = None, deadline: float | None = None,
    ) -> WebReadResult | None:
        request = _read_request(None, 3, query)
        target = _checked_url(canonical_url)
        if not scope.permits_host(target.hostname):
            return None
        source_id = "web-source:" + _sha(target.canonical)
        current = datetime.now(UTC)
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            for ancestor in ancestors:
                rows = db.execute(
                    _READ_SELECT + " WHERE r.task_id = ? AND s.source_id = ? ORDER BY r.fetched_at DESC, r.rowid DESC",
                    (ancestor, source_id),
                )
                for row in rows:
                    fetched_at = datetime.fromisoformat(row["fetched_at"])
                    published_at = datetime.fromisoformat(row["published_at"]) if row["published_at"] else None
                    if (not timedelta(0) <= current - fetched_at < maximum_age or not scope.permits_date(published_at)
                            or _checked_url(row["original_url"]).canonical != target.canonical):
                        continue
                    paragraphs = json.loads(row["paragraphs"])
                    if not paragraphs:
                        continue
                    read = db.execute(
                        """SELECT id FROM web_reads WHERE task_id=? AND snapshot_id=? AND original_url=?
                           AND fetched_at=? AND published_at IS ? ORDER BY rowid LIMIT 1""",
                        (task_id, row["snapshot_id"], row["original_url"], row["fetched_at"], row["published_at"]),
                    ).fetchone()
                    read_id = read["id"] if read is not None else uuid4().hex
                    if read is None:
                        db.execute(
                            "INSERT INTO web_reads VALUES (?, ?, ?, ?, ?, ?)",
                            (read_id, task_id, row["snapshot_id"], row["original_url"], row["fetched_at"], row["published_at"]),
                        )
                    start = focus_index([item[0] for item in paragraphs], request.query) if request.query else 0
                    _check_deadline(deadline)
                    return _page_of_evidence(_snapshot_read(db, read_id, task_id), paragraphs, start, request.limit)
        return None

    def read_source(
        self, task_id: str, source_id: str, *, cursor: int | None = None, limit: int = 3, query: str | None = None,
    ) -> WebReadResult:
        request = _read_request(cursor, limit, query)
        anchor = None
        with self._connection() as db:
            if source_id.startswith("web:"):
                read_id, anchor = _parse_evidence_id(source_id)
                row = _snapshot_read(db, read_id, task_id)
            else:
                row = _find_snapshot(db, source_id, task_id)
        paragraphs = json.loads(row["paragraphs"])
        if anchor is not None and anchor >= len(paragraphs):
            raise _missing_source()
        start = request.cursor
        if start is None:
            if request.query:
                start = focus_index([item[0] for item in paragraphs], request.query)
            elif anchor is not None:
                start = max(0, anchor - (request.limit - 1) // 2)
            else:
                start = 0
        return _page_of_evidence(row, paragraphs, start, request.limit)

    def evidence_task_id(self, evidence_id: str) -> str:
        """Resolve the owning read before loading a web snapshot for an HTTP client."""
        read_id, _ = _parse_evidence_id(evidence_id)
        with self._connection() as db:
            row = db.execute("SELECT task_id FROM web_reads WHERE id = ?", (read_id,)).fetchone()
        if row is None:
            raise _missing_source()
        return row["task_id"]

    def get_evidence(self, evidence_id: str, *, task_id: str | None = None) -> WebEvidence:
        read_id, ordinal = _parse_evidence_id(evidence_id)
        with self._connection() as db:
            row = _snapshot_read(db, read_id, task_id)
        paragraphs = json.loads(row["paragraphs"])
        if ordinal >= len(paragraphs):
            raise _missing_source()
        return _evidence(row, ordinal, paragraphs[ordinal])

    def _candidate(self, task_id: str, candidate_id: str) -> WebCandidate:
        with self._connection() as db:
            row = db.execute(
                "SELECT payload FROM web_candidates WHERE id = ? AND task_id = ?", (candidate_id, task_id),
            ).fetchone()
        if row is None:
            raise WebError("OUT_OF_SCOPE", "网页候选不属于本次任务。")
        return WebCandidate.model_validate_json(row["payload"])

    def _matching_date(self, task_id: str, target: PublicURL, scope: WebScope) -> datetime | None:
        with self._connection() as db:
            rows = db.execute(
                "SELECT payload FROM web_candidates WHERE task_id = ? AND canonical_url = ? ORDER BY rowid DESC",
                (task_id, target.canonical),
            ).fetchall()
        for row in rows:
            candidate = WebCandidate.model_validate_json(row["payload"])
            if candidate.published_at is not None and scope.permits_date(candidate.published_at):
                return candidate.published_at
        return None


def _checked_url(url: str) -> PublicURL:
    try:
        return public_url(url)
    except ValueError:
        raise WebError("OUT_OF_SCOPE", "只能访问没有凭据的公开 HTTP(S) 链接。") from None


def _explicitly_allowed(target: PublicURL, explicit_urls: Sequence[str]) -> PublicURL | None:
    for url in explicit_urls:
        try:
            allowed = public_url(url)
        except ValueError:
            continue
        if target.canonical == allowed.canonical:
            return allowed
    return None


def _check_deadline(deadline: float | None) -> None:
    if deadline is not None and monotonic() >= deadline:
        raise WebError("TIMEOUT", "网页工具已超过本次任务的截止时间。", retryable=True)


def _sha(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest()


def _read_request(cursor, limit, query) -> SourceReadRequest:
    try:
        return SourceReadRequest(cursor=cursor, limit=limit, query=query)
    except ValidationError:
        raise WebError("INVALID_ARGUMENT", "阅读游标、查询词或片段数量不符合要求。") from None


def _parse_evidence_id(evidence_id: str) -> tuple[str, int]:
    parts = evidence_id.split(":")
    if len(parts) != 3 or parts[0] != "web" or len(parts[1]) != 32 or not 1 <= len(parts[2]) <= 9:
        raise _missing_source()
    if not parts[2].isascii() or not parts[2].isdigit():
        raise _missing_source()
    ordinal = int(parts[2])
    if str(ordinal) != parts[2]:
        raise _missing_source()
    return parts[1], ordinal


def _snapshot_read(db: sqlite3.Connection, read_id: str, task_id: str | None) -> sqlite3.Row:
    row = db.execute(
        _READ_SELECT + " WHERE r.id = ? AND (? IS NULL OR r.task_id = ?)", (read_id, task_id, task_id),
    ).fetchone()
    if row is None:
        raise _missing_source()
    return row


def _find_snapshot(db: sqlite3.Connection, source_id: str, task_id: str) -> sqlite3.Row:
    rows = db.execute(
        _READ_SELECT + " WHERE r.task_id = ? AND (s.source_id = ? OR s.id = ?) ORDER BY r.rowid DESC",
        (task_id, source_id, source_id),
    ).fetchall()
    if not rows:
        raise _missing_source()
    if any(row["snapshot_id"] != rows[0]["snapshot_id"] for row in rows):
        raise WebError("INVALID_ARGUMENT", "该网页有多个快照，请使用对应的证据 ID 阅读。")
    return rows[0]


def _missing_source() -> WebError:
    return WebError("NOT_FOUND", "网页证据不存在或未在本次任务中读取。")


def _evidence(row: sqlite3.Row, ordinal: int, passage: list) -> WebEvidence:
    text, locators = passage
    return WebEvidence(
        evidence_id=f"web:{row['read_id']}:{ordinal}", source_id=row["source_id"], snapshot_id=row["snapshot_id"],
        filename=row["title"], title=row["title"], text=text, locators=[Locator.model_validate(item) for item in locators],
        url=row["original_url"], fetched_at=datetime.fromisoformat(row["fetched_at"]),
        published_at=datetime.fromisoformat(row["published_at"]) if row["published_at"] else None,
        content_sha256=row["content_sha256"],
    )


def _page_of_evidence(row: sqlite3.Row, paragraphs: list, start: int, limit: int) -> WebReadResult:
    items = [_evidence(row, i, passage) for i, passage in enumerate(paragraphs[start:start + limit], start=start)]
    end = start + len(items)
    more = bool(items) and end < len(paragraphs)
    return WebReadResult(
        evidence=items, truncated=start > 0 or more, next_cursor=end if more else None,
        snapshot_id=row["snapshot_id"], source_id=row["source_id"],
    )


_READ_SELECT = """
SELECT r.id AS read_id, r.snapshot_id, r.original_url, r.fetched_at, r.published_at,
       s.source_id, s.title, s.content_sha256, s.paragraphs
FROM web_reads r JOIN web_snapshots s ON s.id = r.snapshot_id
"""

_SCHEMA = """
CREATE TABLE IF NOT EXISTS web_candidates (
    id TEXT PRIMARY KEY, task_id TEXT NOT NULL, canonical_url TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS web_candidates_url ON web_candidates(task_id, canonical_url);
CREATE TABLE IF NOT EXISTS web_snapshots (
    id TEXT PRIMARY KEY, source_id TEXT NOT NULL, title TEXT NOT NULL, content_sha256 TEXT NOT NULL,
    markdown TEXT NOT NULL, paragraphs TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS web_reads (
    id TEXT PRIMARY KEY, task_id TEXT NOT NULL, snapshot_id TEXT NOT NULL REFERENCES web_snapshots(id),
    original_url TEXT NOT NULL, fetched_at TEXT NOT NULL, published_at TEXT
);
CREATE INDEX IF NOT EXISTS web_reads_task ON web_reads(task_id, snapshot_id);
"""
