"""Credentials for live evaluation clients and disposable databases for fault drills."""

import os
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from dotenv import dotenv_values
import httpx
import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo


ROOT = Path(__file__).resolve().parents[1]


def evaluation_headers(base_url: str) -> dict[str, str]:
    config = {**dotenv_values(ROOT / ".env"), **os.environ}
    token = config.get("RESEARCH_EVAL_SESSION_TOKEN")
    if not token:
        return {}
    # Captures can contain a previously saved base_url. Bind the credential to the
    # operator's configured endpoint before sending it to any evaluation process.
    origin = config.get("RESEARCH_EVAL_ORIGIN")
    if not origin or httpx.URL(origin) != httpx.URL(base_url):
        raise ValueError("RESEARCH_EVAL_ORIGIN must match the evaluation base URL.")
    return {"Authorization": f"Bearer {token}"}


def evaluation_client(base_url: str) -> httpx.Client:
    return httpx.Client(base_url=base_url, headers=evaluation_headers(base_url), timeout=30, trust_env=False)


@contextmanager
def isolated_postgres(dsn: str | None):
    if not dsn:
        raise ValueError("Set RESEARCH_TEST_DATABASE_URL to a disposable PostgreSQL database.")
    schema = "test_" + uuid4().hex
    identifier = sql.Identifier(schema)
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(identifier))
        try:
            yield make_conninfo(dsn, options=f"-csearch_path={schema}")
        finally:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(identifier))
