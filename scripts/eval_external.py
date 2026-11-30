"""Run frozen external research questions through the normal workbench API.

Without --execute, preview the inputs or collect a previously submitted task using
GET only. Reuse the output directory and label to resume an interrupted run.
"""

import argparse
import fcntl
import json
import mimetypes
import re
import subprocess
import sys
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from eval_stage2b import LIMITS, ROOT, inspect_citation, now, request, save, trace_metrics, wait_task


SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}\Z")
SPLITS = ("diagnostic", "holdout")
PUBLIC_FIELDS = ("id", "track", "split", "question", "documents", "web_urls", "web_domains")


def file_hash(path):
    digest = sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def wire_question(case):
    question = case["question"]
    additional = [url for url in case["web_urls"] if url not in question]
    if additional:
        question += "\n\nSources:\n" + "\n".join(additional)
    if len(question) > 500:
        raise ValueError(f"{case['id']}: source question has {len(case['question'])} characters; "
                         f"submitted question would have {len(question)} (frozen comparison limit 500)")
    return question


def read_manifest(path):
    raw = path.read_bytes()
    data = json.loads(raw)
    if not isinstance(data, list) or not data:
        raise ValueError("Expected a nonempty JSON array of public tasks")
    cases, hashes = {}, {}
    for row in data:
        case = {key: row[key] for key in PUBLIC_FIELDS}
        identifier = case["id"]
        if not isinstance(identifier, str) or not SAFE_NAME.fullmatch(identifier) or identifier in cases or identifier == "run":
            raise ValueError(f"Invalid, reserved, or repeated case ID: {identifier!r}")
        if case["split"] not in SPLITS or not isinstance(case["track"], str) or not case["track"].strip():
            raise ValueError(f"{identifier}: missing track or unknown split")
        if not isinstance(case["question"], str) or not case["question"].strip():
            raise ValueError(f"{identifier}: missing original question")
        for key in ("documents", "web_urls", "web_domains"):
            values = case[key]
            if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
                raise ValueError(f"{identifier}: expected a list of strings for {key}")
        if len(case["documents"]) > 20 or len(case["web_domains"]) > 4:
            raise ValueError(f"{identifier}: source scope exceeds the workbench API limits")
        for url in case["web_urls"]:
            parts = urlsplit(url)
            if (parts.scheme not in {"https", "http"} or not parts.hostname or parts.username or parts.password
                    or not any(parts.hostname == host or parts.hostname.endswith("." + host) for host in case["web_domains"])):
                raise ValueError(f"{identifier}: source URL is outside the supplied domains: {url}")
        for name in case["documents"]:
            if name not in hashes:
                hashes[name] = file_hash(ROOT / name)
        cases[identifier] = case
    return cases, hashes, sha256(raw).hexdigest()


