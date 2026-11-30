"""Private, disposable dependencies and deterministic HTTP peer for the load suite."""

import io
import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
import psycopg
from dotenv import dotenv_values
from redis import Redis
from redis.exceptions import ConnectionError as RedisUnavailable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from apps.api.__main__ import tailscale_host
from research_core import Library
from scripts.verify_stage2_cluster import port, stop, until
from scripts.verify_workbench_browser import WEB_URL, model_delta
from scripts.workbench_eval import isolated_postgres

IMAGES = {
    "pg": "postgres:16-alpine@sha256:cf78e76683b9ca8c5733cbbdce6c9262b45b6767934dd0a95e671f9a0fc20685",
    "redis": "redis:7.4@sha256:f3cd89d901f3ee81c80c6544f8ae175213fb97bf077cb555ef5673e1be0f8c68",
    "qdrant": "qdrant/qdrant:v1.20.1@sha256:d18c8e5061be3eaea2f53fbee1f0bf0382dc59cbb9b7112e41ffcc937ec14220",
}
QA = "电池 battery 的运行时长是多少？"
RESEARCH = "请依据记录说明整批隔离的原因和复验解除条件。"


class Peer(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.headers.get("Authorization") != "Bearer " + self.server.key:
            return self.send_error(401)
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        with self.server.lock:
            self.server.calls[self.path] += 1
        if self.path == "/v1/tools/fetch" and request.get("url") == WEB_URL:
            time.sleep(.12)
            payload = json.dumps({"title": "检验记录", "content": "密封环更换后通过保压复验。"})
            media = "application/json"
        elif self.path == "/chat/completions":
            messages = request["messages"]
            question = next(m["content"] for m in messages if m["role"] == "user")
            if question == RESEARCH and all(m["role"] != "tool" for m in messages):
                time.sleep(4)
            delta = model_delta(messages)
            finish = "tool_calls" if "tool_calls" in delta else "stop"
            frame = {"choices": [{"delta": delta, "finish_reason": finish}],
                     "usage": {"prompt_tokens": 120, "completion_tokens": 20, "total_tokens": 140}}
            payload = f"data: {json.dumps(frame)}\n\ndata: [DONE]\n\n"
            media = "text/event-stream"
        else:
            return self.send_error(404)
        body = payload.encode()
        self.send_response(200)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@dataclass
class User:
    http: httpx.Client
    username: str
    password: str
    kb: str
    conv: str
    id: str


class Harness:
    def __init__(self, stack, directory):
        self.stack = stack
        self.directory = directory
        self.host = tailscale_host()
        self.workers = []
        self.secrets = []
        self.name = "ra-load-" + uuid4().hex[:12]
        self.http = stack.enter_context(httpx.Client(trust_env=False, timeout=120))

    def container(self, service, target_port, variables, flags, command=()):
        name = f"{self.name}-{service}"
        address = port(self.host)
        args = ["docker", "create", "--name", name, "-p", f"{self.host}:{address}:{target_port}", *flags]
        for key in variables:
            args.extend(("-e", key))
        subprocess.run([*args, IMAGES[service], *command], env={**os.environ, **variables},
                       stdout=subprocess.DEVNULL, check=True)
        self.stack.callback(subprocess.run, ["docker", "rm", "-fv", name], check=True, stdout=subprocess.DEVNULL)
        subprocess.run(["docker", "start", name], check=True, stdout=subprocess.DEVNULL)
        return f"{self.host}:{address}"

    def setup(self, embedding, reranker):
        pg_key, redis_key, vector_key, model_key = [secrets.token_hex(24) for _ in range(4)]
        self.secrets.extend((pg_key, redis_key, vector_key, model_key))
        postgres = self.container("pg", 5432, {"POSTGRES_PASSWORD": pg_key},
                                  ["--tmpfs", "/var/lib/postgresql/data"])
        redis = self.container("redis", 6379, {"REDISCLI_AUTH": redis_key}, ["--tmpfs", "/data"],
                               ["sh", "-ec", 'exec redis-server --save "" --appendonly no --requirepass "$REDISCLI_AUTH"'])
        qdrant = self.container("qdrant", 6333, {"QDRANT__SERVICE__API_KEY": vector_key},
                                ["--tmpfs", "/qdrant/storage"])
        dsn = f"postgresql://postgres:{pg_key}@{postgres}/postgres"

        def pg_ready():
            try:
                with psycopg.connect(dsn, connect_timeout=2):
                    return True
            except psycopg.OperationalError:
                return False

        until(pg_ready)
        dsn = self.stack.enter_context(isolated_postgres(dsn))
        self.db = self.stack.enter_context(psycopg.connect(dsn, autocommit=True))
        redis_url = f"redis://:{redis_key}@{redis}/0"
        self.redis = self.stack.enter_context(Redis.from_url(redis_url))
        def dependency_versions():
            try:
                response = self.http.get(f"http://{qdrant}/", headers={"api-key": vector_key}, timeout=2)
                if response.is_success and self.redis.ping():
                    return response.json()["version"]
            except (httpx.TransportError, RedisUnavailable):
                pass
            return None

        qversion = until(dependency_versions)
        self.versions = {"postgres": self.db.execute("SHOW server_version").fetchone()[0],
                         "redis": self.redis.info("server")["redis_version"], "qdrant": qversion}
        assert qversion == "1.20.1"
        self.peer = ThreadingHTTPServer((self.host, 0), Peer)
        self.peer.key, self.peer.calls, self.peer.lock = model_key, Counter(), threading.Lock()
        threading.Thread(target=self.peer.serve_forever, daemon=True).start()
        self.stack.callback(self.peer.server_close)
        self.stack.callback(self.peer.shutdown)
        peer = f"http://{self.host}:{self.peer.server_port}"
        # Pass only the local fixture config, overriding all storage/model origins from .env.
        self.env = {
            "PATH": os.environ["PATH"], "HOME": os.environ["HOME"], "PYTHONUNBUFFERED": "1", "HF_HUB_OFFLINE": "1",
            "RESEARCH_DATABASE_URL": dsn, "RESEARCH_QDRANT_URL": f"http://{qdrant}", "RESEARCH_REDIS_URL": redis_url,
            "RESEARCH_QDRANT_API_KEY": vector_key, "RESEARCH_QDRANT_COLLECTION": self.name,
            "RESEARCH_DATA_DIR": str(self.directory / "data"), "RESEARCH_BIND_HOST": self.host,
            "RESEARCH_EMBED_MODEL": "BAAI/bge-small-zh-v1.5", "RESEARCH_EMBED_MODEL_PATH": str(embedding),
            "RESEARCH_EMBED_CACHE_DIR": str(self.directory / "models"), "RESEARCH_RETRIEVAL_THREADS": "2",
            "RESEARCH_RERANK_ENABLED": "true", "RESEARCH_RERANK_MODEL": "Xenova/ms-marco-MiniLM-L-6-v2",
            "RESEARCH_RERANK_MODEL_PATH": str(reranker), "RESEARCH_RERANK_DEPTH": "12",
            "RESEARCH_VECTOR_SCORE_THRESHOLD": "none", "RESEARCH_PG_POOL_SIZE": "8",
            "RESEARCH_RATE_AUTH": "1000", "RESEARCH_RATE_QUESTION": "4", "RESEARCH_USER_SLOW_QUOTA": "2",
            "CPA_BASE_URL": peer, "DEEPSEEK_BASE_URL": peer, "CPA_API_KEY": model_key, "DEEPSEEK_API_KEY": model_key,
            "RESEARCH_MODEL_PROVIDER": "cpa", "RESEARCH_MODEL": "gpt-6-luna", "RESEARCH_RUNNER": "langgraph",
        }
        self.stack.enter_context(patch.dict(os.environ, self.env))
        self.library = Library.from_env(ROOT)
        self.stack.callback(self.library.cache.client.close)
        self.stack.callback(self.library._vectors.client.close)
        self.corpus = self.library.ensure_demo_knowledge_base().id
        for i in range(8):
            content = f"第 {i+1} 批检验记录。电池 battery 运行时长为 12 小时。密封环破损，整批隔离，更换密封件后须通过保压复验。"
            doc, _ = self.library.register_upload(self.corpus, f"record-{i}.txt", io.BytesIO(content.encode()))
            assert self.library.ingest(doc.id).chunk_count == 1
        self.api, self.api_process = self.launch("api", [])

    def launch(self, role, flags, mixed=False):
        address = port(self.host)
        base = f"http://{self.host}:{address}"
        log = self.stack.enter_context((self.directory / f"{role}-{address}.log").open("w"))
        args = [sys.executable, str(Path(__file__).resolve()), role, "--port", str(address), *flags]
        process = subprocess.Popen(args, cwd=ROOT, env={**self.env, "LOAD_MIXED": str(int(mixed))},
                                   stdout=log, stderr=log)
        self.stack.callback(stop, process)

        def healthy():
            if process.poll() is not None:
                raise RuntimeError(f"{role} exited with status {process.returncode}")
            try:
                return self.http.get(base + "/health").is_success
            except httpx.HTTPError:
                return False

        until(healthy)
        return base, process

    def launch_worker(self, fast, slow, *, mixed=False):
        worker = self.launch("worker", ["--fast-workers", str(fast), "--slow-workers", str(slow),
                                        "--ingest-workers", "0"], mixed)
        self.workers.append(worker)
        return worker

    def stop_workers(self):
        for _, process in self.workers:
            stop(process)
        self.workers.clear()

    def tenant(self, label):
        http = self.stack.enter_context(httpx.Client(base_url=self.api, trust_env=False, timeout=180))
        password = secrets.token_hex(20)
        user = http.post("/api/auth/register", json={"username": label, "password": password}).raise_for_status().json()
        conv = http.post("/api/conversations", json={"knowledge_base_id": self.corpus}).raise_for_status().json()["id"]
        self.secrets.extend((password, http.cookies["research_session"]))
        return User(http, label, password, self.corpus, conv, user["user"]["id"])

    def ask(self, user, question=QA, mode="rag", headers=None):
        return user.http.post("/api/questions", headers=headers, json={
            "conversation_id": user.conv, "question": question, "document_ids": [], "mode": mode,
        })


@contextmanager
def cluster():
    config = {**dotenv_values(ROOT / ".env"), **os.environ}
    runtime = ROOT / "runtime"
    embedding = Path(config.get("RESEARCH_EMBED_MODEL_PATH") or runtime / "fastembed-cache/fast-bge-small-zh-v1.5")
    reranker = Path(config.get("RESEARCH_RERANK_MODEL_PATH") or runtime / "retrieval-models/reranker")
    embedding = (ROOT / embedding.expanduser()).resolve()
    reranker = (ROOT / reranker.expanduser()).resolve()
    if not (embedding / "model_optimized.onnx").is_file() or not (reranker / "onnx/model.onnx").is_file():
        raise SystemExit("Set local RESEARCH_EMBED_MODEL_PATH and RESEARCH_RERANK_MODEL_PATH in .env.")
    with ExitStack() as stack:
        directory = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="ra-stage3-load-")))
        h = Harness(stack, directory)
        h.setup(embedding, reranker)
        yield h


def serve():
    from apps.api import stage1
    from research_core import web_provider

    # Only these disposable processes redirect the production web adapter.
    web_provider.PROVIDER_URL = os.environ["CPA_BASE_URL"]
    if os.environ["LOAD_MIXED"] == "1":
        original = stage1.create_stage1_app

        def mixed(*args, slots, **kwargs):
            # Existing claim("answer") implements FIFO across both answer modes.
            return original(*args, slots={"answer": slots["fast"] + slots["slow"]}, **kwargs)

        stage1.create_stage1_app = mixed
    return stage1.main(sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(serve())
