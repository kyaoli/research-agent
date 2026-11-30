"""Persistent document library and generation-aware hybrid search."""

import json
import re
import sqlite3
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, version
from os import environ, fsync
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import BinaryIO, Literal
from uuid import uuid4

from dotenv import dotenv_values
from pydantic import Field, FiniteFloat, ValidationError

from . import observability
from .pipeline_metrics import HYBRID_SEARCH, QDRANT_DEGRADATIONS, RERANK, cache_event
from .contracts import ContractModel, Evidence, SearchRequest, SearchResult, SourceReadRequest
from .documents import DOCUMENT_FORMATS, ParsedDocument, parse_snapshot
from .library_index import QdrantIndex, focus_index, lexical_query, lexical_terms, reciprocal_ranks
from .library_tenancy import DEMO_OWNER_ID, Visibility, upgrade_legacy_ownership
from .shared_cache import SharedCache, fingerprint
from .search import (
    MINILM_RERANKER, BgeSmallZhEmbedder, CpuCrossEncoder, PassageReranker, TextEmbedder,
    configured_embedder, configured_path, configured_threshold, rerank_order,
)


DocumentStatus = Literal["queued", "processing", "ready", "failed", "cancelled", "interrupted", "deleted"]
StopStatus = Literal["failed", "cancelled", "interrupted"]
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
_CANDIDATE_COUNT = 40
_PARSE_CACHE_SCHEMA = 2  # Increment when the cached parser or chunking representation changes.
_PARSE_CACHE_FRESHNESS = timedelta(days=7)


class LibraryError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def workbench_data_dir(root: Path, values: Mapping[str, str | None]) -> Path:
    """Resolve a service directory without mutating a legacy migration source."""
    directory = configured_path(root, values, "RESEARCH_DATA_DIR") or root / "data/stage1"
    if (directory / "application.sqlite").exists():
        raise LibraryError(
            "MIGRATION_REQUIRED", "检测到旧业务库 application.sqlite。请先运行 scripts/migrate_application.py，"
            "再将 RESEARCH_DATA_DIR 指向新的迁移目标目录。",
        )
    return directory


class KnowledgeBase(ContractModel):
    owner_id: str
    visibility: Visibility
    id: str
    name: str
    created_at: str


class Document(ContractModel):
    id: str
    knowledge_base_id: str
    filename: str
    format: str
    status: DocumentStatus
    created_at: str
    error: str | None
    chunk_count: int


class LibrarySearchResult(SearchResult):
    degraded: bool


class CachedRanking(ContractModel):
    matches: list[tuple[str, FiniteFloat]] = Field(max_length=8)
    truncated: bool


def _model_identity(model) -> tuple:
    implementation = type(model)
    return (
        implementation.__module__, implementation.__qualname__, getattr(model, "model_name", None),
        str(getattr(model, "model_path", None)), getattr(model, "query_instruction", None),
    )


class DocumentReadResult(ContractModel):
    evidence: list[Evidence]
    truncated: bool
    next_cursor: int | None


