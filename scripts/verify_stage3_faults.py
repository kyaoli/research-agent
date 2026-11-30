"""Hard-kill a disposable Stage 3 worker at persisted boundaries.

This harness uses actual subprocesses and PostgreSQL transactions. Its provider and
model runner are controlled fixtures. It uses no LLM or external vector service.
"""

import argparse
import hashlib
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
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.workbench_eval import isolated_postgres


PEER = "tests.fixtures.stage3_fault_peer"
FIRST = "https://example.com/battery/first"
PENDING = "https://example.com/battery/pending"
TERMINAL = {"succeeded", "cancelled", "failed", "interrupted"}


def until(condition, description, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if value := condition():
            return value
        time.sleep(.1)
    raise RuntimeError(f"Timed out waiting for {description}")


def active_process(pid):
    stat = Path(f"/proc/{pid}/stat")
    try:
        return stat.read_text().rpartition(") ")[2].split()[0] not in ("Z", "X")
    except (FileNotFoundError, ProcessLookupError):
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=18123)
    args = parser.parse_args()
    host = subprocess.check_output(["tailscale", "ip", "-4"], text=True).strip()
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind((host, args.port))

    output = ROOT / "artifacts/stage3" / f"faults-{uuid4().hex}"
    data = output / "data"
    data.mkdir(parents=True)
    results = {"data_directory": str(data), "port": args.port, "checks": {}, "status": "failed"}
    peer = None

    settings = {**dotenv_values(ROOT / ".env"), **os.environ}
    with isolated_postgres(settings.get("RESEARCH_TEST_DATABASE_URL")) as database_url, \
         httpx.Client(base_url=f"http://{host}:{args.port}", timeout=5, trust_env=False) as client, \
         (output / "peer.log").open("w", encoding="utf-8") as log:

        def call(method, path, **kwargs):
            response = client.request(method, path, **kwargs)
            response.raise_for_status()
            return response.json()

        def healthy():
            assert peer.poll() is None, f"Peer exited. Read {output / 'peer.log'}"
            try:
                return client.get("/health").status_code == 200
            except httpx.HTTPError:
                return False

        def start(phase):
            nonlocal peer
            assert peer is None
            env = {**os.environ, "RESEARCH_DATABASE_URL": database_url, "STAGE3_FAULT_DATA": str(data),
                   "STAGE3_FAULT_PHASE": phase, "RESEARCH_LEASE_SECONDS": "3", "RESEARCH_HEARTBEAT_SECONDS": "0.5"}
            peer = subprocess.Popen([sys.executable, "-m", PEER, "server", host, str(args.port)],
                                    cwd=ROOT, env=env, stdout=log, stderr=log)
            until(healthy, f"{phase} peer startup")

        def stop(hard=True):
            nonlocal peer
            peer.send_signal(signal.SIGKILL if hard else signal.SIGTERM)
            code = peer.wait(timeout=15)
            if hard:
                assert code == -signal.SIGKILL
            peer = None

        def waiting(phase):
            marker = data / (phase + ".ready")
            return until(lambda: int(marker.read_text() or 0) if marker.exists() else None, phase)

        def task(task_id, suffix=""):
            return call("GET", f"/api/tasks/{task_id}{suffix}")

        def terminal(task_id):
            value = task(task_id)
            return value if value["status"] in TERMINAL else None

        def resume(task_id):
            result = call("POST", f"/api/tasks/{task_id}/resume")
            assert result["retry_of"] == result["resume_of"] == task_id
            assert result["id"] != task_id
            return result["id"]

        def assert_interrupted(task_id):
            value = until(lambda: terminal(task_id), "expired worker lease")
            assert value["status"] == "interrupted" and value["result"] is None, value["status"]

        try:
            start("parse")
            call("POST", "/api/auth/register", json={"username": "fault-test", "password": secrets.token_urlsafe(32)})
            kb = call("POST", "/api/knowledge-bases", json={"name": "Stage 3 isolated fault sweep"})
            upload = call("POST", "/api/documents", data={"knowledge_base_id": kb["id"]},
                          files={"file": ("battery.txt", b"Battery lasted 12 hours.", "text/plain")})
            parse_id = upload["task_id"]
            parser_pid = waiting("parse")
            assert parser_pid != peer.pid and active_process(parser_pid)
            assert task(parse_id)["status"] == "running"
            stop()
            until(lambda: not active_process(parser_pid), "parent-death signal to parser child")

            start("fetch")
            assert_interrupted(parse_id)
            [document] = call("GET", "/api/documents", params={"knowledge_base_id": kb["id"]})["items"]
            assert document["status"] == "interrupted"
            retry = call("POST", f"/api/tasks/{parse_id}/retry")
            assert retry["retry_of"] == parse_id and retry["id"] != parse_id
            assert until(lambda: terminal(retry["id"]), "retry ingest")["status"] == "succeeded"
            results["checks"]["parser_kill_recovered_by_new_attempt"] = {"initial": parse_id, "retry": retry["id"]}

            conversation = call("POST", "/api/conversations", json={"knowledge_base_id": kb["id"]})["id"]
            key = uuid4().hex
            submission = {
                "conversation_id": conversation, "question": f"Compare {FIRST} and {PENDING}",
                "document_ids": [], "mode": "research", "allow_web": True,
            }
            receipt = call("POST", "/api/questions", headers={"Idempotency-Key": key}, json=submission)
            root = receipt["task_id"]
            assert waiting("fetch") == peer.pid
            [evidence] = task(root, "/research")["evidence"]
            assert task(root, "/research")["version"] == 1
            stop()

            start("model")
            assert_interrupted(root)
            assert call("GET", "/api/questions/receipt", headers={"Idempotency-Key": key},
                        params={"conversation_id": conversation}) == receipt
            assert call("POST", "/api/questions", headers={"Idempotency-Key": key}, json=submission) == receipt
            checkpoint = task(root, "/resume")
            assert checkpoint["eligible"] and checkpoint["checkpoint"]["stage"] == "notes_saved"
            assert task(root, "/research")["evidence"] == [evidence]
            model = resume(root)
            model_pid = waiting("model")
            assert model_pid != peer.pid and active_process(model_pid)
            until(lambda: any(event["type"] == "model.started" for event in task(model, "/trace")["items"]),
                  "persisted model start")
            assert not any(event["type"] == "model.completed" for event in task(model, "/trace")["items"])
            stop()
            until(lambda: not active_process(model_pid), "parent-death signal to model child")

            start("report-before")
            assert_interrupted(model)
            assert task(model, "/resume")["eligible"]
            usage = task(model, "/usage")
            assert usage["estimate"]["amount"] is None and len(usage["calls"]) == 1
            before = resume(model)
            assert waiting("report-before") == peer.pid
            assert task(before)["stage"] == "publishing" and not task(before)["result"]
            assert not any(m["role"] == "assistant" for m in call("GET", f"/api/conversations/{conversation}")["messages"])
            stop()

            start("report-after")
            assert_interrupted(before)
            assert not any(m["role"] == "assistant" for m in call("GET", f"/api/conversations/{conversation}")["messages"])
            after = resume(before)
            assert waiting("report-after") == peer.pid
            snapshot = task(after)
            assert snapshot["status"] == "succeeded"
            assert snapshot["result"]["report"]["citations"][0]["evidence_id"] == evidence["evidence_id"]
            results["checks"].update({
                "fetch_kill_kept_previous_note_and_source": {"initial": root, "resume": model},
                "model_kill_kept_start_and_unknown_estimate": {"initial": model, "resume": before},
                "report_kill_rolled_back_uncommitted_result": {"initial": before, "resume": after},
            })
            stop()

            start("stable")
            assert task(after) == snapshot
            messages = call("GET", f"/api/conversations/{conversation}")["messages"]
            assert [m["task_id"] for m in messages if m["role"] == "assistant"] == [after]
            history = task(after, "/history")["attempts"]
            assert [item["id"] for item in history] == [root, model, before, after]
            assert [item["status"] for item in history] == ["interrupted"] * 3 + ["succeeded"]
            trace = task(after, "/trace")["items"]
            assert [event["type"] for event in trace].count("completed") == 1
            pdf = client.get(f"/api/tasks/{after}/report.pdf")
            pdf.raise_for_status()
            assert pdf.content.startswith(b"%PDF")
            results["checks"]["report_kill_after_commit_recovered_one_publication"] = {
                "task": after, "trace_events": len(trace), "sha256_pdf": hashlib.sha256(pdf.content).hexdigest(),
            }
            provider_calls = [json.loads(line) for line in (data / "provider-calls.jsonl").read_text().splitlines()]
            assert provider_calls == [{"phase": "fetch", "url": url} for url in (FIRST, PENDING)]
            results["checks"]["resume_reused_source_without_upstream_call"] = {"total_provider_requests": len(provider_calls)}
            results["status"] = "passed"
        finally:
            if peer is not None and peer.poll() is None:
                try:
                    stop(hard=False)
                except subprocess.TimeoutExpired:
                    stop()
            (output / "result.json").write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n")
            print(output / "result.json")


if __name__ == "__main__":
    main()
