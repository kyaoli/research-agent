"""Run the complete Chromium suite on temporary workbench data with local model/web responses.

Requires npm dependencies, Playwright Chromium, local embedding/OCR weights and
RESEARCH_TEST_{DATABASE,REDIS,QDRANT}_URL (plus RESEARCH_TEST_QDRANT_API_KEY if required).
"""

import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
from contextlib import ExitStack, closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

import httpx
from dotenv import dotenv_values
from qdrant_client import QdrantClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from apps.api.__main__ import tailscale_host
from research_core.research import REPORT_SECTIONS
from research_core.shared_cache import redis_client
from scripts.verify_stage2_cluster import port, stop, until
from scripts.workbench_eval import isolated_postgres


WEB_URL = "https://example.org/disposition"
WORD_QUESTION = "环境舱试验时设置的温度是多少？"
NO_EVIDENCE = "What is the solar array manufacturer's warranty period?"


def tool_delta(name, arguments):
    return {"tool_calls": [{"id": "call_" + name, "index": 0, "type": "function",
                            "function": {"name": name, "arguments": json.dumps(arguments)}}]}


def model_delta(messages):
    """Only answer with labels actually returned by the parser/tool bridge."""
    question = next(msg["content"] for msg in messages if msg["role"] == "user")
    if question.startswith("{"):
        request = json.loads(question)
        pattern = "23\\s*摄氏度" if request["question"] == WORD_QUESTION else "12\\s*小时"
        if request["question"] != NO_EVIDENCE:
            for row in request["evidence"]:
                if match := re.search(pattern, row["text"]):
                    return {"content": f"{match.group()}。[{row['label']}]"}
        return {"content": "INSUFFICIENT_EVIDENCE"}

    mixed, partial = WEB_URL in question, "S-8" in question
    observations = [json.loads(msg["content"]) for msg in messages if msg["role"] == "tool"]
    evidence = [row for obs in observations for row in obs["evidence"]]
    if not observations:
        query = "额定供电 直流 连续运行时长" if partial else "整批隔离 密封环破损 更换密封件 保压复验"
        return tool_delta("search_documents", {"query": query, "limit": 8})
    label = next(row["label"] for row in evidence if ("直流" if partial else "整批隔离") in row["text"])
    if mixed:
        if len(observations) == 1:
            return tool_delta("fetch_web_source", {"url": WEB_URL})
        web = next(row["label"] for row in evidence if row["source_kind"] == "web")
        return {"content": f"复检发现密封环破损，需更换密封件并通过保压复验。[{label}][{web}]"}

    findings = ([("供电规格", "额定供电为直流。"), ("运行时长", "未测。")] if partial else
                [("最终处置", "密封环破损，整批隔离。"), ("解除条件", "更换密封件并通过保压复验。")])
    if len(observations) == 1:
        entries = [dict(subquestion=q, finding=f, citations=[label]) for q, f in findings]
        if partial:
            entries[-1]["gap"] = "尚无连续运行测试。"
        return tool_delta("update_research_notes", {"entries": entries})
    paragraphs = [
        "核对允许范围内的资料。", "\n".join(f"- {q}：{f} [{label}]" for q, f in findings),
        f"{findings[0][1]} [{label}]", "结论限于所选记录。", f"{findings[-1][1]} [{label}]",
    ]
    sections = "\n\n".join(f"## {h}\n\n{p}" for h, p in zip(REPORT_SECTIONS[:-1], paragraphs, strict=True))
    return {"content": f"COMPLETION: {'partial' if partial else 'complete'}\n# 核对报告\n\n{sections}"}