class Library:
    def __init__(
        self,
        data_dir: Path,
        *,
        qdrant_url: str,
        qdrant_api_key: str | None = None,
        collection: str = "research_stage1",
        embedder: TextEmbedder | None = None,
        rapidocr_model_dir: Path | None = None,
        score_threshold: float | None = 0.55,
        reranker: PassageReranker | None = None,
        rerank_depth: int = 12,
        redis_url: str | None = None,
    ) -> None:
        if not 1 <= rerank_depth <= _CANDIDATE_COUNT:
            raise ValueError(f"rerank_depth must be between 1 and {_CANDIDATE_COUNT}")
        self._reranker = reranker
        self._rerank_depth = rerank_depth
        self.data_dir = Path(data_dir).resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "metadata.sqlite"
        self._rapidocr_model_dir = rapidocr_model_dir
        self._embedder = embedder if embedder is not None else BgeSmallZhEmbedder()
        with self._connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(_SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            upgrade_legacy_ownership(db)
            if "embedding_model" not in {row["name"] for row in db.execute("PRAGMA table_info(core_library)")}:
                # Every library created before model selection used the BGE Chinese index.
                db.execute("ALTER TABLE core_library ADD COLUMN embedding_model TEXT NOT NULL DEFAULT 'BAAI/bge-small-zh-v1.5'")
            implementation = type(self._embedder)
            model_name = getattr(self._embedder, "model_name", f"{implementation.__module__}.{implementation.__qualname__}")
            db.execute("INSERT OR IGNORE INTO core_library(namespace, embedding_model) VALUES (?, ?)",
                       (str(uuid4()), model_name))
            profile = db.execute("SELECT namespace, embedding_model FROM core_library").fetchone()
            if profile["embedding_model"] != model_name:
                raise LibraryError(
                    "INDEX_MODEL_MISMATCH",
                    f"此资料目录使用 {profile['embedding_model']}。请恢复该模型配置，"
                    "或在独立的 RESEARCH_DATA_DIR 和 RESEARCH_QDRANT_COLLECTION 中用新模型重新入库。",
                )
            self.namespace = profile["namespace"]
            self.cache = SharedCache(redis_url, self.namespace) if redis_url else None
            self._index_profile = (qdrant_url, collection, score_threshold)
            self._vectors = QdrantIndex(qdrant_url, qdrant_api_key, collection, self.namespace,
                                        score_threshold=score_threshold)

    @classmethod
    def from_env(cls, root: Path) -> "Library":
        root = Path(root).resolve()
        values = {**dotenv_values(root / ".env"), **environ}

        url = values.get("RESEARCH_QDRANT_URL")
        if not url:
            raise LibraryError("SOURCE_UNAVAILABLE", "未设置向量数据库地址。")
        try:
            embedder = configured_embedder(root, values)
            enabled = (values.get("RESEARCH_RERANK_ENABLED") or "false").strip().lower()
            if enabled not in {"true", "false"}:
                raise ValueError("RESEARCH_RERANK_ENABLED must be true or false")
            reranker = None
            if enabled == "true":
                reranker = CpuCrossEncoder(
                    values.get("RESEARCH_RERANK_MODEL") or MINILM_RERANKER,
                    model_path=configured_path(root, values, "RESEARCH_RERANK_MODEL_PATH"),
                    cache_dir=embedder.cache_dir, threads=embedder.threads,
                )
            return cls(
                configured_path(root, values, "RESEARCH_DATA_DIR") or root / "data/stage1",
                qdrant_url=url,
                qdrant_api_key=values.get("RESEARCH_QDRANT_API_KEY") or None,
                collection=values.get("RESEARCH_QDRANT_COLLECTION") or "research_stage1",
                embedder=embedder, score_threshold=configured_threshold(values), reranker=reranker,
                rerank_depth=int(values.get("RESEARCH_RERANK_DEPTH") or "12"),
                redis_url=values.get("RESEARCH_REDIS_URL"),
                rapidocr_model_dir=configured_path(root, values, "RESEARCH_RAPIDOCR_MODEL_DIR"),
            )
        except ValueError as exc:
            raise LibraryError("INVALID_CONFIGURATION", f"检索配置无效。{exc}") from exc

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.db_path, timeout=8)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db
        finally:
            db.close()

    def create_knowledge_base(
        self, name: str, *, owner_id: str = DEMO_OWNER_ID, visibility: Visibility = "private",
    ) -> KnowledgeBase:
        name = name.strip()
        if not 1 <= len(name) <= 120:
            raise LibraryError("INVALID_ARGUMENT", "资料库名称须为 1 至 120 字符。")
        with self._connection() as db:
            return _insert_knowledge_base(db, name, owner_id, visibility)

    def ensure_demo_knowledge_base(self) -> KnowledgeBase:
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM core_knowledge_bases WHERE visibility = 'public_demo' ORDER BY created_at, id LIMIT 1"
            ).fetchone()
            if row is not None:
                return KnowledgeBase(**dict(row))
            return _insert_knowledge_base(db, "示例资料库", DEMO_OWNER_ID, "public_demo")

    def list_knowledge_bases(self, *, owner_id: str | None = None) -> list[KnowledgeBase]:
        with self._connection() as db:
            if owner_id is None:
                rows = db.execute("SELECT * FROM core_knowledge_bases ORDER BY created_at, id")
            else:
                rows = db.execute(
                    """SELECT * FROM core_knowledge_bases WHERE owner_id = ? OR visibility = 'public_demo'
                       ORDER BY created_at, id""", (owner_id,),
                )
            return [KnowledgeBase(**dict(row)) for row in rows]

    def get_knowledge_base(self, kb_id: str) -> KnowledgeBase:
        with self._connection() as db:
            return KnowledgeBase(**dict(_knowledge_base(db, kb_id)))

    def require_knowledge_base(self, kb_id: str, owner_id: str, *, write: bool = False) -> KnowledgeBase:
        kb = self.get_knowledge_base(kb_id)
        if kb.visibility != "public_demo" and kb.owner_id != owner_id:
            raise LibraryError("NOT_FOUND", "资料库不存在。")
        if write and kb.visibility == "public_demo":
            raise LibraryError("FORBIDDEN", "示例资料库只读。")
        return kb

    def require_document(self, document_id: str, owner_id: str, *, write: bool = False) -> Document:
        document = self.get_document(document_id)
        try:
            self.require_knowledge_base(document.knowledge_base_id, owner_id, write=write)
        except LibraryError as exc:
            if exc.code == "NOT_FOUND":
                raise LibraryError("NOT_FOUND", "文档不存在或已删除。") from None
            raise
        return document

    def register_upload(self, knowledge_base_id: str, filename: str, file: BinaryIO) -> tuple[Document, bool]:
        self.get_knowledge_base(knowledge_base_id)
        filename = re.split(r"[/\\]", filename)[-1]
        format_name = Path(filename).suffix.lower().removeprefix(".")
        if format_name not in DOCUMENT_FORMATS or not 1 <= len(filename) <= 255 or any(ord(c) < 32 for c in filename):
            raise LibraryError("INVALID_ARGUMENT", "请选择文件名有效的 PDF、DOCX、TXT 或 Markdown 文件。")

        pending = self.data_dir / "uploads"
        pending.mkdir(exist_ok=True)
        digest = sha256()
        size = 0
        temp_path = None
        original = None
        try:
            with NamedTemporaryFile(dir=pending, delete=False) as temp:
                temp_path = Path(temp.name)
                while data := file.read(1024 * 1024):
                    size += len(data)
                    if size > MAX_UPLOAD_BYTES:
                        raise LibraryError("FILE_TOO_LARGE", "上传文件不能超过 20 MiB。")
                    digest.update(data)
                    temp.write(data)
                if size == 0:
                    raise LibraryError("INVALID_ARGUMENT", "上传文件为空。")
                temp.flush()
                fsync(temp.fileno())
            with self._connection() as db:
                db.execute("BEGIN IMMEDIATE")
                _knowledge_base(db, knowledge_base_id)
                checksum = digest.hexdigest()
                existing = db.execute(
                    "SELECT * FROM core_documents WHERE knowledge_base_id = ? AND content_hash = ? AND status != 'deleted'",
                    (knowledge_base_id, checksum),
                ).fetchone()
                if existing is not None:
                    return _document(existing), True

                document_id = str(uuid4())
                original = self._original(document_id, format_name)
                original.parent.mkdir(parents=True)
                temp_path.replace(original)
                db.execute(
                    """INSERT INTO core_documents(id, knowledge_base_id, filename, format, status, created_at, content_hash)
                       VALUES (?, ?, ?, ?, 'queued', ?, ?)""",
                    (document_id, knowledge_base_id, filename, format_name, _now(), checksum),
                )
                record = _document(_document_row(db, document_id))
            return record, False
        except Exception:
            if original is not None:
                original.unlink(missing_ok=True)
            raise
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

    def get_document(self, document_id: str) -> Document:
        with self._connection() as db:
            return _document(_document_row(db, document_id))

    def list_documents(self, knowledge_base_id: str) -> list[Document]:
        with self._connection() as db:
            _knowledge_base(db, knowledge_base_id)
            rows = db.execute(
                "SELECT * FROM core_documents WHERE knowledge_base_id = ? AND status != 'deleted' ORDER BY created_at DESC, id",
                (knowledge_base_id,),
            )
            return [_document(row) for row in rows]

    def document_file(self, document_id: str) -> Path:
        with self._connection() as db:
            row = _document_row(db, document_id)
            path = self._original(row["id"], row["format"])
        if not path.is_file():
            raise LibraryError("NOT_FOUND", "原始文件无法读取。")
        return path

    def ingest(
        self, document_id: str, *, reindex: bool = False, attempt_id: str | None = None, reuse_parse: bool = False,
    ) -> Document:
        attempt_id = attempt_id or str(uuid4())
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = _document_row(db, document_id)
            if row["pending_generation"] is not None:
                raise LibraryError("CONFLICT", "此文档已有入库任务正在运行。")
            prior = db.execute(
                "SELECT published_at FROM core_generations WHERE document_id = ? AND attempt_id = ?",
                (document_id, attempt_id),
            ).fetchone()
            if prior is not None:
                if prior["published_at"] is not None:
                    return _document(row)
                raise LibraryError("CONFLICT", "该入库尝试已结束，请创建重试任务。")
            if row["active_generation"] is not None and not reindex:
                return _document(row)

            generation_id = str(uuid4())
            db.execute("INSERT INTO core_generations(id, document_id, attempt_id) VALUES (?, ?, ?)",
                       (generation_id, document_id, attempt_id))
            db.execute("UPDATE core_documents SET pending_generation = ?, status = 'processing', error = NULL WHERE id = ?",
                       (generation_id, document_id))

        error_message = "文档解析失败。若为 TXT 或 Markdown，请检查文件为 UTF-8 编码。"
        try:
            parsed = self._parse_document(row, reuse_parse=reuse_parse)
            if not parsed.evidence:
                error_message = "未从文档中提取出可检索文字。"
                raise ValueError(error_message)
            evidence = [item.model_copy(update={"evidence_id": _generation_evidence_id(generation_id, item.evidence_id)})
                        for item in parsed.evidence]
            self._write_structure(document_id, generation_id, parsed.structure)
            lexical_rows = [
                (" ".join(lexical_terms(item.retrieval_text)), " ".join(lexical_terms(item.title)),
                 generation_id, item.evidence_id)
                for item in evidence
            ]
            error_message = "向量索引写入失败，可以重试入库。"
            self._vectors.add(generation_id, evidence, self._embedder)
            error_message = "文档索引未能发布，可以重试入库。"
            return self._publish(document_id, generation_id, evidence, lexical_rows)
        except Exception as exc:
            try:
                self.mark_ingest_stopped(document_id, "failed", attempt_id=attempt_id, message=error_message)
            except LibraryError as stop_error:
                if stop_error.code != "NOT_FOUND":
                    raise
            # A delete or stop can race the worker's final vector write. Requeue
            # its unpublished generation even if an earlier cleanup ran already.
            with self._connection() as db:
                db.execute(
                    """INSERT OR IGNORE INTO core_vector_cleanup
                       SELECT id FROM core_generations WHERE id = ? AND published_at IS NULL""", (generation_id,),
                )
            if isinstance(exc, LibraryError):
                raise
            raise LibraryError("INGEST_FAILED", error_message) from None

    def _publish(self, document_id, generation_id, evidence, lexical_rows) -> Document:
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = _document_row(db, document_id)
            if row["pending_generation"] != generation_id:
                raise LibraryError("CONFLICT", "入库尝试已结束，未发布索引。")

            previous = row["active_generation"]
            if previous is not None:
                db.execute("DELETE FROM core_evidence_fts WHERE generation_id = ?", (previous,))
                _queue_cleanup(db, previous)
            db.executemany("INSERT INTO core_evidence VALUES (?, ?, ?)", [
                (item.evidence_id, generation_id, item.model_dump_json(exclude_none=True)) for item in evidence
            ])
            db.executemany("INSERT INTO core_evidence_fts VALUES (?, ?, ?, ?)", lexical_rows)
            db.execute("UPDATE core_generations SET published_at = ? WHERE id = ?", (_now(), generation_id))
            db.execute(
                """UPDATE core_documents SET status = 'ready', pending_generation = NULL,
                   active_generation = ?, chunk_count = ?, error = NULL WHERE id = ?""",
                (generation_id, len(evidence), document_id),
            )
            return _document(_document_row(db, document_id))

    def mark_enqueue_interrupted(self, document_id: str) -> None:
        with self._connection() as db:
            db.execute(
                """UPDATE core_documents SET status = 'interrupted', error = ?
                   WHERE id = ? AND status = 'queued' AND pending_generation IS NULL AND active_generation IS NULL""",
                ("入库任务未能提交，可以重试。", document_id),
            )

    def mark_ingest_stopped(
        self, document_id: str, status: StopStatus, *, attempt_id: str | None = None, message: str | None = None,
    ) -> Document:
        errors = {"failed": "文档入库失败。", "cancelled": "文档入库已取消。", "interrupted": "文档入库被中断。"}
        if status not in errors:
            raise ValueError("expected a stopped ingest status")
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = _document_row(db, document_id)
            pending = row["pending_generation"]
            if attempt_id is not None:
                # Recovery may beat a paused ingest child to its very first SQLite
                # transaction. Reserve the attempt as unpublished so it cannot start later.
                db.execute("""INSERT INTO core_generations(id,document_id,attempt_id) VALUES (?,?,?)
                              ON CONFLICT(document_id,attempt_id) DO NOTHING""",
                           (str(uuid4()), document_id, attempt_id))
            if pending is not None:
                pending_attempt = db.execute("SELECT attempt_id FROM core_generations WHERE id = ?", (pending,)).fetchone()[0]
                if attempt_id is not None and pending_attempt != attempt_id:
                    return _document(row)
                _queue_cleanup(db, pending)
            elif row["status"] in {"ready", "failed", "cancelled", "interrupted"}:
                return _document(row)
            status_after_stop = "ready" if row["active_generation"] is not None else status
            db.execute("UPDATE core_documents SET status = ?, error = ?, pending_generation = NULL WHERE id = ?",
                       (status_after_stop, (message or errors[status])[:256], document_id))
            return _document(_document_row(db, document_id))

    def ingest_published(self, document_id: str, attempt_id: str) -> bool:
        with self._connection() as db:
            return db.execute(
                "SELECT 1 FROM core_generations WHERE document_id = ? AND attempt_id = ? AND published_at IS NOT NULL",
                (document_id, attempt_id),
            ).fetchone() is not None

    def delete_document(self, document_id: str) -> Document:
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            _document_row(db, document_id)
            db.execute("DELETE FROM core_evidence_fts WHERE generation_id IN (SELECT id FROM core_generations WHERE document_id = ?)",
                       (document_id,))
            db.execute("INSERT OR IGNORE INTO core_vector_cleanup SELECT id FROM core_generations WHERE document_id = ?", (document_id,))
            db.execute(
                """UPDATE core_documents SET status = 'deleted', pending_generation = NULL,
                   active_generation = NULL, chunk_count = 0, error = NULL WHERE id = ?""", (document_id,),
            )
            return _document(_document_row(db, document_id, include_deleted=True))

    def cleanup_vectors(self, limit: int = 20) -> int:
        with self._connection() as db:
            queued = db.execute("SELECT generation_id FROM core_vector_cleanup ORDER BY rowid LIMIT ?", (limit,)).fetchall()
        removed = 0
        for item in queued:
            try:
                self._vectors.remove(item["generation_id"])
            except Exception:
                break
            with self._connection() as db:
                db.execute("DELETE FROM core_vector_cleanup WHERE generation_id = ?", (item["generation_id"],))
            removed += 1
        return removed

    def search(
        self, knowledge_base_id: str, query: str, document_ids: Sequence[str] = (), limit: int = 8,
        *, authorized_document_ids: Collection[str] | None = None, owner_id: str | None = None,
    ) -> LibrarySearchResult:
        if isinstance(document_ids, str):
            raise LibraryError("INVALID_ARGUMENT", "文档范围必须为文档 ID 列表。")
        try:
            request = SearchRequest(query=query, document_ids=list(document_ids), limit=limit)
        except (ValidationError, TypeError):
            raise LibraryError("INVALID_ARGUMENT", "查询或文档范围不符合要求。") from None

        with self._connection() as db:
            db.execute("BEGIN")
            kb = _knowledge_base(db, knowledge_base_id)
            if owner_id is not None and kb["visibility"] != "public_demo" and kb["owner_id"] != owner_id:
                raise LibraryError("NOT_FOUND", "资料库不存在。")
            scope = set(request.document_ids)
            documents = db.execute(
                "SELECT id, active_generation FROM core_documents WHERE knowledge_base_id = ? AND status != 'deleted'",
                (knowledge_base_id,),
            ).fetchall()
            if authorized_document_ids is not None:
                authorized = set(authorized_document_ids)
                documents = [row for row in documents if row["id"] in authorized]
            if not scope.issubset({row["id"] for row in documents}):
                raise LibraryError("OUT_OF_SCOPE", "所选文档不在当前检索范围内。")
            generations = [row["active_generation"] for row in documents
                           if row["active_generation"] and (not scope or row["id"] in scope)]
        if not generations:
            return LibrarySearchResult(query=request.query, results=[], truncated=False, degraded=False)

        if self.cache is None:
            return self._search_generations(knowledge_base_id, generations, request)

        generation_id = generations[0] if len(generations) == 1 else fingerprint(sorted(generations))
        parameters = fingerprint(
            kb["owner_id"], owner_id, self._index_profile, _model_identity(self._embedder),
            _model_identity(self._reranker), self._rerank_depth, request.query, request.limit,
        )
        key = f"{self.cache.prefix}:search:{knowledge_base_id}:{generation_id}:{parameters}"
        with self.cache.slot(key, ttl=300) as slot:
            if slot.value is not None:
                try:
                    ranking = CachedRanking.model_validate_json(slot.value)
                except ValidationError:
                    cache_event("retrieval", "degraded")
                    ranking = None
                if ranking is not None:
                    # A hit carries no document body. Recheck active membership
                    # after waiting for Redis or another worker's inference.
                    with self._connection() as db:
                        valid = _active_candidates(db, knowledge_base_id, generations, [eid for eid, _ in ranking.matches])
                    results = [Evidence.model_validate_json(valid[eid]).model_copy(update={"score": score})
                               for eid, score in ranking.matches if eid in valid]
                    cache_event("retrieval", "hit")
                    return LibrarySearchResult(query=request.query, results=results,
                                               truncated=ranking.truncated, degraded=False)

            cache_event("retrieval", "miss")
            result = self._search_generations(knowledge_base_id, generations, request)
            if slot.owns_lock and not result.degraded:
                slot.publish = CachedRanking(matches=[(item.evidence_id, item.score) for item in result.results],
                                             truncated=result.truncated).model_dump_json()
            return result

    def _search_generations(self, knowledge_base_id: str, generations: list[str], request: SearchRequest) -> LibrarySearchResult:
        status = "error"
        try:
            with HYBRID_SEARCH.time():
                result = self._hybrid_search(knowledge_base_id, generations, request)
            status = "degraded" if result.degraded else "ok"
            return result
        finally:
            observability.event("retrieval.completed", status=status)

    def _hybrid_search(self, knowledge_base_id: str, generations: list[str], request: SearchRequest) -> LibrarySearchResult:
        match = lexical_query(request.query)
        with self._connection() as db:
            lexical = _lexical_candidates(db, match, generations) if match else []
        degraded = False
        try:
            vector = self._embedder.embed_query(request.query).tolist()
        except Exception:
            semantic = []
            degraded = True
        else:
            try:
                semantic = self._vectors.search(generations, vector, _CANDIDATE_COUNT)
            except Exception:
                QDRANT_DEGRADATIONS.inc()
                semantic = []
                degraded = True
        ranked = reciprocal_ranks(lexical, semantic)
        if not ranked:
            return LibrarySearchResult(query=request.query, results=[], truncated=False, degraded=degraded)

        with self._connection() as db:
            db.execute("BEGIN")
            valid = _active_candidates(db, knowledge_base_id, generations, [item[0] for item in ranked])
        results = [Evidence.model_validate_json(valid[evidence_id]).model_copy(update={"score": score})
                   for evidence_id, score in ranked if evidence_id in valid]
        if self._reranker is not None and min(self._rerank_depth, len(results)) > 1:
            head = results[:self._rerank_depth]
            try:
                with RERANK.time():
                    order = rerank_order(self._reranker, request.query, [item.retrieval_text for item in head])
                results[:len(head)] = [head[i] for i in order]
            except Exception:
                degraded = True
            # A document may be deleted or reindexed during CPU inference.
            with self._connection() as db:
                active = _active_candidates(db, knowledge_base_id, generations, [item.evidence_id for item in results])
            results = [item for item in results if item.evidence_id in active]
        return LibrarySearchResult(query=request.query, results=results[:request.limit], truncated=len(results) > request.limit,
                                   degraded=degraded)

    def read_source(
        self, knowledge_base_id: str, evidence_id: str, document_ids: Sequence[str] = (), *,
        authorized_document_ids: Collection[str] | None = None, cursor: int | None = None,
        limit: int = 3, query: str | None = None, whole_source: bool = False,
    ) -> DocumentReadResult:
        if isinstance(document_ids, str):
            raise LibraryError("INVALID_ARGUMENT", "文档范围必须为文档 ID 列表。")
        try:
            request = SourceReadRequest(cursor=cursor, limit=limit, query=query)
        except ValidationError:
            raise LibraryError("INVALID_ARGUMENT", "阅读游标、查询词或片段数量不符合要求。") from None
        with self._connection() as db:
            db.execute("BEGIN")
            _knowledge_base(db, knowledge_base_id)
            anchor = db.execute(
                """SELECT e.generation_id, d.id AS document_id, d.chunk_count
                   FROM core_evidence e JOIN core_documents d ON d.active_generation = e.generation_id
                   WHERE e.id = ? AND d.knowledge_base_id = ? AND d.status != 'deleted'""",
                (evidence_id, knowledge_base_id),
            ).fetchone()
            if anchor is None:
                raise LibraryError("NOT_FOUND", "有效证据不存在或其资料已删除。")
            document_id = anchor["document_id"]
            if (
                (document_ids and document_id not in document_ids)
                or (authorized_document_ids is not None and document_id not in authorized_document_ids)
            ):
                raise LibraryError("OUT_OF_SCOPE", "此证据不在本次文档范围内。")

            generation_id = anchor["generation_id"]
            start = _document_read_start(db, generation_id, evidence_id, request, whole_source=whole_source)
            if start is None:
                return DocumentReadResult(evidence=[], truncated=False, next_cursor=None)
            items = _read_document_evidence(db, generation_id, start, request.limit)
            end = start + len(items)
            more = bool(items) and end < anchor["chunk_count"]
        return DocumentReadResult(evidence=items, truncated=start > 0 or more, next_cursor=end if more else None)

    def get_evidence(
        self, evidence_id: str, *, active_only: bool = False, owner_id: str | None = None,
    ) -> Evidence:
        with self._connection() as db:
            row = db.execute(
                """SELECT e.payload FROM core_evidence e JOIN core_generations g ON g.id = e.generation_id
                   JOIN core_documents d ON d.id = g.document_id
                   JOIN core_knowledge_bases k ON k.id = d.knowledge_base_id
                   WHERE e.id = ? AND g.published_at IS NOT NULL AND d.status != 'deleted'
                     AND (NOT ? OR d.active_generation = g.id)
                     AND (? IS NULL OR k.owner_id = ? OR k.visibility = 'public_demo')""",
                (evidence_id, active_only, owner_id, owner_id),
            ).fetchone()
        if row is None:
            raise LibraryError("NOT_FOUND", "证据不存在或原文已删除。")
        return Evidence.model_validate_json(row["payload"])

    def _original(self, document_id: str, format_name: str) -> Path:
        return self.data_dir / "documents" / document_id / f"original.{format_name}"

    def _parse_document(self, row: sqlite3.Row, *, reuse_parse: bool) -> ParsedDocument:
        original = self._original(row["id"], row["format"])
        if sha256(original.read_bytes()).hexdigest() != row["content_hash"]:
            raise ValueError("the document does not match its registered snapshot")
        cache = original.with_name("parse-cache.json")
        signature = {
            "schema": _PARSE_CACHE_SCHEMA,
            "hash": row["content_hash"],
            "format": row["format"],
            "filename": row["filename"],
        }
        if row["format"] in {"pdf", "docx"}:
            packages = {}
            for package in ("docling", "docling-core", "docling-parse", "rapidocr", "onnxruntime"):
                try:
                    packages[package] = version(package)
                except PackageNotFoundError:
                    packages[package] = None
            signature["packages"] = packages
            if model_dir := self._rapidocr_model_dir:
                models = {}
                for name in ("PP-OCRv6_det_small.onnx", "ch_ppocr_mobile_v2.0_cls_mobile.onnx",
                             "PP-OCRv6_rec_small.onnx", "ppocrv6_dict.txt"):
                    path = model_dir / name
                    if path.is_file():
                        stat = path.stat()
                        models[name] = [stat.st_size, stat.st_mtime_ns]
                signature["ocr_models"] = models
        if reuse_parse:
            parsed = self._read_parse_cache(cache, signature, row["id"])
            if parsed is not None:
                return parsed

        parsed = parse_snapshot(
            original, document_id=row["id"], title=Path(row["filename"]).stem[:256],
            rapidocr_model_dir=self._rapidocr_model_dir,
        )
        if parsed.evidence:
            self._save_parse_cache(cache, signature, parsed)
        return parsed

    @staticmethod
    def _read_parse_cache(cache: Path, signature: dict, document_id: str) -> ParsedDocument | None:
        try:
            data = json.loads(cache.read_text(encoding="utf-8"))
            age = datetime.now(timezone.utc) - datetime.fromisoformat(data["parsed_at"])
            if data["signature"] != signature or not timedelta(0) <= age < _PARSE_CACHE_FRESHNESS:
                return None
            structure = data["structure"]
            snapshot_id = f"sha256:{signature['hash']}"
            evidence = [Evidence.model_validate(item) for item in data["evidence"]]
            if (evidence and isinstance(structure, dict) and structure.get("format") == signature["format"]
                    and all(item.document_id == document_id and item.source_id == document_id
                            and item.snapshot_id == snapshot_id for item in evidence)):
                return ParsedDocument(evidence=evidence, structure=structure)
        except (OSError, KeyError, TypeError, ValueError):
            pass
        return None

    @staticmethod
    def _save_parse_cache(cache: Path, signature: dict, parsed: ParsedDocument) -> None:
        path = None
        try:
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=cache.parent, prefix=".parse-cache-", delete=False,
            ) as target:
                path = Path(target.name)
                json.dump({
                    "signature": signature, "parsed_at": _now(), "structure": parsed.structure,
                    "evidence": [item.model_dump(mode="json") for item in parsed.evidence],
                }, target, ensure_ascii=False)
                target.flush()
                fsync(target.fileno())
            path.replace(cache)
        except OSError:
            # Losing a derived cache does not prevent ingest.
            pass
        finally:
            if path is not None:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _write_structure(self, document_id: str, generation_id: str, structure: dict) -> None:
        directory = self.data_dir / "documents" / document_id / "generations" / generation_id
        directory.mkdir(parents=True)
        with (directory / "parsed.json").open("w", encoding="utf-8") as target:
            json.dump(structure, target, ensure_ascii=False)
            target.flush()
            fsync(target.fileno())


