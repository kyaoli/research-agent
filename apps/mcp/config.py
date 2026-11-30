"""Resolve operator grants once, before accepting MCP clients."""

import json
import os
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

from research_core import DeepSeekWebProvider, Library, LibraryError, WebResearch, WebScope
from research_core.library import workbench_data_dir
from research_core.web_urls import public_url

from .service import ResearchService


ROOT = Path(__file__).resolve().parents[2]


def _unique_keys(pairs: list[tuple]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate object key.")
    return result


def _json_setting(key: str, default: str):
    try:
        return json.loads(os.environ.get(key) or default, object_pairs_hook=_unique_keys)
    except ValueError:
        raise ValueError(f"{key} must contain valid JSON with unique object keys.") from None


def _string_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) and item for item in value)


def _freeze_scope(library: Library, owner_id: str) -> dict[str, frozenset[str]]:
    requested = _json_setting("RESEARCH_MCP_SCOPE", "{}")
    if not isinstance(requested, dict):
        raise ValueError("RESEARCH_MCP_SCOPE must map knowledge base IDs to document lists or '*'.")
    scope = {}
    for kb_id, selection in requested.items():
        if selection != "*" and not _string_list(selection):
            raise ValueError("Invalid document selection in RESEARCH_MCP_SCOPE.")
        try:
            library.require_knowledge_base(kb_id, owner_id)
            available = frozenset(doc.id for doc in library.list_documents(kb_id))
        except LibraryError:
            raise ValueError("Unknown or unavailable knowledge base in RESEARCH_MCP_SCOPE.") from None
        documents = available if selection == "*" else frozenset(selection)
        if not documents <= available:
            raise ValueError("Document outside its knowledge base in RESEARCH_MCP_SCOPE.")
        scope[kb_id] = documents
    return scope


def _date_setting(key: str) -> date | None:
    value = os.environ.get(key)
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        raise ValueError(f"{key} must contain an ISO date.") from None


def load_service(root: Path = ROOT) -> ResearchService:
    load_dotenv(root / ".env", override=False)
    # MCP clients can trigger inference on demand. Only use already installed CPU weights.
    os.environ["HF_HUB_OFFLINE"] = "1"
    owner_id = (os.environ.get("RESEARCH_MCP_OWNER_ID") or "").strip()
    if not owner_id:
        raise ValueError("Set RESEARCH_MCP_OWNER_ID to the workbench user ID for this server.")
    workbench_data_dir(root, os.environ)
    library = Library.from_env(root)
    scope = _freeze_scope(library, owner_id)
    enabled = (os.environ.get("RESEARCH_MCP_ALLOW_WEB") or "false").lower()
    if enabled == "false":
        return ResearchService(library, scope, owner_id=owner_id)
    if enabled != "true":
        raise ValueError("RESEARCH_MCP_ALLOW_WEB must be true or false.")

    domains = _json_setting("RESEARCH_MCP_WEB_DOMAINS", "[]")
    urls = _json_setting("RESEARCH_MCP_WEB_URLS", "[]")
    if not _string_list(domains) or not _string_list(urls):
        raise ValueError("Web domains and URLs must be JSON arrays of strings.")
    web_scope = WebScope(
        tuple(domains), _date_setting("RESEARCH_MCP_WEB_DATE_FROM"), _date_setting("RESEARCH_MCP_WEB_DATE_TO"),
    )
    for url in urls:
        try:
            target = public_url(url)
        except ValueError:
            raise ValueError("RESEARCH_MCP_WEB_URLS requires public HTTP(S) URLs.") from None
        if not web_scope.permits_host(target.hostname):
            raise ValueError("An explicit web URL falls outside the permitted domains.")
    api_key = os.environ.get("DEEPSEEK_API_KEY")
    if not api_key or not api_key.strip():
        raise ValueError("RESEARCH_MCP_ALLOW_WEB requires DEEPSEEK_API_KEY.")
    web = WebResearch(library.data_dir, DeepSeekWebProvider(api_key=api_key), cache=library.cache)
    return ResearchService(library, scope, owner_id=owner_id, web=web, web_scope=web_scope, explicit_urls=tuple(urls))
