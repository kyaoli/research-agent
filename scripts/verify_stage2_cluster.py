"""Run the production API/worker CLIs against a disposable PG schema and Redis 7.

Set RESEARCH_TEST_DATABASE_URL and RESEARCH_TEST_QDRANT_URL for isolated services.
Only the Redis container created here is stopped/restarted. The model is a local
streaming HTTP fixture. Documents, embeddings, runner, queues and SSE are real.
"""

import asyncio
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

import httpx
import psycopg
from dotenv import dotenv_values
from qdrant_client import QdrantClient
from redis import Redis
from redis.exceptions import ConnectionError as RedisUnavailable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from apps.api.__main__ import tailscale_host
from apps.api.task_store import TaskStore
from research_core import DeepSeekWebProvider, WebResearch, WebScope
from research_core.shared_cache import SharedCache
from scripts.workbench_eval import isolated_postgres


def until(check, *, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := check():
            return result
        time.sleep(.05)
    raise RuntimeError(f"Timed out at {check.__code__.co_filename}:{check.__code__.co_firstlineno}")


def port(host):
    with socket.socket() as probe:
        probe.bind((host, 0))
        return probe.getsockname()[1]


class ModelPeer(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if "hold-the-model" in json.dumps(payload):
            self.server.holding.set()
            self.server.release.wait(90)
        chunk = {"choices": [{"index": 0, "delta": {"content": "Battery life is 12 hours [E1]."},
                               "finish_reason": "stop"}]}
        frame = f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(frame)))
            self.end_headers()
            self.wfile.write(frame)
        except (BrokenPipeError, ConnectionResetError):
            pass


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=12)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def run():
    host = tailscale_host()
    config = {**{k: v for k, v in dotenv_values(ROOT / ".env").items() if v is not None}, **os.environ}
    if not config.get("RESEARCH_TEST_QDRANT_URL"):
        raise ValueError("Set RESEARCH_TEST_QDRANT_URL to a disposable Qdrant instance.")
    config["RESEARCH_QDRANT_URL"] = config["RESEARCH_TEST_QDRANT_URL"]
    config["RESEARCH_QDRANT_API_KEY"] = config.get("RESEARCH_TEST_QDRANT_API_KEY", "")
    name = "ra-stage2-" + uuid4().hex
    results = {}
    with ExitStack() as stack:
        directory = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="ra-cluster-")))
        dsn = stack.enter_context(isolated_postgres(config.get("RESEARCH_TEST_DATABASE_URL")))
        db = stack.enter_context(psycopg.connect(dsn, autocommit=True))
        results["postgres"] = db.execute("SHOW server_version").fetchone()[0]
        redis_port, password = port(host), secrets.token_hex(24)
        subprocess.run(["docker", "run", "-d", "--name", name, "-p", f"{host}:{redis_port}:6379",
                        "--tmpfs", "/data", "-e", "REDISCLI_AUTH", "redis:7.4", "sh", "-ec",
                        'exec redis-server --save "" --appendonly no --requirepass "$REDISCLI_AUTH"'],
                       env={**os.environ, "REDISCLI_AUTH": password}, stdout=subprocess.DEVNULL, check=True)
        stack.callback(subprocess.run, ["docker", "rm", "-fv", name], stdout=subprocess.DEVNULL, check=True)
        redis_url = f"redis://:{password}@{host}:{redis_port}/0"
        redis = stack.enter_context(Redis.from_url(redis_url))
        def redis_ready():
            try:
                return redis.ping()
            except RedisUnavailable:
                return False
        until(redis_ready)
        results["redis"] = redis.info("server")["redis_version"]
        qdrant = QdrantClient(url=config["RESEARCH_QDRANT_URL"], api_key=config.get("RESEARCH_QDRANT_API_KEY"),
                              check_compatibility=False)
        stack.callback(qdrant.close)
        def drop_collection():
            if qdrant.collection_exists(name):
                qdrant.delete_collection(name)
        stack.callback(drop_collection)

        model = ThreadingHTTPServer((host, 0), ModelPeer)
        model.holding = threading.Event()
        model.release = threading.Event()
        threading.Thread(target=model.serve_forever, daemon=True).start()
        stack.callback(model.server_close)
        stack.callback(model.shutdown)
        stack.callback(model.release.set)
        env = {**config, "RESEARCH_DATABASE_URL": dsn, "RESEARCH_DATA_DIR": str(directory),
               "RESEARCH_QDRANT_COLLECTION": name, "RESEARCH_REDIS_URL": redis_url, "RESEARCH_BIND_HOST": host,
               "RESEARCH_RATE_QUESTION": "4", "RESEARCH_USER_SLOW_QUOTA": "1",
               "RESEARCH_LEASE_SECONDS": "3", "RESEARCH_HEARTBEAT_SECONDS": ".5",
               "CPA_BASE_URL": f"http://{host}:{model.server_port}", "CPA_API_KEY": secrets.token_hex(16),
               "RESEARCH_MODEL_PROVIDER": "cpa", "RESEARCH_MODEL": "gpt-6-luna", "RESEARCH_RUNNER": "langgraph"}
        client = stack.enter_context(httpx.Client(trust_env=False, timeout=30))
        def launch(role, *flags):
            address = port(host)
            origin = f"http://{host}:{address}"
            log = stack.enter_context((directory / f"{role}-{address}.log").open("w+"))
            proc = subprocess.Popen([sys.executable, "-m", "apps.api.stage1", role, "--port", str(address), *flags],
                                    env=env, cwd=ROOT, stdout=log, stderr=log)
            stack.callback(stop, proc)
            def healthy():
                if proc.poll() is not None:
                    raise RuntimeError(f"{role} exited with code {proc.returncode}")
                try:
                    return client.get(origin + "/health").status_code == 200
                except httpx.HTTPError:
                    return False
            until(healthy)
            return origin, proc
        a, api1 = launch("api")
        b, api2 = launch("api")

        def tenant(label):
            http = stack.enter_context(httpx.Client(trust_env=False, timeout=30))
            response = http.post(a + "/api/auth/register", json={"username": label, "password": secrets.token_hex(16)})
            response.raise_for_status()
            kb = http.post(a + "/api/knowledge-bases", json={"name": label}).raise_for_status().json()["id"]
            conv = http.post(b + "/api/conversations", json={"knowledge_base_id": kb}).raise_for_status().json()["id"]
            return http, kb, conv

        def ask(who, origin=a, question="battery life", mode="rag"):
            http, _, conv = who
            return http.post(origin + "/api/questions",
                             json={"question": question, "mode": mode, "conversation_id": conv, "document_ids": []})

        def task(who, task_id):
            return who[0].get(b + "/api/tasks/" + task_id).raise_for_status().json()

        def terminal(who, task_id):
            def done():
                result = task(who, task_id)
                return result if result["status"] not in {"queued", "running"} else None
            return until(done)

        def events_response(response):
            response.raise_for_status()
            return [json.loads(line[6:]) for line in response.iter_lines() if line.startswith("data: ")]

        def sse_probe(who, before_cancel=None, silent_store=None):
            # Two public API processes + a queued slow task (no slow slot at this point).
            tid = ask(who, mode="agent").raise_for_status().json()["task_id"]
            path = "/api/tasks/" + tid
            http = who[0]
            with http.stream("GET", b + path + "/events") as first:
                first.raise_for_status()
                initial = next(json.loads(line[6:]) for line in first.iter_lines() if line.startswith("data: "))
            with http.stream("GET", b + path + "/events", headers={"Last-Event-ID": str(initial["seq"])}) as second:
                lines = second.iter_lines()
                assert next(lines) == ": connected"
                time.sleep(.32)
                if before_cancel:
                    before_cancel()
                started = time.monotonic()
                if silent_store is None:
                    http.post(a + path + "/cancel").raise_for_status()
                else:
                    # Commit without PUBLISH, as when a writer dies right after COMMIT.
                    silent_store.request_cancel(tid)
                remaining = [json.loads(line[6:]) for line in lines if line.startswith("data: ")]
                elapsed = round((time.monotonic() - started) * 1000)
            full = events_response(http.get(a + path + "/events"))
            assert [initial, *remaining] == full and full[-1]["type"] == "cancelled"
            seq = [e["seq"] for e in full]
            assert seq == list(range(1, len(full) + 1))
            assert events_response(http.get(b + path + "/events", params={"after": seq[-2]})) == full[-1:]
            assert not events_response(http.get(a + path + "/events", headers={"Last-Event-ID": str(seq[-1])}))
            return {"seq": seq, "cancel_to_eof_ms": elapsed}

        namespace = db.execute("SELECT namespace FROM application_library").fetchone()[0]
        web_calls = []
        def fetch_page(request):
            web_calls.append(request.url.path)
            return httpx.Response(200, json={"title": "Battery", "content": f"Provider response {len(web_calls)}"})
        web_cache = SharedCache(redis_url, namespace)
        stack.callback(web_cache.client.close)
        web = WebResearch(directory, DeepSeekWebProvider("fixture", transport=httpx.MockTransport(fetch_page)),
                          cache=web_cache)
        def fetch_web():
            url = "https://example.org/battery"
            page = asyncio.run(web.fetch(uuid4().hex, scope=WebScope(), owner_id="web-reader",
                                         url=url, explicit_urls=[url]))
            return page.evidence[0].text
        assert fetch_web() == fetch_web() and len(web_calls) == 1
        channel = "ra:v2:events:" + namespace
        until(lambda: redis.pubsub_numsub(channel)[0][1] == 2)
        sse_user = tenant("sse")
        results["healthy_sse"] = sse_probe(sse_user)
        assert results["healthy_sse"]["cancel_to_eof_ms"] < 2000

        silent_store = TaskStore.postgres(dsn)
        try:
            results["missed_publish_sse"] = sse_probe(sse_user, silent_store=silent_store)
        finally:
            silent_store.close()

        slow_url, slow = launch("worker", "--fast-workers", "0", "--ingest-workers", "0")
        _, fast = launch("worker", "--slow-workers", "0", "--ingest-workers", "0")
        _, ingest = launch("worker", "--slow-workers", "0", "--fast-workers", "0")
        assert client.get(slow_url + "/api/tasks").status_code == 404
        results["processes"] = {"api": [api1.pid, api2.pid], "slow": slow.pid, "fast": fast.pid, "ingest": ingest.pid}

        alice = tenant("alice")
        uploaded = alice[0].post(a + "/api/documents", data={"knowledge_base_id": alice[1]},
                                 files={"file": ("battery.txt", b"Battery life is 12 hours.", "text/plain")})
        assert terminal(alice, uploaded.raise_for_status().json()["task_id"])["status"] == "succeeded"
        research = ask(alice, question="hold-the-model battery", mode="research").raise_for_status().json()["task_id"]
        assert model.holding.wait(30), task(alice, research)["error"]
        def lease():
            return db.execute("SELECT leased_by,lease_expires_at FROM tasks WHERE id=%s", (research,)).fetchone()
        owner, initial_expiry = lease()
        assert owner.split(":")[0] == str(slow.pid)
        until(lambda: lease()[1] > initial_expiry)
        assert ask(alice, b, mode="research").status_code == 429

        def rag():
            started = time.monotonic()
            receipt = ask(alice).raise_for_status().json()["task_id"]
            path = "/api/tasks/" + receipt
            with alice[0].stream("GET", b + path + "/events") as response:
                events = events_response(response)
            assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
            assert events[-1]["type"] == "completed"
            results.setdefault("worker_sse_events", []).append(len(events))
            answer = task(alice, receipt)
            assert answer["status"] == "succeeded", answer.get("error")
            assert answer["result"]["citations"] and not answer["result"]["degraded"]
            return round((time.monotonic() - started) * 1000)

        results["fast_while_slow_ms"] = rag()
        assert task(alice, research)["status"] == "running"
        assert list(redis.scan_iter(match=f"ra:v2:cache:{namespace}:search:*"))
        results["lease_extension_ms"] = round((lease()[1] - initial_expiry).total_seconds() * 1000)
        started = time.monotonic()
        slow.kill()
        slow.wait(timeout=5)
        recovered = terminal(alice, research)
        assert recovered["status"] == "interrupted" and recovered["result"] is None
        err = recovered["error"]["code"]
        publications = db.execute("SELECT count(*) FROM messages WHERE task_id=%s AND role='assistant'", (research,)).fetchone()[0]
        terminal_events = db.execute("SELECT count(*) FROM run_events WHERE task_id=%s AND type='interrupted'", (research,)).fetchone()[0]
        assert (publications, terminal_events) == (0, 1)
        results["sigkill"] = {"recovery_ms": round((time.monotonic() - started) * 1000),
                              "error": err, "assistant_messages": publications, "terminal_events": terminal_events}
        model.release.set()

        noisy, quiet = tenant("noisy"), tenant("quiet")
        with ThreadPoolExecutor(max_workers=12) as pool:
            flood = list(pool.map(lambda i: ask(noisy, a if i % 2 else b), range(12)))
        counts = Counter(r.status_code for r in flood)
        assert counts == {202: 4, 429: 8} and all(int(r.headers["Retry-After"]) >= 1 for r in flood if r.status_code == 429)
        assert ask(quiet, b).status_code == 202
        results["flood"] = {"accepted": counts[202], "limited": counts[429], "other_user": 202}

        def stop_redis():
            subprocess.run(["docker", "stop", "-t", "1", name], stdout=subprocess.DEVNULL, check=True)
        results["redis_down_sse"] = sse_probe(sse_user, before_cancel=stop_redis)
        results["redis_down_rag_ms"] = rag()
        assert fetch_web() == "Provider response 2"
        offline = tenant("offline")
        statuses = [ask(offline).status_code for _ in range(5)]
        assert statuses == [202] * 4 + [429]
        results["redis_down_rate"] = statuses
        def restore_redis():
            subprocess.run(["docker", "start", name], stdout=subprocess.DEVNULL, check=True)
            until(redis_ready)
            until(lambda: redis.pubsub_numsub(channel)[0][1] == 2)
            time.sleep(1.05)
        results["redis_restored_sse"] = sse_probe(sse_user, before_cancel=restore_redis)
        results["redis_restored_rag_ms"] = rag()
        assert fetch_web() == fetch_web() == "Provider response 3"
        results["web_upstream_calls_per_phase"] = [1, 1, len(web_calls) - 2]
        assert list(redis.scan_iter(match=f"ra:v2:cache:{namespace}:search:*"))
        assert results["redis_restored_sse"]["cancel_to_eof_ms"] < 2000
        assert list(redis.scan_iter(match=f"ra:v2:rate:{namespace}:question:*"))
        assert all(p.poll() is None for p in (api1, api2, fast, ingest))
        return results


if __name__ == "__main__":
    print(json.dumps(run(), ensure_ascii=False, indent=2))
