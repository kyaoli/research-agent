import asyncio
import json
import os
import sqlite3
from io import BytesIO
from subprocess import CompletedProcess
from unittest.mock import patch

import pytest

from apps.mcp.config import load_service
from apps.mcp.__main__ import _http_host
from research_core import Library, LibraryError, WebError


@pytest.fixture
def configured_root(tmp_path):
    settings = {
        "RESEARCH_QDRANT_URL": "http://127.0.0.1:1",
        "RESEARCH_MCP_OWNER_ID": "alice",
        "RESEARCH_DATA_DIR": str(tmp_path / "library"),
    }
    with patch.dict(os.environ, settings, clear=True):
        yield tmp_path


def test_no_grants_by_default_and_no_web_store(configured_root):
    library = Library.from_env(configured_root)
    library.create_knowledge_base("unpublished")
    service = load_service(configured_root)
    result = asyncio.run(service.call("list_knowledge_bases", {}, owner="test"))
    assert result["knowledge_bases"] == []
    assert asyncio.run(service.call("search_web", {"query": "paper"}, owner="test"))["status"] == "error"
    assert not (library.data_dir / "web.sqlite").exists()
    assert os.environ["HF_HUB_OFFLINE"] == "1"


def test_env_file_scope_freezes_at_start_and_rejects_foreign_documents(configured_root):
    library = Library.from_env(configured_root)
    base = library.create_knowledge_base("selected", owner_id="alice")
    other = library.create_knowledge_base("other", owner_id="alice")
    first, _ = library.register_upload(base.id, "first.txt", BytesIO(b"one"))
    (configured_root / ".env").write_text("RESEARCH_MCP_SCOPE='" + json.dumps({base.id: "*"}) + "'\n")
    service = load_service(configured_root)
    library.register_upload(base.id, "later.txt", BytesIO(b"two"))
    args = {"knowledge_base_id": base.id}
    result = asyncio.run(service.call("list_documents", args, owner="test"))
    assert [item["id"] for item in result["documents"]] == [first.id]
    os.environ["RESEARCH_MCP_SCOPE"] = json.dumps({other.id: [first.id]})
    with pytest.raises(ValueError, match="RESEARCH_MCP_SCOPE"):
        load_service(configured_root)


def test_duplicate_scope_entry_cannot_replace_narrow_grant(configured_root):
    base = Library.from_env(configured_root).create_knowledge_base("selected", owner_id="alice")
    os.environ["RESEARCH_MCP_SCOPE"] = '{"%s":[],"%s":"*"}' % (base.id, base.id)
    with pytest.raises(ValueError, match="unique object keys"):
        load_service(configured_root)


def test_cli_binds_only_the_discovered_tailnet_address(monkeypatch):
    def tailscale_ip(command, **kwargs):
        assert command == ["tailscale", "ip", "-4"]
        return CompletedProcess(command, 0, stdout="100.64.0.42\n")

    monkeypatch.setattr("apps.mcp.__main__.subprocess.run", tailscale_ip)
    monkeypatch.setenv("RESEARCH_MCP_HOST", "")
    assert _http_host() == "100.64.0.42"
    monkeypatch.setenv("RESEARCH_MCP_HOST", "100.64.0.17")
    with pytest.raises(ValueError, match="must match"):
        _http_host()


@pytest.mark.parametrize(("key", "value"), [
    ("RESEARCH_MCP_ALLOW_WEB", "enabled"),
    ("RESEARCH_MCP_WEB_URLS", '["http://127.0.0.1/"]'),
    ("RESEARCH_MCP_WEB_URLS", '["https://elsewhere.org/"]'),
    ("RESEARCH_MCP_WEB_DOMAINS", '"example.org"'),
    ("RESEARCH_MCP_WEB_DATE_TO", "2024-02-30"),
    ("RESEARCH_MCP_WEB_DATE_TO", "2023-12-31"),
    ("DEEPSEEK_API_KEY", ""),
])
def test_invalid_web_policy_fails_before_opening_snapshot_store(configured_root, key, value):
    os.environ.update({
        "RESEARCH_MCP_ALLOW_WEB": "true",
        "RESEARCH_MCP_WEB_DOMAINS": '["example.org"]',
        "RESEARCH_MCP_WEB_DATE_FROM": "2024-01-01",
        "DEEPSEEK_API_KEY": "synthetic",
        key: value,
    })
    with pytest.raises((ValueError, WebError)):
        load_service(configured_root)
    assert not (configured_root / "library/web.sqlite").exists()


def test_missing_principal_or_foreign_private_library_rejected_before_serving(configured_root):
    library = Library.from_env(configured_root)
    private = library.create_knowledge_base("Bob only", owner_id="bob")
    os.environ["RESEARCH_MCP_SCOPE"] = json.dumps({private.id: "*"})
    with pytest.raises(ValueError, match="RESEARCH_MCP_SCOPE"):
        load_service(configured_root)
    del os.environ["RESEARCH_MCP_OWNER_ID"]
    with pytest.raises(ValueError, match="RESEARCH_MCP_OWNER_ID"):
        load_service(configured_root)


def test_server_refuses_legacy_data_before_metadata_upgrade(configured_root):
    data = configured_root / "library"
    data.mkdir()
    (data / "application.sqlite").touch()
    metadata = data / "metadata.sqlite"
    with sqlite3.connect(metadata) as db:
        db.execute("CREATE TABLE core_knowledge_bases(id TEXT PRIMARY KEY, name TEXT NOT NULL, created_at TEXT NOT NULL)")
    before = metadata.read_bytes()
    with pytest.raises(LibraryError, match="migrate_application.py"):
        load_service(configured_root)
    assert metadata.read_bytes() == before
    assert {path.name for path in data.iterdir()} == {"metadata.sqlite", "application.sqlite"}
