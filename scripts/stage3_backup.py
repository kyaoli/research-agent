"""Offline backup, restore, and isolated vector rebuild for the research workbench."""

import argparse
from contextlib import closing, contextmanager
import ctypes
from datetime import UTC, datetime
import fcntl
from hashlib import file_digest
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import stat
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]
DATABASES = {
    "metadata.sqlite": {"core_documents", "core_generations", "core_evidence", "core_evidence_fts", "core_library"},
    "application.sqlite": {"tasks", "conversations", "messages", "run_events", "research_work"},
    "web.sqlite": {"web_snapshots", "web_reads", "web_candidates"},
}
MANIFEST = "manifest.json"
RESTORE_MARKER = "stage3-restore.json"
ID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
DOCUMENT_PATH = re.compile(
    rf"documents/{ID}/(?:original\.(?:pdf|docx|md|markdown|txt)|parse-cache\.json|generations/{ID}/parsed\.json)"
)


class BackupError(Exception):
    pass


@contextmanager
def workbench_lock(data: Path):
    if not data.is_dir():
        raise BackupError("数据目录不存在。")
    fd = os.open(data / ".workbench.lock", os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise BackupError("工作台锁路径异常。")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BackupError("工作台正在运行或已有维护任务，请在服务停止后执行。") from None
        yield
    finally:
        os.close(fd)


def file_if_present(root: Path, relative: str) -> Path | None:
    """Reject symlinks and special files anywhere below the chosen root."""
    parts = PurePosixPath(relative).parts
    path = root
    for index, part in enumerate(parts):
        path = path / part
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            return None
        expected = stat.S_ISREG if index == len(parts) - 1 else stat.S_ISDIR
        if not expected(mode):
            raise BackupError("数据库或备份文件路径异常。")
    return path


def required_file(root: Path, relative: str) -> Path:
    path = file_if_present(root, relative)
    if path is None:
        raise BackupError(f"缺少必要文件 {relative}。")
    return path


def digest(path: Path) -> dict:
    with path.open("rb") as source:
        return {"size": os.fstat(source.fileno()).st_size, "sha256": file_digest(source, "sha256").hexdigest()}


def sqlite_read(source: Path) -> sqlite3.Connection:
    db = sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    return db


def validate_db(path: Path, tables: set[str]) -> None:
    # SQLite's FTS5 integrity check needs a write-capable connection even
    # though this runs only against the staging copy and persists no changes.
    with closing(sqlite3.connect(path)) as db:
        actual = {item[0] for item in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "tasks" in tables and any(row[1] == "resume_of" for row in db.execute("PRAGMA table_info(tasks)")):
            tables = tables | {"research_checkpoints"}
        if not tables <= actual or [row[0] for row in db.execute("PRAGMA quick_check")] != ["ok"]:
            raise BackupError("数据库缺少应用表或完整性检查失败。")
        if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise BackupError("数据库外键完整性检查失败。")


def copy_db(source: Path, destination: Path) -> None:
    with closing(sqlite_read(source)) as old, closing(sqlite3.connect(destination)) as new:
        old.backup(new)
        new.execute("PRAGMA journal_mode=DELETE")


def document_files(db: sqlite3.Connection):
    for row in db.execute("SELECT id, format, content_hash FROM core_documents ORDER BY id"):
        original = f'documents/{row["id"]}/original.{row["format"]}'
        cache = f'documents/{row["id"]}/parse-cache.json'
        yield original, True, row["content_hash"]
        yield cache, False, None
    for row in db.execute("SELECT id, document_id, published_at FROM core_generations ORDER BY id"):
        path = f'documents/{row["document_id"]}/generations/{row["id"]}/parsed.json'
        yield path, row["published_at"] is not None, None


def read_manifest(root: Path, filename: str = MANIFEST) -> dict:
    manifest = json.loads(required_file(root, filename).read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("schema") != 1 or not isinstance(manifest.get("files"), dict):
        raise BackupError("不支持此备份清单格式。")
    files = manifest["files"]
    if not DATABASES.keys() <= files.keys():
        raise BackupError("备份清单缺少应用数据库。")
    for path, entry in files.items():
        if path not in DATABASES and not DOCUMENT_PATH.fullmatch(path):
            raise BackupError("备份清单包含非法路径。")
        if (not isinstance(entry, dict) or type(entry.get("size")) is not int or entry["size"] < 0
                or not isinstance(entry.get("sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"])):
            raise BackupError("备份清单校验信息无效。")
    return manifest


def validate_metadata(root: Path, files: dict) -> None:
    with closing(sqlite_read(root / "metadata.sqlite")) as db:
        expected = set(DATABASES)
        for path, required, expected_hash in document_files(db):
            if path not in files:
                if required:
                    raise BackupError("备份缺少数据库引用的文档文件。")
                continue
            expected.add(path)
            if expected_hash is not None and files[path]["sha256"] != expected_hash:
                raise BackupError("原始文档与入库登记的内容哈希不一致。")
        if expected != files.keys():
            raise BackupError("备份包含数据库未登记的文档文件。")


@contextmanager
def new_directory(destination: Path):
    target = destination.expanduser().absolute()
    parent = target.parent.resolve(strict=True)
    target = parent / target.name
    if target.exists() or target.is_symlink():
        raise BackupError("输出目录必须是尚不存在的新目录。")
    with TemporaryDirectory(prefix=".stage3-", dir=parent) as workspace:
        pending = Path(workspace) / "payload"
        pending.mkdir(mode=0o700)
        yield pending
        # Linux renameat2 with RENAME_NOREPLACE closes the race with a
        # concurrently created destination. Source and target share a filesystem.
        libc = ctypes.CDLL(None, use_errno=True)
        rename = libc.renameat2
        rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        rename.restype = ctypes.c_int
        if rename(-100, os.fsencode(pending), -100, os.fsencode(target), 1) != 0:
            raise OSError(ctypes.get_errno(), "不能发布新目录")


def backup(source: Path, output: Path) -> dict:
    source = source.expanduser().resolve(strict=True)
    if output.expanduser().resolve().is_relative_to(source):
        raise BackupError("备份目录必须在源数据目录之外。")
    with workbench_lock(source), new_directory(output) as pending:
        if file_if_present(source, "application.sqlite") is None:
            raise BackupError("旧版备份需要 application.sqlite。PostgreSQL 工作台请备份业务数据库及配套资料目录。")
        files = {}
        for name, tables in DATABASES.items():
            copy_db(required_file(source, name), pending / name)
            validate_db(pending / name, tables)
            files[name] = digest(pending / name)
        with closing(sqlite_read(pending / "metadata.sqlite")) as db:
            for path, required, expected_hash in document_files(db):
                if not DOCUMENT_PATH.fullmatch(path):
                    raise BackupError("数据库中的文档路径无效。")
                original = file_if_present(source, path)
                if original is None:
                    if required:
                        raise BackupError(f"缺少必要文件 {path}。")
                    continue
                saved = pending / path
                saved.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(original, saved)
                files[path] = digest(saved)
                if expected_hash is not None and files[path]["sha256"] != expected_hash:
                    raise BackupError("原始文档与入库登记的内容哈希不一致。")
        manifest = {"schema": 1, "created_at": datetime.now(UTC).isoformat(), "files": files}
        (pending / MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def restore(source: Path, output: Path) -> dict:
    source = source.expanduser().resolve(strict=True)
    if output.expanduser().resolve().is_relative_to(source):
        raise BackupError("恢复目录必须在备份目录之外。")
    manifest = read_manifest(source)
    with new_directory(output) as pending:
        for name, expected in manifest["files"].items():
            saved = pending / name
            saved.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(required_file(source, name), saved)
            if digest(saved) != expected:
                raise BackupError(f"文件校验失败 {name}。")
        for name, tables in DATABASES.items():
            validate_db(pending / name, tables)
        validate_metadata(pending, manifest["files"])
        (pending / RESTORE_MARKER).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def active_evidence(db: sqlite3.Connection):
    from research_core.contracts import Evidence

    rows = db.execute(
        """SELECT d.id AS document_id, d.content_hash, g.id AS generation_id, e.id, e.payload
           FROM core_documents d JOIN core_generations g ON d.active_generation=g.id AND g.document_id=d.id
           JOIN core_evidence e ON g.id=e.generation_id
           WHERE d.status!='deleted' AND g.published_at IS NOT NULL
           ORDER BY g.id, e.rowid"""
    )
    for row in rows:
        item = Evidence.model_validate_json(row["payload"])
        if (item.evidence_id != row["id"] or item.document_id != row["document_id"]
                or item.source_id != row["document_id"] or item.snapshot_id != f'sha256:{row["content_hash"]}'):
            raise BackupError("活动证据与登记的 ID、资料或快照不一致。")
        yield row["generation_id"], item


def rebuild(data: Path, collection: str, url: str, config: dict, model_path: Path | None = None,
            *, embed_model: str | None = None) -> int:
    from itertools import groupby, islice

    from qdrant_client import models
    from research_core.library_index import QdrantIndex
    from research_core.search import BGE_ZH, configured_embedder

    data = data.expanduser().resolve(strict=True)
    main_dir = (ROOT / Path(config.get("RESEARCH_DATA_DIR") or "data/stage1").expanduser()).resolve()
    if data == main_dir or data == ROOT / "data/stage1":
        raise BackupError("向量重建必须使用独立恢复目录。")
    if (not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", collection)
            or collection in {"research_stage1", config.get("RESEARCH_QDRANT_COLLECTION")}):
        raise BackupError("重建集合须使用有效且独立于主配置的名称。")
    parsed = urlsplit(url)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username or parsed.password or parsed.query or parsed.fragment):
        raise BackupError("请指定有效的 Qdrant URL。")
    api_key = config.get("RESEARCH_QDRANT_API_KEY") if url.rstrip("/") == (config.get("RESEARCH_QDRANT_URL") or "").rstrip("/") else None
    os.environ["HF_HUB_OFFLINE"] = "1"

    with workbench_lock(data):
        files = read_manifest(data, RESTORE_MARKER)["files"]
        for name, expected in files.items():
            if digest(required_file(data, name)) != expected:
                raise BackupError("恢复目录已经改变，请从备份重新恢复到新目录。")
        with closing(sqlite_read(data / "metadata.sqlite")) as db:
            profile = db.execute("SELECT * FROM core_library").fetchone()
            stored = profile["embedding_model"] if "embedding_model" in profile.keys() else BGE_ZH
            target = embed_model or stored
            settings = {**config, "RESEARCH_EMBED_MODEL": target}
            if model_path is not None:
                settings["RESEARCH_EMBED_MODEL_PATH"] = str(model_path.expanduser().resolve(strict=True))
            elif target != (config.get("RESEARCH_EMBED_MODEL") or BGE_ZH):
                raise BackupError("恢复所需的模型与环境配置不同，请用 --embed-model-path 指定对应的离线模型目录。")
            embedder = configured_embedder(ROOT, settings)
            if embedder.model_path is None or not (embedder.model_path / "model_optimized.onnx").is_file():
                raise BackupError("指定路径缺少离线检索模型的 ONNX 权重。")
            # Validate every active record before creating the remote collection.
            expected = sum(1 for _ in active_evidence(db))
            # The migrated copy can later delete generations also present in the original.
            namespace = str(uuid4()) if target != stored else profile["namespace"]
            index = QdrantIndex(url, api_key, collection, namespace)
            try:
                if index.client.collection_exists(collection):
                    raise BackupError("目标 Qdrant 集合已存在，请指定新集合。")
                probe = embedder.embed_passages(["向量维度探测"])
                if probe.ndim != 2 or len(probe) != 1 or probe.shape[1] == 0:
                    raise BackupError("无法读取离线检索模型的向量维度。")
                created = index.client.create_collection(
                    collection, vectors_config=models.VectorParams(size=probe.shape[1], distance=models.Distance.COSINE),
                )
                if not created:
                    raise BackupError("Qdrant 未确认创建新集合。")
                for name in ("namespace", "generation"):
                    index.client.create_payload_index(
                        collection, field_name=name, field_schema=models.PayloadSchemaType.KEYWORD, wait=True,
                    )
                for generation, group in groupby(active_evidence(db), key=lambda entry: entry[0]):
                    items = (entry[1] for entry in group)
                    while batch := list(islice(items, 64)):
                        index.add(generation, batch, embedder)
                if index.client.count(collection, exact=True).count != expected:
                    raise BackupError("重建向量数量与活动证据不一致。")
            finally:
                index.client.close()
        # Publish a changed embedding profile only after the isolated collection is complete.
        if target != stored:
            with closing(sqlite3.connect(data / "metadata.sqlite")) as writable, writable:
                writable.execute("BEGIN IMMEDIATE")
                if "embedding_model" not in profile.keys():
                    writable.execute("ALTER TABLE core_library ADD COLUMN embedding_model TEXT "
                                     "NOT NULL DEFAULT 'BAAI/bge-small-zh-v1.5'")
                writable.execute("UPDATE core_library SET embedding_model=?, namespace=?", (target, namespace))
        return expected


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    save = commands.add_parser("backup")
    save.add_argument("--data-dir", required=True, type=Path)
    save.add_argument("--output", required=True, type=Path)
    load = commands.add_parser("restore")
    load.add_argument("--backup", required=True, type=Path)
    load.add_argument("--data-dir", required=True, type=Path)
    vectors = commands.add_parser("rebuild-vectors")
    vectors.add_argument("--data-dir", required=True, type=Path)
    vectors.add_argument("--collection", required=True)
    vectors.add_argument("--qdrant-url", required=True)
    vectors.add_argument("--embed-model-path", type=Path)
    vectors.add_argument("--embed-model", help="Change the embedding model in this isolated restored copy.")
    args = parser.parse_args(argv)

    try:
        if args.command == "backup":
            manifest = backup(args.data_dir, args.output)
        elif args.command == "restore":
            manifest = restore(args.backup, args.data_dir)
        else:
            from dotenv import dotenv_values

            config = {**dotenv_values(ROOT / ".env"), **os.environ}
            count = rebuild(args.data_dir, args.collection, args.qdrant_url, config, args.embed_model_path,
                            embed_model=args.embed_model)
            print(f"独立 Qdrant 集合已校验，共 {count} 条活动证据。")
            return 0
    except KeyboardInterrupt:
        return 130
    except BackupError as error:
        print(str(error), file=sys.stderr)
        return 1
    except Exception:
        print("操作失败。请检查文件权限、SQLite 与 Qdrant 状态，或本地模型路径。", file=sys.stderr)
        return 1

    print(f"操作完成，共校验 {len(manifest['files'])} 个文件。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