def _insert_knowledge_base(
    db: sqlite3.Connection, name: str, owner_id: str, visibility: Visibility,
) -> KnowledgeBase:
    record = KnowledgeBase(id=str(uuid4()), name=name, created_at=_now(), owner_id=owner_id, visibility=visibility)
    db.execute(
        """INSERT INTO core_knowledge_bases(id, name, created_at, owner_id, visibility)
           VALUES (:id, :name, :created_at, :owner_id, :visibility)""", record.model_dump(),
    )
    return record


def _knowledge_base(db: sqlite3.Connection, kb_id: str) -> sqlite3.Row:
    row = db.execute("SELECT * FROM core_knowledge_bases WHERE id = ?", (kb_id,)).fetchone()
    if row is None:
        raise LibraryError("NOT_FOUND", "资料库不存在。")
    return row


def _document_row(db: sqlite3.Connection, document_id: str, *, include_deleted: bool = False) -> sqlite3.Row:
    row = db.execute("SELECT * FROM core_documents WHERE id = ?", (document_id,)).fetchone()
    if row is None or (row["status"] == "deleted" and not include_deleted):
        raise LibraryError("NOT_FOUND", "文档不存在或已删除。")
    return row


def _document(row: sqlite3.Row) -> Document:
    return Document(**{key: row[key] for key in Document.model_fields})


