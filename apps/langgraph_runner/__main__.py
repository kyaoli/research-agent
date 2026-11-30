"""Bounded stdin/NDJSON adapter, launched by the existing FastAPI worker."""

import asyncio
import re
import signal
import sys
import time
from pathlib import Path
from urllib.parse import urljoin

import httpx
from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field
from typing import Annotated, Literal

from apps.api.task_store import encode
from .graph import run
from .transport import ModelConfig, Transport, valid_notebook, validate_url


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Passage(Input):
    label: str = Field(pattern=r"^E[1-9][0-9]?$")
    text: str = Field(min_length=1, max_length=1200)


class Question(Input):
    question: str = Field(min_length=1, max_length=500)
    evidence: list[Passage] = Field(min_length=1, max_length=8)
    deadline_ms: int = Field(ge=1, le=300_000)


class Scope(Input):
    document_count: int = Field(ge=0)
    explicit_documents: bool = False
    web_domains: list[Annotated[str, Field(min_length=1, max_length=253)]] = Field(max_length=4)
    web_date_from: str | None
    web_date_to: str | None
    today_utc: str


class RestoredEvidence(Passage):
    evidence_id: str = Field(min_length=1, max_length=128)
    text: str = Field(min_length=1, max_length=1800)
    title: str
    source_id: str
    snapshot_id: str
    source_kind: Literal["document", "web"]
    url: str | None = Field(max_length=600)
    fetched_at: str | None


class Checkpoint(Input):
    notebook: dict
    evidence: list[RestoredEvidence] = Field(max_length=64)


class Agent(Input):
    mode: Literal["research"] | None = None
    question: str = Field(min_length=1, max_length=4000)
    allow_web: bool
    bridge_url: str = Field(max_length=1024)
    bridge_token: str = Field(min_length=24, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    deadline_ms: int = Field(ge=1)
    model_permit_url: str | None = Field(default=None, max_length=1024)
    checkpoint: Checkpoint | None = None
    scope: Scope | None = None


def parse_request(mode, raw):
    if mode == "qa":
        parsed = Question.model_validate_json(raw)
        if any(p.label != f"E{i}" or not p.text.strip() for i, p in enumerate(parsed.evidence, 1)):
            raise ValueError("Invalid evidence")
    else:
        parsed = Agent.model_validate_json(raw)
        research = parsed.mode == "research"
        if not research and (parsed.checkpoint or parsed.model_permit_url is not None or len(parsed.question) > 500):
            raise ValueError("Invalid agent options")
        parts = validate_url(parsed.bridge_url)
        if not re.fullmatch(r"/internal/tasks/[a-f0-9]{32}/tools/", parts.path):
            raise ValueError("Invalid tools endpoint")
        if research and parsed.model_permit_url != urljoin(parsed.bridge_url, "../model-permit"):
            raise ValueError("Invalid model permit endpoint")
        if parsed.deadline_ms > time.time() * 1000 + (600_000 if research else 180_000):
            raise ValueError("Invalid deadline")
        if parsed.checkpoint and not valid_notebook(parsed.checkpoint.notebook):
            raise ValueError("Invalid checkpoint notebook")
    if not parsed.question.strip():
        raise ValueError("Invalid question")
    return parsed.model_dump(exclude_unset=True)


async def main():
    if sys.argv[1:] not in (["qa"], ["agent"]):
        raise ValueError("Expected qa or agent")
    mode = sys.argv[1]
    limit = 16_000 if mode == "qa" else 768 * 1024
    raw = sys.stdin.buffer.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("Invalid input size")
    request = parse_request(mode, raw)
    load_dotenv(Path(__file__).resolve().parents[2] / ".env", override=False)
    config = ModelConfig.from_env(mode)
    def emit(event):
        print(encode(event), flush=True)
    loop = asyncio.get_running_loop()
    async with httpx.AsyncClient(timeout=httpx.Timeout(None, connect=10), follow_redirects=False) as client, httpx.AsyncClient(
        timeout=None, follow_redirects=False, trust_env=False,
    ) as bridge_client:
        task = asyncio.create_task(run(mode, request, Transport(config, client, bridge_client, request), emit))
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, task.cancel)
        try:
            status = await task
        finally:
            for sig in (signal.SIGINT, signal.SIGTERM):
                loop.remove_signal_handler(sig)
    return {"run.completed": 0, "run.cancelled": 130, "run.failed": 1}[status]


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except Exception:
        # Validation errors and provider exceptions can contain credentials or document text.
        print("The research runner could not start or complete.", file=sys.stderr)
        sys.exit(1)
