"""Run the stage-0 capability server on the local Tailnet address."""

import json
import os
import subprocess
import sys
from ipaddress import IPv4Network, ip_address
from pathlib import Path

import uvicorn
from dotenv import dotenv_values
from pydantic import ValidationError

from research_core import Evidence, LocalDocumentSearch
from research_core.search import configured_embedder, configured_threshold

from . import CORPUS_DOCUMENT_IDS, create_app


ROOT = Path(__file__).resolve().parents[2]
DOCUMENT_ARTIFACT = ROOT / "artifacts" / "stage0" / "documents.json"
TAILSCALE_IPV4 = IPv4Network("100.64.0.0/10")


def tailscale_host() -> str:
    try:
        result = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, check=True, timeout=5)
        host = ip_address(result.stdout.strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        raise RuntimeError("The local Tailscale IPv4 address is unavailable.") from None
    if host not in TAILSCALE_IPV4:
        raise RuntimeError("The local address is outside the Tailscale IPv4 range.")
    return str(host)


def api_port(value: str | None) -> int:
    try:
        port = int(value) if value else 18110
    except ValueError:
        raise RuntimeError("RESEARCH_API_PORT must be an integer between 1024 and 65535.") from None
    if not 1024 <= port <= 65535:
        raise RuntimeError("RESEARCH_API_PORT must be an integer between 1024 and 65535.")
    return port


def load_evidence() -> list[Evidence]:
    try:
        payload = json.loads(DOCUMENT_ARTIFACT.read_text(encoding="utf-8"))
        evidence = [Evidence.model_validate(item) for item in payload["evidence"]]
    except (OSError, ValueError, KeyError, TypeError, ValidationError):
        raise RuntimeError("Run `python scripts/stage0.py prepare` to create the synthetic corpus.") from None
    if {item.document_id for item in evidence} != set(CORPUS_DOCUMENT_IDS):
        raise RuntimeError("The prepared corpus does not match the stage-0 document scope.")
    if len({item.evidence_id for item in evidence}) != len(evidence):
        raise RuntimeError("The prepared corpus contains duplicate evidence IDs.")
    return evidence


def main() -> int:
    config = {**dotenv_values(ROOT / ".env"), **os.environ}
    try:
        token = config.get("RESEARCH_SERVICE_TOKEN") or ""
        if not token:
            raise RuntimeError("Set RESEARCH_SERVICE_TOKEN or start with `python scripts/stage0.py demo`.")
        host = tailscale_host()
        port = api_port(config.get("RESEARCH_API_PORT"))
        evidence = load_evidence()
    except RuntimeError as error:
        print(error, file=sys.stderr)
        return 1

    try:
        search = LocalDocumentSearch(evidence, configured_embedder(ROOT, config), configured_threshold(config))
        app = create_app(search.search, service_token=token)
    except Exception:
        print("Unable to initialize the document search service. Check the embedding model and service token.", file=sys.stderr)
        return 1

    uvicorn.run(app, host=host, port=port, access_log=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
