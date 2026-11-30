"""Rebuild the published diagnostic chunk comparison without contacting the workbench."""

import importlib.util
import json
import os
import subprocess
import sys
from contextlib import closing
from functools import partial
from hashlib import file_digest, sha256
from importlib.metadata import version
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import NAMESPACE_DNS, uuid5

from qdrant_client import QdrantClient
from research_core import library
from research_core.search import BgeSmallZhEmbedder

ROOT = Path(__file__).resolve().parents[3]
OLD = "869cc4804cb810492a2049c22dca01a3bf23d2eb"
NEW = "3a96fd8f870053c8e6b5d4736c996fa808dab4ec"
PAPER = Path("artifacts/external-eval/qasper/papers/1604.00727.md")
RAW = Path("artifacts/external-eval/runs/qasper/baseline/diagnostic/7705dd04acedaefee30d8b2c9978537afb2040dc.json")
RECORD = Path(__file__).with_name("chunk-replay.json")
SENTENCE = ("However, the word-level model has considerable difficulty generalizing to unseen entities, "
            "and is only able to predict 45% of the entities accurately from the mixed set.")


def frozen(revision, filename):
    return subprocess.check_output(["git", "-C", str(ROOT), "show", f"{revision}:packages/research_core/{filename}"])


def frozen_parser(revision, directory):
    path = directory / f"documents_{revision[:8]}.py"
    path.write_bytes(frozen(revision, "documents.py"))
    spec = importlib.util.spec_from_file_location(f"research_core.{path.stem}", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def live_baseline():
    if not (ROOT / RAW).is_file():
        return json.loads(RECORD.read_text())["live_baseline"]
    raw = (ROOT / RAW).read_bytes()
    run = json.loads(raw)
    citation = next(c for c in run["result"]["citations"] if c["label"] == "E2")
    actions = {e["data"]["call_id"]: e["data"] for e in run["trace"] if e["type"] == "tool.started"}
    calls = []
    for event in run["trace"]:
        data = event["data"]
        ids = data.get("evidence_ids", [])
        if event["type"] == "tool.completed" and citation["evidence_id"] in ids:
            action = actions[data["call_id"]]
            assert action["name"] == "search_documents"
            calls.append({"call_id": data["call_id"], "arguments": action["arguments"],
                          "returned": len(ids), "rank_of_E2": ids.index(citation["evidence_id"]) + 1})
    report_line = next(line for line in run["report"]["markdown"].splitlines() if "只能正确预测 45%" in line)
    return {"task_id": run["task_id"], "raw": str(RAW), "raw_sha256": sha256(raw).hexdigest(),
            "report_sentence": report_line.split("。", 1)[0] + "。",
            "E2": {key: citation[key] for key in ("evidence_id", "text", "locators")}, "calls": calls}


def replay(name, parser, source, paragraph, live, root, embedder):
    path = ROOT / PAPER
    evidence = parser(path, document_id="paper").evidence
    blocks = []
    offset = 0
    for ordinal, item in enumerate(evidence):
        if item.locators[0].paragraph == paragraph:
            start = source.index(item.text, offset)
            offset = start + len(item.text)
            blocks.append({"ordinal": ordinal, "span": [start, offset], "retrieval_chars": len(item.retrieval_text)})
    complete_ranks, original_ranks = [], []
    ids = (uuid5(NAMESPACE_DNS, f"research-agent-chunk-replay-{n}") for n in count())
    with patch.object(library, "uuid4", side_effect=ids), closing(QdrantClient(":memory:")) as vectors:
        db = library.Library(root / name, qdrant_url="http://unused.invalid", embedder=embedder)
        db._vectors.client = vectors
        kb = db.create_knowledge_base("QASPER diagnostic replay")
        with path.open("rb") as source_file:
            doc, _ = db.register_upload(kb.id, path.name, source_file)
        with patch.object(library, "parse_snapshot", parser):
            indexed = db.ingest(doc.id)
            if indexed.chunk_count != len(evidence):
                raise RuntimeError(f"{name}: index size differs from parser output")
        for call in live["calls"]:
            args = call["arguments"]
            result = db.search(kb.id, args["query"], [doc.id], args.get("limit", 5))
            if result.degraded:
                raise RuntimeError(f"{name}: vector retrieval unavailable for {args['query']}")
            complete_ranks.append(next((i for i, e in enumerate(result.results, 1) if SENTENCE in e.text), None))
            original_ranks.append(next((i for i, e in enumerate(result.results, 1) if e.text == live["E2"]["text"]), None))
    out = {"chunks": len(evidence), "retrieval_chars": sum(len(e.retrieval_text) for e in evidence),
           "max_retrieval_chars": max(len(e.retrieval_text) for e in evidence), "paragraph_blocks": blocks,
           "complete_sentence_ranks": complete_ranks}
    if name == "baseline":
        out["archived_excerpt_exact_text_ranks"] = original_ranks
    return out


def main():
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
    model = ROOT / "runtime/fastembed-cache/fast-bge-small-zh-v1.5"
    if not (model / "model_optimized.onnx").is_file():
        raise SystemExit(f"Missing local embedding model: {model}")
    with (model / "model_optimized.onnx").open("rb") as weights:
        model_hash = file_digest(weights, "sha256").hexdigest()
    for filename in ("library.py", "library_index.py", "search.py", "contracts.py"):
        if (ROOT / "packages/research_core" / filename).read_bytes() != frozen(NEW, filename):
            raise SystemExit(f"{filename} must match the frozen retrieval implementation in {NEW}")
    live = live_baseline()
    paper = (ROOT / PAPER).read_bytes()
    line_no, source = next((n, line) for n, line in enumerate(paper.decode().splitlines(), 1) if SENTENCE in line)
    location = live["E2"]["locators"][0]
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        old, new = (frozen_parser(rev, root) for rev in (OLD, NEW))
        run = partial(replay, source=source, paragraph=location["paragraph"], live=live,
                      root=root, embedder=BgeSmallZhEmbedder(model_path=model))
        baseline = run("baseline", old.parse_snapshot)
        with patch.object(old, "_split_text", partial(new._split_text, prefer_sentences=True)):
            middle = run("fixed_heading_budget", old.parse_snapshot)
        final = run("body_first", new.parse_snapshot)
    return {"case": RAW.stem, "source": {"path": str(PAPER), "paper_url": f"https://arxiv.org/abs/{PAPER.stem}",
            "sha256": sha256(paper).hexdigest(), "line": line_no,
            **location, "text": source, "target_sentence": SENTENCE}, "live_baseline": live,
            "offline": {"parser_revisions": {"baseline": OLD, "final": NEW}, "budget_chars": 360,
            "retriever": {"model": BgeSmallZhEmbedder.model_name, "onnx_sha256": model_hash,
                          "fastembed": version("fastembed"), "qdrant-client": version("qdrant-client")},
            "method": "每种切法在独立临时库重建整篇论文。用本地 BGE、内存 Qdrant 和 SQLite FTS 重放上列三个实参，每次均要求两路检索正常。同分按固定 UUID 派生的证据 ID 排序。",
            "rules": "旧版先扣标题预算，正文按词切。中间版沿用标题预算，从可用长度内最后一个完整句末断开。最终版先给正文分配预算，用余量存标题，章节定位完整保留。",
            "units": "ordinal 和 span 均从 0 起，span 为原段 Unicode 字符的左闭右开区间。排名从 1 起，null 表示完整目标句未进入该次返回的 Top K。",
            "variants": {"baseline_original_word_split": baseline, "intermediate_sentence_split_fixed_heading_budget": middle,
                         "final_sentence_split_body_first": final}},
            "scope": "一个诊断段落、三次历史查询。中间方案只存在于离线试验。旧摘录在第一条查询的离线次序与真实服务相差一位，具体原因未核实。此项重放验证检索到的原文，模型最终作答和总体召回率另行评测。",
            "prerequisites": "项目 .venv、两个 Git 提交及本地 BGE 权重。论文可用 python evaluation/external/qasper/prepare.py --split diagnostic 重建。存在原任务归档时脚本提取 E2 和三个实参，缺少归档时使用本记录中的摘录和实参。",
            "reproduce": ".venv/bin/python evaluation/external/qasper/replay_chunks.py | diff -u evaluation/external/qasper/chunk-replay.json -"}


if __name__ == "__main__":
    print(json.dumps(main(), ensure_ascii=False, indent=2))