@contextmanager
def output_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def prepare_context(client, case, state, hashes, flush, token):
    if not state.get("knowledge_base_id"):
        name = f"External evaluation {case['id'][:38]} {token}"
        libraries = request(client, "GET", "/api/knowledge-bases")["items"]
        matches = [item for item in libraries if item["name"] == name]
        if len(matches) > 1:
            raise RuntimeError(f"Multiple knowledge bases match the case identity: {name}")
        kb = matches[0] if matches else request(client, "POST", "/api/knowledge-bases", json={"name": name})
        state["knowledge_base_id"] = kb["id"]
        flush()
    kb_id = state["knowledge_base_id"]
    for name in case["documents"]:
        if name not in state["documents"]:
            source = ROOT / name
            content = source.read_bytes()
            if sha256(content).hexdigest() != hashes[name]:
                raise RuntimeError(f"Source changed after preflight: {name}")
            upload = request(client, "POST", "/api/documents", data={"knowledge_base_id": kb_id},
                             files={"file": (source.name, content, mimetypes.guess_type(source.name)[0] or "application/octet-stream")})
            state["documents"][name] = {"id": upload["document"]["id"], "ingest_id": upload.get("task_id"),
                                        "status": upload["document"]["status"], "sha256": hashes[name]}
            flush()
        doc = state["documents"][name]
        if doc["status"] != "ready":
            if not doc["ingest_id"]:
                raise RuntimeError(f"No ingestion task for {name}")
            ingest = wait_task(client, doc["ingest_id"], timeout=900)
            doc["status"] = "ready" if ingest["status"] == "succeeded" else ingest["status"]
            doc["error"] = ingest.get("error")
            flush()
            if doc["status"] != "ready":
                raise RuntimeError(f"Ingestion {doc['ingest_id']} ended as {doc['status']} for {name}")
    expected = {doc["id"] for doc in state["documents"].values()}
    documents = request(client, "GET", "/api/documents", params={"knowledge_base_id": kb_id})["items"]
    if {doc["id"] for doc in documents} != expected or any(doc["status"] != "ready" for doc in documents):
        raise RuntimeError(f"Document membership or readiness differs from the frozen case: {case['id']}")
    if not state.get("conversation_id"):
        conversations = request(client, "GET", "/api/conversations", params={"knowledge_base_id": kb_id})["items"]
        if len(conversations) > 1:
            raise RuntimeError(f"Multiple conversations in isolated case library: {kb_id}")
        conversation = conversations[0] if conversations else request(client, "POST", "/api/conversations",
                                                                        json={"knowledge_base_id": kb_id})
        state["conversation_id"] = conversation["id"]
        flush()


def collect(client, state, task):
    endpoint = f"/api/tasks/{task['id']}"
    trace = request(client, "GET", endpoint + "/trace")["items"]
    work = request(client, "GET", endpoint + "/research")
    usage = request(client, "GET", endpoint + "/usage")
    _, _, delivered, metrics = trace_metrics(trace)
    result = task.get("result") or {}
    checks = [inspect_citation(client, citation, delivered, state["request"]) for citation in result.get("citations", [])]
    state.update(status=task["status"], error=task.get("error"), result=task.get("result"), report=result.get("report"),
                 task=task, trace=trace, research_work=work, usage=usage, citation_checks=checks,
                 metrics={**metrics, "elapsed_ms": usage.get("elapsed_ms")}, collected_at=now())


