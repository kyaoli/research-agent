"""Exercise actual process death, cancellation and restart without model calls.

Uses an isolated data directory and Qdrant collection. Never stop the main app.
Run with the project's virtualenv after Qdrant and local parser models are ready.
"""

import argparse
import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

import httpx
import psycopg
from dotenv import dotenv_values
from qdrant_client import QdrantClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.workbench_eval import isolated_postgres


def until(function, timeout=120):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = function()
        if value:
            return value
        time.sleep(.1)
    raise RuntimeError("Lifecycle check exceeded its deadline")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=18115)
    args = parser.parse_args()
    config = {key: value for key, value in dotenv_values(ROOT / ".env").items() if value is not None}
    config.update(os.environ)
    host = subprocess.check_output(["tailscale", "ip", "-4"], text=True).strip()
    with socket.socket() as probe:
        probe.bind((host, args.port))
    identity = uuid4().hex
    output = ROOT / "artifacts/stage1" / f"lifecycle-{identity}"
    output.mkdir(parents=True)
    collection = f"research_lifecycle_{identity}"
    env = {**config, "RESEARCH_BIND_HOST": host, "RESEARCH_APP_PORT": str(args.port),
           "RESEARCH_LEASE_SECONDS": "3", "RESEARCH_HEARTBEAT_SECONDS": "0.5",
           "RESEARCH_DATA_DIR": str(output / "data"), "RESEARCH_QDRANT_COLLECTION": collection}
    result = {"data_directory": str(output / "data"), "checks": {}}
    server = None
    with isolated_postgres(config.get("RESEARCH_TEST_DATABASE_URL")) as database_url, \
            httpx.Client(base_url=f"http://{host}:{args.port}", timeout=10, trust_env=False) as client, \
            (output / "server.log").open("w") as log:
        env["RESEARCH_DATABASE_URL"] = database_url

        def call(method, path, **kwargs):
            response = client.request(method, path, **kwargs)
            response.raise_for_status()
            return response.json()

        def healthy():
            try:
                return client.get("/health").status_code == 200
            except httpx.HTTPError:
                return False

        def start():
            process = subprocess.Popen([sys.executable, "-m", "apps.api.stage1"],
                cwd=ROOT, env=env, stdout=log, stderr=log)
            try:
                until(healthy, 30)
            except BaseException:
                process.kill()
                process.wait(timeout=10)
                raise
            return process

        def documents():
            return call("GET", "/api/documents", params={"knowledge_base_id": kb["id"]})["items"]

        def document(doc_id):
            return next(item for item in documents() if item["id"] == doc_id)

        def upload(name):
            with (ROOT / "tests/fixtures/stage1/documents" / name).open("rb") as stream:
                return call("POST", "/api/documents", data={"knowledge_base_id": kb["id"]},
                    files={"file": (name, stream)})

        def terminal(task_id):
            task = call("GET", f"/api/tasks/{task_id}")
            return task if task["status"] not in {"queued", "running"} else None

        try:
            server = start()
            call("POST", "/api/auth/register", json={"username": "lifecycle-test", "password": secrets.token_urlsafe(32)})
            kb = call("POST", "/api/knowledge-bases", json={"name": "隔离故障验收"})
            first = upload("battery-a.pdf")
            doc_id, task_id = first["document"]["id"], first["task_id"]
            until(lambda: document(doc_id)["status"] == "processing")
            children_path = Path(f"/proc/{server.pid}/task/{server.pid}/children")
            child_pids = children_path.read_text().split()
            assert child_pids, "Expected a real parser child process"
            server.kill()
            server.wait(timeout=10)

            def children_stopped():
                for pid in child_pids:
                    status = Path(f"/proc/{pid}/stat")
                    if status.exists() and status.read_text().split()[2] not in {"Z", "X"}:
                        return False
                return True

            until(children_stopped, 10)
            result["checks"]["hard_kill_stops_parser_child"] = True
            server = start()
            assert until(lambda: terminal(task_id))["status"] == "interrupted"
            assert document(doc_id)["status"] == "interrupted"
            result["checks"]["restart_marks_unfinished_task_and_document_interrupted"] = True
            retry = call("POST", f"/api/tasks/{task_id}/retry")
            assert retry["id"] != task_id
            assert until(lambda: terminal(retry["id"]))["status"] == "succeeded"
            assert document(doc_id)["status"] == "ready"
            result["checks"]["explicit_retry_publishes_document"] = True
            duplicate = upload("battery-a.pdf")
            assert duplicate["duplicate"] and duplicate["document"]["id"] == doc_id
            assert len(documents()) == 1
            result["checks"]["duplicate_upload_reuses_document"] = True

            cancelled = upload("battery-b-scan.pdf")
            until(lambda: document(cancelled["document"]["id"])["status"] == "processing")
            call("POST", f"/api/tasks/{cancelled['task_id']}/cancel")
            assert until(lambda: terminal(cancelled["task_id"]))["status"] == "cancelled"
            stopped = document(cancelled["document"]["id"])
            assert stopped["status"] == "cancelled" and stopped["chunk_count"] == 0
            result["checks"]["running_cancel_stops_unpublished_ingest"] = True

            events_url = f"/api/tasks/{retry['id']}/events"
            def events(response):
                response.raise_for_status()
                return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
            full = events(client.get(events_url))
            resumed = events(client.get(events_url, headers={"Last-Event-ID": str(full[0]["seq"])}))
            assert resumed == full[1:]
            result["checks"]["sse_last_event_id_replays_only_later_events"] = True
            call("DELETE", f"/api/documents/{doc_id}")
            assert client.get(f"/api/documents/{doc_id}/file").status_code == 404
            assert not any(item["id"] == doc_id for item in documents())
            result["checks"]["deleted_original_unavailable"] = True
            with psycopg.connect(database_url) as database:
                result["model_requests"] = database.execute(
                    "SELECT COUNT(*) FROM run_events WHERE type = 'model.started'"
                ).fetchone()[0]
            assert result["model_requests"] == 0
            result["status"] = "passed"
        finally:
            if server is not None and server.poll() is None:
                server.send_signal(signal.SIGTERM)
                try:
                    server.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait(timeout=10)
            qdrant = QdrantClient(url=config["RESEARCH_QDRANT_URL"],
                api_key=config.get("RESEARCH_QDRANT_API_KEY"), check_compatibility=False)
            if qdrant.collection_exists(collection):
                qdrant.delete_collection(collection)
            result["isolated_collection_removed"] = not qdrant.collection_exists(collection)
            (output / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
            print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