class BrowserPeer(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.headers.get("Authorization") != "Bearer " + self.server.token:
            self.send_error(401)
            return
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/v1/tools/fetch" and request.get("url") == WEB_URL:
            media_type = "application/json"
            payload = json.dumps({"title": "复核记录", "content": "复检记录显示密封环破损，需要更换密封件后通过保压复验。"})
        elif self.path == "/chat/completions":
            media_type = "text/event-stream"
            delta = model_delta(request["messages"])
            frame = {"choices": [{"delta": delta, "finish_reason": "tool_calls" if "tool_calls" in delta else "stop"}]}
            payload = f"data: {json.dumps(frame)}\n\ndata: [DONE]\n\n"
        else:
            self.send_error(404)
            return
        encoded = payload.encode()
        self.send_response(200)
        self.send_header("Content-Type", media_type)
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


def seed(work, client, host):
    def post(path, **kwargs):
        return client.post("/api/" + path, **kwargs).raise_for_status().json()

    def wait(task_id):
        def done():
            task = client.get("/api/tasks/" + task_id).raise_for_status().json()
            if task["status"] in {"failed", "interrupted", "cancelled"}:
                raise RuntimeError(task["error"])
            return task if task["status"] == "succeeded" else None
        return until(done, timeout=120)

    post("auth/register", json={"username": "browser-seed", "password": secrets.token_hex(16)})
    session = work / "session.json"
    session.write_text(json.dumps({"cookies": [{
        "name": "research_session", "value": client.cookies["research_session"], "domain": host,
        "path": "/", "httpOnly": True, "secure": False, "sameSite": "Strict", "expires": -1,
    }], "origins": []}))
    word_name, research_name = "Synthetic Word evaluation", "Synthetic research evaluation"
    word_kb = post("knowledge-bases", json={"name": word_name})["id"]
    research_kb = post("knowledge-bases", json={"name": research_name})["id"]
    fixtures = ROOT / "tests/fixtures"
    doc_ids = {}
    for filename in ["stage1/documents/chamber.docx", "stage2b/link-index.md", "stage2b/link-resolution.md", "stage2b/sparse.md"]:
        path = fixtures / filename
        with path.open("rb") as file:
            uploaded = post("documents", data={"knowledge_base_id": word_kb if path.suffix == ".docx" else research_kb}, files={"file": (path.name, file)})
        wait(uploaded["task_id"])
        doc_ids[path.name] = uploaded["document"]["id"]

    def ask(chat, question, documents, mode="rag"):
        receipt = post("questions", json={"conversation_id": chat, "question": question, "mode": mode,
                       "document_ids": [doc_ids[doc] for doc in documents], "allow_web": mode == "agent"})
        return wait(receipt["task_id"])

    def conversation(kb):
        return post("conversations", json={"knowledge_base_id": kb})["id"]

    # Keep Word and insufficient answers together for the saved conversation picker.
    word_chat = conversation(word_kb)
    for question in (WORD_QUESTION, NO_EVIDENCE):
        ask(word_chat, question, ["chamber.docx"])

    # Use a distinct library for historical Word and mixed-source queries. The
    # web client selects a library's most recent conversation by default.
    gold = json.loads((fixtures / "stage2b/gold.json").read_text())
    records = {}
    for row in (case for case in gold["questions"] if case["id"] in ("b04", "b05")):
        chat = conversation(research_kb)
        task = ask(chat, row["question"], row["document_keys"], "research")
        assert task["result"]["report"]["completion"] == ("complete" if row["id"] == "b04" else "partial")
        records[row["id"] + ":research"] = {"attempts": [{"task_id": task["id"], "conversation_id": chat}]}
    mixed = ask(conversation(research_kb), f"结合本地记录和 {WEB_URL} 核对本批次处置。", ["link-resolution.md"], "agent")
    assert {cite["source_kind"] for cite in mixed["result"]["citations"]} == {"web", "document"}
    archive = work / "artifacts/stage2b/answers.json"
    archive.parent.mkdir()
    archive.write_text(json.dumps({"knowledge_bases": {"local": research_kb}, "cases": records}))
    return {"RESEARCH_TEST_STORAGE_STATE": str(session), "STAGE1_EVALUATION_BASE": word_name,
            "STAGE2A_EVALUATION_BASE": research_name, "STAGE3_TASK_ID": records["b04:research"]["attempts"][0]["task_id"]}


def run():
    config = {**{k: v for k, v in dotenv_values(ROOT / ".env").items() if v is not None}, **os.environ}
    host = tailscale_host()
    vector_url = config["RESEARCH_TEST_QDRANT_URL"]
    redis_url = config["RESEARCH_TEST_REDIS_URL"]
    with ExitStack() as stack:
        work = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="workbench-browser-")))
        web = work / "apps/web"
        shutil.copytree(ROOT / "apps/web", web, ignore=shutil.ignore_patterns("node_modules", "dist"))
        (web / "node_modules").symlink_to(ROOT / "apps/web/node_modules", target_is_directory=True)
        (work / "tests").symlink_to(ROOT / "tests", target_is_directory=True)
        bundle = work / "artifacts/stage3/web-dist"
        subprocess.run(["npm", "--prefix", str(web), "run", "build", "--", "--outDir", str(bundle)], check=True)
        dsn = stack.enter_context(isolated_postgres(config.get("RESEARCH_TEST_DATABASE_URL")))
        peer = ThreadingHTTPServer((host, 0), BrowserPeer)
        peer.token = secrets.token_hex(24)
        threading.Thread(target=peer.serve_forever, daemon=True).start()
        stack.callback(peer.server_close)
        stack.callback(peer.shutdown)
        collection = "browser_" + uuid4().hex
        vector_key = config.get("RESEARCH_TEST_QDRANT_API_KEY", "")
        qdrant = QdrantClient(url=vector_url, api_key=vector_key or None, trust_env=False, check_compatibility=False)
        stack.callback(qdrant.close)
        def cleanup_vectors():
            if qdrant.collection_exists(collection):
                qdrant.delete_collection(collection)
        stack.callback(cleanup_vectors)

        def cleanup_redis():
            catalog = work / "data/metadata.sqlite"
            if catalog.is_file():
                with closing(sqlite3.connect(catalog)) as db, redis_client(redis_url) as cache:
                    namespace = db.execute("SELECT namespace FROM core_library").fetchone()[0]
                    keys = list(cache.scan_iter(match=f"ra:v2:*:{namespace}:*"))
                    if keys:
                        cache.delete(*keys)
        stack.callback(cleanup_redis)
        address = port(host)
        origin = f"http://{host}:{address}"
        env = {**config, "RESEARCH_DATA_DIR": str(work / "data"), "RESEARCH_DATABASE_URL": dsn,
               "RESEARCH_QDRANT_URL": vector_url, "RESEARCH_QDRANT_API_KEY": vector_key,
               "RESEARCH_QDRANT_COLLECTION": collection, "RESEARCH_REDIS_URL": redis_url,
               "RESEARCH_WEB_DIST": str(bundle), "RESEARCH_BIND_HOST": host, "RESEARCH_RUNNER": "langgraph",
               "RESEARCH_MODEL_PROVIDER": "cpa", "RESEARCH_MODEL": "gpt-6-luna", "HF_HUB_OFFLINE": "1",
               "CPA_BASE_URL": f"http://{host}:{peer.server_port}", "CPA_API_KEY": peer.token, "DEEPSEEK_API_KEY": peer.token}
        for role, flags in [("api", ["--port", str(address)]), ("worker", [])]:
            process = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), role, *flags], env=env, cwd=ROOT)
            stack.callback(stop, process)
        client = stack.enter_context(httpx.Client(base_url=origin, timeout=15, trust_env=False))
        def healthy():
            try:
                return client.get("/health").is_success
            except httpx.HTTPError:
                return False
        until(healthy)
        browser_env = {k: v for k, v in os.environ.items() if not k.startswith(("STAGE", "RESEARCH_"))}
        browser = {**browser_env, **seed(work, client, host), "STAGE3_FIXTURES": "1", "STAGE1_BROWSER_CHANNEL": "chromium",
                   **dict.fromkeys(("STAGE1_URL", "STAGE2A_URL", "STAGE2B_URL", "STAGE3_URL", "PHASE1_BROWSER_URL"), origin)}
        subprocess.run(["npm", "--prefix", str(web), "run", "test:browser", "--", "--reporter=line"], env=browser, check=True)


if __name__ == "__main__":
    if len(sys.argv) > 1:
        # The real provider adapter still validates scopes and parses responses.
        # Redirect its fixed production origin only inside the disposable peer processes.
        from research_core import web_provider
        from apps.api.stage1 import main

        web_provider.PROVIDER_URL = os.environ["CPA_BASE_URL"]
        raise SystemExit(main(sys.argv[1:]))
    run()