def _queue_cleanup(db: sqlite3.Connection, generation_id: str) -> None:
    db.execute("INSERT OR IGNORE INTO core_vector_cleanup VALUES (?)", (generation_id,))


def _lexical_candidates(
    db: sqlite3.Connection, match: str, generations: list[str], *, limit: int = _CANDIDATE_COUNT,
) -> list[str]:
    rows = db.execute(
        """SELECT evidence_id FROM core_evidence_fts
           WHERE core_evidence_fts MATCH ? AND generation_id IN (SELECT value FROM json_each(?))
           ORDER BY bm25(core_evidence_fts, 1.4, 1), evidence_id LIMIT ?""",
        (match, json.dumps(generations), limit),
    )
    return [row["evidence_id"] for row in rows]


def _active_candidates(db: sqlite3.Connection, kb_id: str, generations: list[str], evidence_ids: list[str]) -> dict[str, str]:
    rows = db.execute(
        """SELECT e.id, e.payload FROM core_evidence e JOIN core_documents d ON d.active_generation = e.generation_id
           WHERE d.knowledge_base_id = ? AND d.status != 'deleted' AND e.id IN (SELECT value FROM json_each(?))
           AND e.generation_id IN (SELECT value FROM json_each(?))""",
        (kb_id, json.dumps(evidence_ids), json.dumps(generations)),
    )
    return {row["id"]: row["payload"] for row in rows}


