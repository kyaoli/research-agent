"""Transactional business storage shared by accounts and the task queue."""
from collections.abc import Callable
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
import hashlib
import hmac
import logging
from pathlib import Path
import re
import secrets
import sqlite3
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool


class TaskError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def now() -> str:
    return datetime.now(UTC).isoformat()


# Keep legacy JSON and UTC timestamp strings byte-for-byte when importing them.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS application_library (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), namespace TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE, password_hash TEXT,
    is_demo INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_user ON sessions(user_id);
CREATE INDEX IF NOT EXISTS sessions_expiry ON sessions(expires_at);
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY, knowledge_base_id TEXT NOT NULL, title TEXT NOT NULL, created_at TEXT NOT NULL,
    owner_id TEXT NOT NULL REFERENCES users(id), UNIQUE (id, owner_id)
);
CREATE INDEX IF NOT EXISTS conversations_owner ON conversations(owner_id, knowledge_base_id, created_at);
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY, knowledge_base_id TEXT NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL,
    stage TEXT NOT NULL, created_at TEXT NOT NULL, error TEXT, result TEXT, payload TEXT NOT NULL,
    conversation_id TEXT, document_id TEXT, request_key TEXT, retry_of TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0, resume_of TEXT REFERENCES tasks(id) DEFERRABLE INITIALLY DEFERRED
        CHECK (resume_of IS NULL OR (retry_of IS NOT NULL AND resume_of=retry_of)),
    owner_id TEXT NOT NULL REFERENCES users(id), UNIQUE (id, owner_id),
    UNIQUE (id, conversation_id), UNIQUE (conversation_id, request_key),
    FOREIGN KEY (conversation_id, owner_id) REFERENCES conversations(id, owner_id),
    FOREIGN KEY (retry_of, owner_id) REFERENCES tasks(id, owner_id) DEFERRABLE INITIALLY DEFERRED
);
CREATE INDEX IF NOT EXISTS tasks_queue ON tasks(kind, status, created_at);
CREATE INDEX IF NOT EXISTS tasks_owner_library ON tasks(owner_id, knowledge_base_id, created_at);
CREATE INDEX IF NOT EXISTS tasks_document ON tasks(document_id);
CREATE UNIQUE INDEX IF NOT EXISTS task_retries ON tasks(retry_of) WHERE retry_of IS NOT NULL;
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL REFERENCES conversations(id),
    role TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL, task_id TEXT NOT NULL,
    citations TEXT NOT NULL, status TEXT NOT NULL, UNIQUE (task_id, role),
    FOREIGN KEY (task_id, conversation_id) REFERENCES tasks(id, conversation_id)
);
CREATE INDEX IF NOT EXISTS conversation_messages ON messages(conversation_id, created_at);
CREATE TABLE IF NOT EXISTS run_events (
    task_id TEXT NOT NULL REFERENCES tasks(id), seq BIGINT NOT NULL, type TEXT NOT NULL, data TEXT NOT NULL,
    created_at TEXT NOT NULL, PRIMARY KEY(task_id, seq)
);
CREATE TABLE IF NOT EXISTS research_work (
    task_id TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE, data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS research_checkpoints (
    task_id TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE, schema_version INTEGER NOT NULL,
    created_at TEXT NOT NULL, data TEXT NOT NULL
);
"""


class Connection:
    """Use the same parameterized queries and business transitions on both backends."""
    def __init__(self, db, *, postgres: bool, write: bool):
        self.db = db
        self.postgres = postgres
        # Business transitions never update identifiers. Permit concurrent FK
        # checks for retries/admission while serializing edits to the same row.
        self.for_update = " FOR NO KEY UPDATE" if postgres and write else ""
        self.changed_tasks: set[str] = set()
        self.telemetry_after_commit: list[Callable[[], None]] = []

    def execute(self, sql, params=()):
        if self.postgres:
            sql = sql.replace("?", "%s")
        return self.db.execute(sql, params)

    def lock_document(self, document_id):
        if self.postgres:
            # An ingest can be enqueued before any task row exists for this document.
            self.execute("SELECT pg_advisory_xact_lock(hashtextextended(?, 0))", (document_id,))


_USERNAME = re.compile(r"[a-z0-9_][a-z0-9_.-]{2,63}")


def _password_hash(password: str, salt: bytes) -> str:
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=3, maxmem=64*1024*1024)
    return f"scrypt-32768-8-3${salt.hex()}${digest.hex()}"


def _user(row) -> dict:
    return {"id": row["id"], "username": row["username"], "is_demo": bool(row["is_demo"])}


class BusinessStore:
    def __init__(self, directory: Path | None = None, *, dsn: str | None = None,
                 pool_size: int = 8, slow_quota: int = 2):
        if (directory is None) == (dsn is None):
            raise ValueError("Select a PostgreSQL DSN or an offline SQLite directory.")
        self.dsn = dsn
        if slow_quota < 1 or pool_size < 1:
            raise ValueError("pool_size and slow_quota must be positive.")
        self.slow_quota = slow_quota
        self.notify_event = None
        self.pool = None
        if dsn is not None:
            # Reject malformed DSNs synchronously before a background pool thread logs them.
            psycopg.conninfo.conninfo_to_dict(dsn)
            self.pool = ConnectionPool(dsn, kwargs={"row_factory": dict_row}, min_size=0,
                                       max_size=pool_size, timeout=8, open=True)
        if directory is not None:
            directory.mkdir(parents=True, exist_ok=True)
            self.path = directory / "application.sqlite"
            with closing(sqlite3.connect(self.path)) as db:
                db.execute("PRAGMA journal_mode=WAL")
        try:
            self._initialize_schema()
        except BaseException:
            self.close()
            raise

    def _initialize_schema(self):
        with self.connection(write=True) as db:
            if db.postgres:
                db.execute("SELECT pg_advisory_xact_lock(6108125413101)")
                # Starting another API/worker against a live queue must not acquire
                # schema modification locks on tables that the workers are using.
                if db.execute("SELECT to_regclass('business_schema') AS version_table").fetchone()["version_table"]:
                    version = db.execute("SELECT version FROM business_schema WHERE singleton=1").fetchone()
                    if version and version["version"] == 3:
                        return
                    if version and version["version"] == 2:
                        db.execute("ALTER TABLE tasks ADD COLUMN request_id TEXT")
                        db.execute("UPDATE business_schema SET version=3 WHERE singleton=1")
                        return
                    raise ValueError("Unsupported business schema version.")
            for statement in _SCHEMA.split(";"):
                if statement.strip():
                    db.execute(statement)
            if db.postgres:
                db.execute("ALTER TABLE messages ADD COLUMN IF NOT EXISTS ordinal BIGINT GENERATED ALWAYS AS IDENTITY")
            elif not any(row["name"] == "resume_of" for row in db.execute("PRAGMA table_info(tasks)")):
                db.execute("ALTER TABLE tasks ADD COLUMN resume_of TEXT REFERENCES tasks(id)")
            self._upgrade_scheduler(db)
            db.execute("""INSERT INTO users(id, username, is_demo, created_at)
                          VALUES ('demo','demo',1,?) ON CONFLICT(id) DO NOTHING""", (now(),))
            if db.postgres:
                db.execute("""CREATE TABLE business_schema (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1), version INTEGER NOT NULL)""")
                db.execute("INSERT INTO business_schema VALUES (1,3)")

    @classmethod
    def postgres(cls, dsn: str, *, pool_size: int = 8, slow_quota: int = 2):
        if not dsn or not dsn.strip():
            raise ValueError("RESEARCH_DATABASE_URL is required.")
        return cls(dsn=dsn, pool_size=pool_size, slow_quota=slow_quota)

    @staticmethod
    def _upgrade_scheduler(db: Connection) -> None:
        # Derive the lane for existing rows and legacy imports as well as new tasks.
        mode = "payload::jsonb ->> 'mode'" if db.postgres else "json_extract(payload, '$.mode')"
        lane = f"CASE WHEN kind='ingest' THEN 'ingest' WHEN {mode} IN ('agent','research') THEN 'slow' ELSE 'fast' END"
        storage = "STORED" if db.postgres else "VIRTUAL"
        columns = {"lane": f"TEXT GENERATED ALWAYS AS ({lane}) {storage}", "leased_by": "TEXT", "request_id": "TEXT",
                   "lease_expires_at": "TIMESTAMPTZ" if db.postgres else "TEXT"}
        if db.postgres:
            # Avoid AccessExclusiveLock on every process startup after the initial upgrade.
            existing = {row["attname"] for row in db.execute(
                "SELECT attname FROM pg_attribute WHERE attrelid='tasks'::regclass AND NOT attisdropped")}
        else:
            existing = {row["name"] for row in db.execute("PRAGMA table_xinfo(tasks)")}
        for name, definition in columns.items():
            if name not in existing:
                db.execute(f"ALTER TABLE tasks ADD COLUMN {name} {definition}")
        db.execute("CREATE INDEX IF NOT EXISTS tasks_lane_queue ON tasks(lane,created_at,id) WHERE status='queued'")
        db.execute("CREATE INDEX IF NOT EXISTS tasks_expired ON tasks(lease_expires_at) WHERE status='running'")
        db.execute("""CREATE INDEX IF NOT EXISTS tasks_owner_pending ON tasks(owner_id,lane)
                      WHERE status IN ('queued','running')""")

    def close(self) -> None:
        if self.pool is not None:
            self.pool.close()

    @contextmanager
    def connection(self, *, write: bool = False):
        if self.pool is not None:
            with self.pool.connection() as db:
                if not write:
                    db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                transaction = Connection(db, postgres=True, write=write)
                yield transaction
        else:
            with closing(sqlite3.connect(self.path, timeout=8, isolation_level=None)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                transaction = Connection(db, postgres=False, write=write)
                yield transaction
                db.commit()
        for callback in transaction.telemetry_after_commit:
            try:
                callback()
            except Exception:
                # A measurement failure must not turn a committed write into a
                # failed request or suppress the durable event's SSE notification.
                logging.getLogger(__name__).warning("Could not record workbench task telemetry")
        if self.notify_event is not None:
            for task_id in transaction.changed_tasks:
                self.notify_event(task_id)

    @staticmethod
    def _bind_library(db, namespace: str) -> None:
        db.execute("INSERT INTO application_library VALUES (1,?) ON CONFLICT(singleton) DO NOTHING", (namespace,))
        stored = db.execute("SELECT namespace FROM application_library WHERE singleton=1").fetchone()
        if stored["namespace"] != namespace:
            raise TaskError("LIBRARY_MISMATCH", "这个业务库已绑定其他资料目录，请核对数据库连接和资料目录。")

    def bind_library(self, namespace: str) -> None:
        with self.connection(write=True) as db:
            self._bind_library(db, namespace)

    def register_user(self, username: str, password: str) -> dict:
        username = username.strip().lower()
        if not _USERNAME.fullmatch(username):
            raise TaskError("INVALID_ARGUMENT", "用户名须为 3 至 64 位英文、数字或下划线等字符。")
        if not 8 <= len(password) <= 128:
            raise TaskError("INVALID_ARGUMENT", "密码须为 8 至 128 个字符。")
        encoded = _password_hash(password, secrets.token_bytes(16))
        with self.connection(write=True) as db:
            row = db.execute("""INSERT INTO users(id, username, password_hash, created_at) VALUES (?,?,?,?)
                                ON CONFLICT(username) DO NOTHING RETURNING id, username, is_demo""",
                             (uuid4().hex, username, encoded, now())).fetchone()
            if row is None:
                raise TaskError("CONFLICT", "用户名已被使用。")
            return _user(row)

    def login_user(self, username: str, password: str) -> tuple[dict, str]:
        username = username.strip().lower()
        row = None
        if _USERNAME.fullmatch(username):
            with self.connection() as db:
                row = db.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
        encoded = row["password_hash"] if row else None
        # Burn the same KDF work for unknown, locked and wrong-password accounts.
        salt = bytes.fromhex(encoded.split("$")[1]) if encoded else bytes(16)
        candidate = _password_hash(password[:129], salt)
        if not encoded or not hmac.compare_digest(encoded, candidate):
            raise TaskError("UNAUTHORIZED", "用户名或密码错误。")
        return _user(row), self.issue_session(row["id"])

    def demo_session(self) -> tuple[dict, str]:
        user_id = uuid4().hex
        # This namespace cannot be registered or authenticated by password.
        with self.connection(write=True) as db:
            row = db.execute("""INSERT INTO users(id, username, is_demo, created_at)
                                VALUES (?,?,1,?) RETURNING id, username, is_demo""",
                             (user_id, f"demo/{user_id}", now())).fetchone()
            return _user(row), self._issue_session(db, user_id)

    @staticmethod
    def _issue_session(db, user_id: str) -> str:
        token = secrets.token_urlsafe(32)
        expires = (datetime.now(UTC) + timedelta(days=7)).isoformat()
        db.execute("INSERT INTO sessions(token_hash, user_id, expires_at) VALUES (?,?,?)",
                   (hashlib.sha256(token.encode()).hexdigest(), user_id, expires))
        return token

    def issue_session(self, user_id: str) -> str:
        with self.connection(write=True) as db:
            return self._issue_session(db, user_id)

    def session_user(self, token: str) -> dict:
        with self.connection() as db:
            row = db.execute("""SELECT u.id, u.username, u.is_demo FROM users u JOIN sessions s ON u.id=s.user_id
                                WHERE s.token_hash=? AND s.expires_at>?""",
                             (hashlib.sha256(token.encode()).hexdigest(), now())).fetchone()
            if row is None:
                raise TaskError("UNAUTHORIZED", "请先登录。")
            return _user(row)

    def revoke_session(self, token: str) -> None:
        with self.connection(write=True) as db:
            db.execute("DELETE FROM sessions WHERE token_hash=?", (hashlib.sha256(token.encode()).hexdigest(),))
