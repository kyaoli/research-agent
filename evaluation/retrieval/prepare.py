"""Prepare a frozen paragraph-retrieval slice from QASPER and CMRC2018 dev."""

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from hashlib import sha256
from pathlib import Path
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from evaluation.external.qasper import prepare as qasper
from evaluation.retrieval.schema import validate_dataset

HERE = Path(__file__).resolve().parent
ARTIFACT = ROOT / "artifacts/retrieval-public"
CMRC_REV = "c0eb1b6ba219847457e6af3180da722bbeb656af"
CMRC_URL = f"https://raw.githubusercontent.com/ymcui/cmrc2018/{CMRC_REV}/squad-style-data/cmrc2018_dev.json"
CMRC_SHA = "e9ff74231f05c230c6fa88b84441ee334d97234cbb610991cd94b82db00c7f1f"


def fingerprint(value):
    return sha256(("retrieval-public-v1:" + value).encode()).hexdigest()


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()


def question(qid, scope, dataset, language, query, relevant):
    return {"id": qid, "scope": scope, "dataset": dataset, "language": language, "query": query,
            "relevant": sorted(relevant), "kind": "answerable" if relevant else "unanswerable"}


def paper_rows(pid, paper):
    scope = "qasper:" + pid
    passages, by_text = [], defaultdict(list)
    for section_index, section in enumerate(paper["full_text"]):
        for paragraph_index, body in enumerate(section["paragraphs"]):
            if not body.strip():
                continue
            passage_id = f"{scope}/{section_index}/{paragraph_index}"
            passages.append({"id": passage_id, "scope": scope, "title": paper["title"], "text": body})
            by_text[body].append(passage_id)

    accepted = []
    for q in sorted(paper["qas"], key=lambda item: fingerprint(item["question_id"])):
        annotations = [a.get("answer") or {} for a in q.get("answers", [])]
        if not annotations or not q["question"].strip():
            continue
        if all(a.get("unanswerable") is True for a in annotations):
            relevant = set()
        elif all(a.get("unanswerable") is False and a.get("evidence") for a in annotations):
            # Each annotated string must match exactly one original body paragraph.
            evidence = {e for a in annotations for e in a["evidence"]}
            if any(len(by_text[e]) != 1 for e in evidence):
                continue
            relevant = {by_text[e][0] for e in evidence}
        else:
            continue
        accepted.append(question(q["question_id"], scope, "qasper", "en", q["question"], relevant))
    return passages, accepted


def qasper_slice(papers):
    # Retain the existing eight-paper corpus, then sample further papers by ID hash.
    known = {q["paper_id"] for split in ["diagnostic", "holdout"]
             for q in json.loads((qasper.HERE / split / "cases.json").read_bytes())}
    passages, queries = [], []
    selected = 0
    for pid in sorted(papers, key=lambda pid: (pid not in known, fingerprint(pid))):
        chunks, candidates = paper_rows(pid, papers[pid])
        positive = [q for q in candidates if q["kind"] == "answerable"]
        negative = [q for q in candidates if q["kind"] == "unanswerable"]
        if pid not in known and (len(positive) < 2 or len(chunks) < 20):
            continue
        passages.extend(chunks)
        queries.extend(positive[:2] + negative[:1])
        selected += 1
        if selected == 26:
            break
    return passages, queries


def cmrc_windows(context):
    """Nonoverlapping character spans; prefer sentence ends, independent of answers."""
    start = 0
    while start < len(context):
        end = min(start + 180, len(context))
        if end < len(context):
            stops = list(re.finditer(r"[。！？]", context[start + 80:end]))
            if stops:
                end = start + 80 + stops[-1].end()
        yield start, end
        start = end


def cmrc_gold(context, windows, answers):
    if not answers:
        return None
    relevant = set()
    for a in answers:
        text, offset = a.get("text"), a.get("answer_start")
        if not isinstance(text, str) or not text or type(offset) is not int or offset < 0:
            return None
        if context[offset:offset + len(text)] != text:
            return None
        match = next((i for i, (s, e) in enumerate(windows) if s <= offset and offset + len(text) <= e), None)
        if match is None:
            return None
        relevant.add(match)
    return relevant


def cmrc_slice(data):
    by_id = {p["id"]: (article["title"], p) for article in data["data"] for p in article["paragraphs"]}
    passages, queries, seen_contexts = [], [], set()
    for pid in sorted(by_id, key=fingerprint):
        title, paragraph = by_id[pid]
        context = paragraph["context"]
        if context in seen_contexts or not context.strip():
            continue
        seen_contexts.add(context)
        windows = list(cmrc_windows(context))
        ids = [f"cmrc2018:{pid}/{start}-{end}" for start, end in windows]
        passages.extend({"id": cid, "scope": "cmrc2018", "title": title, "text": context[start:end]}
                        for cid, (start, end) in zip(ids, windows, strict=True))
        if len(queries) < 48:
            for q in sorted(paragraph["qas"], key=lambda q: fingerprint(q["id"])):
                relevant = cmrc_gold(context, windows, q.get("answers", []))
                if relevant and q["question"].strip():
                    queries.append(question(q["id"], "cmrc2018", "cmrc2018", "zh", q["question"],
                                            {ids[i] for i in relevant}))
                    break
        if len(seen_contexts) == 160:
            break
    return passages, queries


def load_pinned(name, url, digest, offline):
    path = ARTIFACT / "downloads" / name
    if not path.exists() and not offline:
        with urlopen(url, timeout=90) as response:
            raw = response.read()
        if sha256(raw).hexdigest() != digest:
            raise ValueError(f"download failed {name} checksum")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != digest:
        raise ValueError(f"incorrect {name} checksum")
    return json.loads(raw)


def build(offline):
    en_passages, en_queries = qasper_slice(qasper.load_papers(offline))
    zh_passages, zh_queries = cmrc_slice(load_pinned("cmrc2018_dev.json", CMRC_URL, CMRC_SHA, offline))
    data = {"passages": en_passages + zh_passages, "queries": en_queries + zh_queries}
    validate_dataset(data)
    return data


def manifest(data):
    return {
        "dataset_sha256": sha256(json_bytes(data)).hexdigest(),
        "qasper_dev_sha256": qasper.MEMBER_SHA, "cmrc_dev_sha256": CMRC_SHA,
        "passages": len(data["passages"]), "queries": len(data["queries"]),
        "cmrc_source_revision": CMRC_REV,
        "passages_per_scope": dict(Counter(p["scope"] for p in data["passages"])),
        "query_ids": {kind: [q["id"] for q in data["queries"] if q["kind"] == kind]
                      for kind in ("answerable", "unanswerable")},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", help="Require both pinned downloads already on disk.")
    args = parser.parse_args()
    data = build(args.offline)
    frozen = manifest(data)
    if frozen != json.loads((HERE / "manifest.json").read_bytes()):
        raise ValueError("regeneration differs from the frozen corpus, questions or labels")
    output = ARTIFACT / "dataset.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(json_bytes(data))
    print(f"{output.relative_to(ROOT)}: {frozen['queries']} queries, {frozen['passages']} passages, "
          f"sha256={frozen['dataset_sha256']}")


if __name__ == "__main__":
    main()