def _document_read_start(
    db: sqlite3.Connection, generation_id: str, evidence_id: str, request: SourceReadRequest, *, whole_source: bool,
) -> int | None:
    if request.cursor is not None:
        return request.cursor
    if whole_source:
        if not request.query:
            return 0
        match = lexical_query(request.query)
        matches = _lexical_candidates(db, match, [generation_id], limit=1) if match else []
        if not matches:
            return None
        evidence_id = matches[0]

    focus = db.execute(
        """SELECT count(*) FROM core_evidence WHERE generation_id = ?
           AND rowid < (SELECT rowid FROM core_evidence WHERE id = ?)""",
        (generation_id, evidence_id),
    ).fetchone()[0]
    if request.query and not whole_source:
        nearby_start = max(0, focus - 4)
        nearby = _read_document_evidence(db, generation_id, nearby_start, 9)
        focus = nearby_start + focus_index(
            [item.retrieval_text for item in nearby], request.query, fallback=focus - nearby_start,
        )
    return max(0, focus - (request.limit - 1) // 2)


def _read_document_evidence(db: sqlite3.Connection, generation_id: str, start: int, limit: int) -> list[Evidence]:
    items = db.execute(
        """SELECT payload FROM core_evidence WHERE generation_id = ?
           ORDER BY rowid LIMIT ? OFFSET ?""", (generation_id, limit, start),
    )
    return [Evidence.model_validate_json(item["payload"]) for item in items]


def _generation_evidence_id(generation: str, item: str) -> str:
    return "ev:" + sha256(f"{generation}:{item}".encode()).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


_SCHEMA = """
CREATE TABLE IF NOT EXISTS core_library (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1) DEFAULT 1,
    namespace TEXT NOT NULL,
    embedding_model TEXT NOT NULL DEFAULT 'BAAI/bge-small-zh-v1.5'
);
CREATE TABLE IF NOT EXISTS core_knowledge_bases (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, created_at TEXT NOT NULL,
    owner_id TEXT NOT NULL DEFAULT 'demo',
    visibility TEXT NOT NULL DEFAULT 'private' CHECK (visibility IN ('private', 'public_demo'))
);
CREATE TABLE IF NOT EXISTS core_documents (
    id TEXT PRIMARY KEY, knowledge_base_id TEXT NOT NULL REFERENCES core_knowledge_bases,
    filename TEXT NOT NULL, format TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL,
    content_hash TEXT NOT NULL, error TEXT, chunk_count INTEGER NOT NULL DEFAULT 0,
    active_generation TEXT, pending_generation TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS core_active_hash ON core_documents(knowledge_base_id, content_hash)
    WHERE status != 'deleted';
CREATE INDEX IF NOT EXISTS core_documents_kb ON core_documents(knowledge_base_id, status);
CREATE INDEX IF NOT EXISTS core_documents_generation ON core_documents(active_generation);
CREATE TABLE IF NOT EXISTS core_generations (
    id TEXT PRIMARY KEY, document_id TEXT NOT NULL REFERENCES core_documents,
    attempt_id TEXT NOT NULL, published_at TEXT, UNIQUE(document_id, attempt_id)
);
CREATE TABLE IF NOT EXISTS core_evidence (
    id TEXT PRIMARY KEY, generation_id TEXT NOT NULL REFERENCES core_generations, payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS core_evidence_generation ON core_evidence(generation_id);
CREATE VIRTUAL TABLE IF NOT EXISTS core_evidence_fts USING fts5(
    terms, title, generation_id UNINDEXED, evidence_id UNINDEXED, tokenize='porter unicode61'
);
CREATE TABLE IF NOT EXISTS core_vector_cleanup (generation_id TEXT PRIMARY KEY REFERENCES core_generations);
"""
