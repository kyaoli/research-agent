"""Run the stage-0 document and retrieval probes against the synthetic fixtures."""

import argparse
import hashlib
import json
import os
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path
from time import perf_counter

from dotenv import load_dotenv

from research_core import BgeSmallZhEmbedder, Evidence, LocalDocumentSearch, SearchRequest, parse_document


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
SAMPLES = (
    ("battery-docx", "battery-environment.docx", "电池试验环境"),
    ("battery-text-pdf", "battery-text.pdf", "设备 A 电池试验"),
    ("battery-scan-pdf", "battery-scan.pdf", "设备 B 电池试验"),
)


class MeasuredEmbedder(BgeSmallZhEmbedder):
    def embed_passages(self, texts):
        vectors = super().embed_passages(texts)
        self.passages_shape = vectors.shape
        return vectors


def _peak_rss_mib() -> float:
    # VmHWM tracks the process's current executable; ru_maxrss survives exec().
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith("VmHWM:"):
            return round(int(line.split()[1]) / 1024, 1)
    raise RuntimeError("Linux /proc/self/status does not expose peak resident memory")


def _elapsed(start: float) -> float:
    return round(perf_counter() - start, 4)


def _run_embedding(evidence_json: list[dict]) -> dict:
    evidence = [Evidence.model_validate(item) for item in evidence_json]
    embedder = MeasuredEmbedder()
    start = perf_counter()
    index = LocalDocumentSearch(evidence=evidence, embedder=embedder)
    indexing_seconds = _elapsed(start)
    assert embedder.passages_shape == (len(evidence), 512)

    passed = True
    results = []
    cases = json.loads((FIXTURES / "battery_search_cases.json").read_text(encoding="utf-8"))
    for case in cases:
        request = SearchRequest.model_validate({
            "query": case["query"],
            "document_ids": case["document_ids"],
            "limit": case["limit"],
        })
        start = perf_counter()
        response = index.search(request)
        search_seconds = _elapsed(start)
        actual = {item.text for item in response.results}
        case_passed = actual == set(case["expected"]) and all(
            item.document_id in request.document_ids for item in response.results
        )
        results.append({
            "name": case["name"],
            "passed": case_passed,
            "expected": case["expected"],
            "document_ids": request.document_ids,
            "limit": request.limit,
            "elapsed_seconds": search_seconds,
            "response": response.model_dump(mode="json", exclude_none=True),
        })
        passed = passed and case_passed

    return {
        "passed": passed,
        "model": embedder.model_name,
        "dimensions": embedder.passages_shape[1],
        "passage_count": embedder.passages_shape[0],
        "provider": "CPUExecutionProvider",
        "index_seconds_including_model_load": indexing_seconds,
        "process_peak_rss_mib": _peak_rss_mib(),
        "cases": results,
    }


def _verify_locations(evidence: list[Evidence]) -> dict[str, bool]:
    checks = {}
    for document_id, expected, page_number in (
        ("battery-text-pdf", "设备 A 的电池续航为 12 小时。", 2),
        ("battery-scan-pdf", "设备 B 的电池续航为 8 小时。", 1),
    ):
        checks[document_id] = any(
            item.document_id == document_id and item.text == expected and any(
                locator.page_number == page_number and locator.bbox is not None
                and locator.bbox.l < locator.bbox.r and locator.bbox.t != locator.bbox.b
                and locator.coord_origin in {"TOPLEFT", "BOTTOMLEFT"}
                for locator in item.locators
            )
            for item in evidence
        )
    checks["battery-docx"] = any(
        item.document_id == "battery-docx"
        and item.text == "本次电池试验的环境温度为 23 摄氏度。"
        and item.retrieval_text == "电池试验环境\n温度条件\n" + item.text
        and any(
            locator.section == "电池试验环境 / 温度条件"
            and locator.paragraph == 3 and locator.page_number is None and locator.bbox is None
            for locator in item.locators
        )
        for item in evidence
    )
    return checks


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "artifacts" / "stage0" / "documents.json")
    parser.add_argument("--embedding-worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.embedding_worker:
        print(json.dumps(_run_embedding(json.load(sys.stdin)), ensure_ascii=False))
        return 0

    load_dotenv(ROOT / ".env")
    # This historical probe checks the original 512-dimensional BGE baseline.
    if os.environ.get("RESEARCH_EMBED_MODEL") not in (None, "", BgeSmallZhEmbedder.model_name):
        os.environ.pop("RESEARCH_EMBED_MODEL_PATH", None)
    local_bge = ROOT / "runtime" / "fastembed-cache" / "fast-bge-small-zh-v1.5"
    if not os.environ.get("RESEARCH_EMBED_MODEL_PATH") and (local_bge / "model_optimized.onnx").is_file():
        os.environ["RESEARCH_EMBED_MODEL_PATH"] = str(local_bge)
    if not os.environ.get("RESEARCH_EMBED_CACHE_DIR"):
        os.environ["RESEARCH_EMBED_CACHE_DIR"] = str(ROOT / "artifacts" / "model-cache" / "fastembed")

    rapidocr_override = os.environ.get("RESEARCH_RAPIDOCR_MODEL_DIR")
    rapidocr_model_dir = Path(rapidocr_override).expanduser() if rapidocr_override else None
    documents = []
    evidence = []
    for document_id, filename, title in SAMPLES:
        path = FIXTURES / "documents" / filename
        start = perf_counter()
        parsed = parse_document(
            path, document_id=document_id, title=title, rapidocr_model_dir=rapidocr_model_dir
        )
        documents.append({
            "document_id": document_id,
            "fixture": filename,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "elapsed_seconds": _elapsed(start),
            "process_peak_rss_mib": _peak_rss_mib(),
            "evidence_count": len(parsed),
        })
        evidence.extend(parsed)

    locations = _verify_locations(evidence)
    serialized = [item.model_dump(mode="json", exclude_none=True) for item in evidence]
    worker = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--embedding-worker"],
        input=json.dumps(serialized, ensure_ascii=False),
        stdout=subprocess.PIPE,
        text=True,
        check=True,
    )
    search = json.loads(worker.stdout)
    passed = search["passed"] and all(locations.values())
    result = {
        "passed": passed,
        "schema_version": "1",
        "runtime": {package: version(package) for package in ("docling", "rapidocr", "torch", "fastembed", "onnxruntime")},
        "documents": documents,
        "locations_verified": locations,
        "evidence": serialized,
        "search": search,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Document and retrieval probe {'passed' if passed else 'failed'}: {args.output}")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