def evaluate_case(client, case, hashes, run, directory, execute, timeout):
    path = directory / (case["id"] + ".json")
    state = json.loads(path.read_bytes()) if path.exists() else None
    if state and state.get("collected_at"):
        return state["status"]
    if not execute and not state:
        return "not_submitted"
    if not state:
        identity = [run[key] for key in ("base_url", "run_label", "split", "dataset_sha256", "service_revision")]
        token = sha256(json.dumps([*identity, case['id']]).encode()).hexdigest()[:32]
        state = {"case": case, "idempotency_key": "external-" + token, "documents": {}, "status": "preparing",
                 "started_at": now(), "budget_limits": LIMITS["research"]}
    def flush():
        save(path, state)
    if execute:
        flush()
    try:
        if not state.get("request"):
            if not execute:
                return state["status"]
            prepare_context(client, case, state, hashes, flush, state["idempotency_key"].removeprefix("external-"))
            state["request"] = {"conversation_id": state["conversation_id"], "question": wire_question(case),
                                "document_ids": [state["documents"][name]["id"] for name in case["documents"]],
                                "mode": "research", "allow_web": bool(case["web_domains"]),
                                "web_domains": case["web_domains"]}
            flush()
        if not state.get("task_id"):
            headers = {"Idempotency-Key": state["idempotency_key"]}
            receipt = client.get("/api/questions/receipt", params={"conversation_id": state["conversation_id"]}, headers=headers)
            if receipt.status_code == 404:
                if not execute:
                    return "not_submitted"
                submitted = request(client, "POST", "/api/questions", json=state["request"], headers=headers)
            else:
                receipt.raise_for_status()
                submitted = receipt.json()
            state["task_id"] = submitted["task_id"]
            state["status"] = "submitted"
            flush()
        task = wait_task(client, state["task_id"], timeout=timeout) if execute else request(
            client, "GET", "/api/tasks/" + state["task_id"])
        state["status"] = task["status"]
        if task["status"] not in ("queued", "running"):
            collect(client, state, task)
        flush()
        return state["status"]
    except (httpx.HTTPError, OSError, RuntimeError, ValueError, KeyError) as error:
        state.setdefault("observer_errors", []).append({"at": now(), "type": type(error).__name__, "message": str(error)})
        flush()
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", required=True, type=Path)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--run-label", required=True)
    parser.add_argument("--split", choices=SPLITS, required=True)
    parser.add_argument("--case", dest="only", action="extend", nargs="+", metavar="ID")
    parser.add_argument("--service-revision", help="Revision of the API deployment, recorded separately from the runner")
    parser.add_argument("--timeout", type=float, default=720, help="Maximum wait per submitted question, in seconds")
    parser.add_argument("--execute", action="store_true", help="Allow uploads and paid model tasks; default sends no write requests")
    args = parser.parse_args(argv)
    origin = urlsplit(args.base_url)
    if (origin.scheme not in {"http", "https"} or not origin.hostname or origin.username or origin.password
            or origin.path not in ("", "/") or origin.query or origin.fragment):
        parser.error("base-url must be a credential-free HTTP(S) origin")
    if not SAFE_NAME.fullmatch(args.run_label) or args.timeout <= 0:
        parser.error("Use a filesystem-safe run label and a positive timeout")
    try:
        cases, hashes, manifest_hash = read_manifest(args.cases)
        selected = [c for c in cases.values() if c["split"] == args.split and (not args.only or c["id"] in args.only)]
        if not selected or (args.only and set(args.only) != {c["id"] for c in selected}):
            raise ValueError("No matching cases, or unknown case IDs in this split")
        for case in selected:
            wire_question(case)
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.error(str(error))
    digest = sha256(json.dumps([manifest_hash, hashes], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    identity = {"schema_version": 1, "base_url": args.base_url.rstrip("/"), "split": args.split,
                "run_label": args.run_label, "manifest_sha256": manifest_hash, "document_sha256": hashes,
                "dataset_sha256": digest}
    directory = args.output / args.run_label / args.split
    run_path = directory / "run.json"
    if not args.execute and not run_path.exists():
        print(json.dumps({**identity, "selected_cases": [c["id"] for c in selected], "state": "preview"}, ensure_ascii=False))
        return 0
    with output_lock(directory / ".run.lock"):
        if run_path.exists():
            run = json.loads(run_path.read_bytes())
            if any(run.get(key) != value for key, value in identity.items()):
                parser.error("Existing run has a different API, dataset, or schema")
            if args.service_revision and args.service_revision != run.get("service_revision"):
                parser.error("The existing label belongs to a different service revision")
        else:
            runner_head = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
            run = {**identity, "started_at": now(), "service_revision": args.service_revision,
                   "runner_head": runner_head, "runner_sha256": file_hash(Path(__file__)),
                   "cases": [c["id"] for c in cases.values() if c["split"] == args.split]}
            save(run_path, run)
    errors = 0
    with httpx.Client(base_url=run["base_url"], timeout=30, trust_env=False) as client:
        for case in selected:
            try:
                with output_lock(directory / (case["id"] + ".lock")):
                    status = evaluate_case(client, case, hashes, run, directory, args.execute, args.timeout)
                print(f"{case['id']} {status}", flush=True)
            except (httpx.HTTPError, OSError, RuntimeError, KeyError, ValueError) as error:
                errors += 1
                print(f"{case['id']}: {error}", file=sys.stderr, flush=True)
    return int(bool(errors))


if __name__ == "__main__":
    sys.exit(main())
