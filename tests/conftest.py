"""Real database tests use disposable schemas in the explicitly supplied test DSN."""
import os
from pathlib import Path

import pytest
from dotenv import dotenv_values

from scripts.workbench_eval import isolated_postgres


def service_settings():
    return {**dotenv_values(Path(__file__).resolve().parents[1] / ".env"), **os.environ}


@pytest.fixture
def postgres_dsn():
    dsn = service_settings().get("RESEARCH_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("set RESEARCH_TEST_DATABASE_URL to run PostgreSQL integration tests")
    with isolated_postgres(dsn) as scoped:
        yield scoped


@pytest.fixture
def redis_url():
    url = service_settings().get("RESEARCH_TEST_REDIS_URL")
    if not url:
        pytest.skip("set RESEARCH_TEST_REDIS_URL to a disposable Redis server")
    return url
