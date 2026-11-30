"""Measure stage-1 retrieval against the fixed synthetic development set."""

import argparse
import json
import os
import signal
import sys
from collections import defaultdict
from hashlib import sha256
from pathlib import Path
from statistics import mean
from tempfile import TemporaryDirectory
from time import perf_counter
from unicodedata import normalize
from uuid import uuid4

from research_core import Library, LibraryError


ROOT = Path(__file__).resolve().parents[1]


def canonical(text):
    return "".join(normalize("NFKC", text).casefold().split())


def supports(item, expected, ids):
    if item.document_id != ids[expected["document_key"]] or canonical(expected["text"]) not in canonical(item.text):
        return False
    keys = ("page_number", "paragraph")
    return any(all(getattr(location, key) == expected[key] for key in keys if key in expected)
               for location in item.locators)


def evaluate(library, questions, knowledge_bases, document_ids, documents):
    by_language = defaultdict(list)
    by_group = defaultdict(list)
    by_format = defaultdict(list)
    rows = []
    for question in questions:
        kb = question["knowledge_base"]
        keys = question.get("document_keys", [])
        scope_ids = [document_ids[key] for key in keys]
        start = perf_counter()
        result = library.search(knowledge_bases[kb], question["query"], scope_ids, limit=8)
        elapsed_ms = (perf_counter() - start) * 1000

        allowed = {document_ids[key] for key, row in documents.items()
                   if row["knowledge_base"] == kb and (not keys or key in keys)}
        assert all(item.document_id in allowed for item in result.results), question["id"]
        assert all(library.get_evidence(item.evidence_id).snapshot_id == item.snapshot_id for item in result.results)

        references = []
        for expected in question["expected"]:
            ranks = [rank for rank, item in enumerate(result.results, start=1) if supports(item, expected, document_ids)]
            found = bool(ranks)
            references.append({"expected": expected, "hits_at_ranks": ranks})
            by_language[question["language"]].append(found)
            by_group[question["group"]].append(found)
            by_format[documents[expected["document_key"]]["format"]].append(found)

        reverse_id = {doc_id: key for key, doc_id in document_ids.items()}
        rows.append({
            "id": question["id"], "query": question["query"], "group": question["group"],
            "language": question["language"], "latency_ms": round(elapsed_ms, 2),
            "degraded": result.degraded, "expected": references,
            "candidates": [{**item.model_dump(mode="json", exclude_none=True),
                            "document_key": reverse_id[item.document_id]} for item in result.results],
        })

    def stats(values):
        return {"matched": sum(values), "expected": len(values), "recall_at_8": round(mean(values), 4)}

    answerable = [row for row in rows if row["expected"]]
    unanswerable = [row for row in rows if not row["expected"]]
    boundary_groups = defaultdict(list)
    for row in unanswerable:
        boundary_groups[row["group"]].append(row)
    latencies = sorted(row["latency_ms"] for row in rows)
    return {
        "summary": stats([match for group in by_language.values() for match in group]),
        "answerable_questions": len(answerable),
        "all_evidence_returned": sum(all(item["hits_at_ranks"] for item in row["expected"]) for row in answerable),
        "unanswerable_questions": len(unanswerable),
        "unanswerable_without_candidates": sum(not row["candidates"] for row in unanswerable),
        "boundaries": {group: {"questions": len(items), "with_candidates": sum(bool(q["candidates"]) for q in items)}
                       for group, items in sorted(boundary_groups.items())},
        "degraded_queries": sum(row["degraded"] for row in rows),
        "latency_ms": {"p50": latencies[(len(latencies) - 1) // 2], "p95": latencies[(len(latencies) * 95 - 1) // 100]},
        "by_language": {key: stats(values) for key, values in sorted(by_language.items())},
        "by_group": {key: stats(values) for key, values in sorted(by_group.items())},
        "by_format": {key: stats(values) for key, values in sorted(by_format.items())},
        "queries": rows,
    }


def run(gold_path):
    gold_bytes = gold_path.read_bytes()
    gold = json.loads(gold_bytes)
    collection = "research_eval_" + uuid4().hex
    documents = {item["key"]: item for item in gold["documents"]}
    knowledge_bases = {}
    document_ids = {}
    ingestion_results = []
    isolation = {"collection": collection, "removed": False}
    with TemporaryDirectory(prefix="research-retrieval-") as data_dir:
        os.environ["RESEARCH_DATA_DIR"] = data_dir
        os.environ["RESEARCH_QDRANT_COLLECTION"] = collection
        library = Library.from_env(ROOT)
        try:
            for name in dict.fromkeys(item["knowledge_base"] for item in documents.values()):
                knowledge_bases[name] = library.create_knowledge_base(name).id
            for key, item in documents.items():
                path = gold_path.parent / "documents" / item["filename"]
                with path.open("rb") as stream:
                    doc, duplicate = library.register_upload(knowledge_bases[item["knowledge_base"]], path.name, stream)
                assert not duplicate
                start = perf_counter()
                ready = library.ingest(doc.id)
                document_ids[key] = doc.id
                ingestion_results.append({
                    "document_key": key, "filename": path.name, "sha256": sha256(path.read_bytes()).hexdigest(),
                    "chunks": ready.chunk_count, "elapsed_seconds": round(perf_counter() - start, 3),
                })
                print(f"Indexed {path.name} ({ready.chunk_count} chunks)", flush=True)

            hybrid = evaluate(library, gold["questions"], knowledge_bases, document_ids, documents)
            os.environ["RESEARCH_QDRANT_URL"] = "http://127.0.0.1:1"
            os.environ["RESEARCH_QDRANT_API_KEY"] = ""
            os.environ["RESEARCH_RERANK_ENABLED"] = "false"
            lexical_only = evaluate(Library.from_env(ROOT), gold["questions"], knowledge_bases, document_ids, documents)

            foreign_rejected = False
            try:
                library.search(knowledge_bases["trial"], "电池续航", [document_ids["archive-battery"]])
            except LibraryError as exc:
                foreign_rejected = exc.code == "OUT_OF_SCOPE"
            assert foreign_rejected

            return {
                "dataset_sha256": sha256(gold_bytes).hexdigest(),
                "dataset_role": "synthetic development set",
                "isolation": isolation,
                "documents": ingestion_results,
                "out_of_scope_id_rejected": foreign_rejected,
                "hybrid": hybrid,
                "lexical_only_qdrant_unavailable": lexical_only,
            }
        finally:
            try:
                client = library._vectors.client
                if client.collection_exists(collection):
                    client.delete_collection(collection)
                isolation["removed"] = not client.collection_exists(collection)
            except Exception:
                pass
            if not isolation["removed"]:
                print(f"Unable to clean up the temporary collection {collection}", file=sys.stderr)


def exit_on_signal(signum, _frame):
    raise SystemExit(128 + signum)


def main():
    signal.signal(signal.SIGTERM, exit_on_signal)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gold", type=Path, default=ROOT / "tests/fixtures/stage1/gold.json")
    parser.add_argument("--output", type=Path, default=ROOT / "artifacts/stage1/retrieval.json")
    args = parser.parse_args()
    result = run(args.gold)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for variant in ("hybrid", "lexical_only_qdrant_unavailable"):
        print(variant, result[variant]["summary"], "degraded", result[variant]["degraded_queries"])
    hybrid = result["hybrid"]
    qualified = (
        hybrid["summary"]["recall_at_8"] >= 0.85 and hybrid["degraded_queries"] == 0
        and result["isolation"]["removed"]
    )
    return 0 if qualified else 1


if __name__ == "__main__":
    raise SystemExit(main())
