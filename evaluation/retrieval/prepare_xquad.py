"""Align the official XQuAD translations for a two-direction retrieval diagnostic."""

import argparse
import json
import sys
from hashlib import sha256
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from evaluation.retrieval.prepare import ARTIFACT, HERE, fingerprint, json_bytes, load_pinned, question
from evaluation.retrieval.schema import validate_dataset

REVISION = "7d30520c717524000f0d9d2f9c10a069acd9d285"
CHECKSUMS = {"en": "e4c57d1c9143aaa1c5d265ba5987a65f4e69528d2a98f29d6e75019b10344f29",
             "zh": "691d0b3359bc6b8faa8de931dfdfe21d50a65861ae348e32a0d1a0190b0c8835"}


def aligned_index(data):
    index = {}
    for article in data["data"]:
        for paragraph in article["paragraphs"]:
            questions = {q["id"]: q for q in paragraph["qas"]}
            key = tuple(sorted(questions))
            if not key or key in index:
                raise ValueError("missing or duplicated XQuAD alignment key")
            index[key] = (article["title"], paragraph["context"], questions)
    return index


def has_span(q, paragraph):
    answers = q.get("answers", [])
    return bool(answers) and all(
        a["answer_start"] >= 0 and a["text"]
        and paragraph[a["answer_start"]:a["answer_start"] + len(a["text"])] == a["text"]
        for a in answers
    )


def build(offline):
    aligned = {}
    for lang, digest in CHECKSUMS.items():
        name = f"xquad.{lang}.json"
        url = f"https://raw.githubusercontent.com/google-deepmind/xquad/{REVISION}/{name}"
        aligned[lang] = aligned_index(load_pinned(name, url, digest, offline))
    if aligned["en"].keys() != aligned["zh"].keys():
        raise ValueError("the published English and Chinese paragraph question IDs differ")

    passages, queries, topics = [], [], set()
    for key in sorted(aligned["en"], key=lambda ids: fingerprint(ids[0]))[:120]:
        # The distribution provides English titles even in the Chinese translation.
        # Omit both titles so the Chinese corpus only exposes its native text.
        pids = {lang: f"xquad:{lang}:{key[0]}" for lang in aligned}
        for lang in aligned:
            _, body, _ = aligned[lang][key]
            passages.append({"id": pids[lang], "scope": "xquad:" + lang, "title": "", "text": body})
        topic = aligned["en"][key][0]
        if len(topics) == 16 or topic in topics:
            continue
        for qid in sorted(key, key=fingerprint):
            if not all(has_span(aligned[lang][key][2][qid], aligned[lang][key][1]) for lang in aligned):
                continue
            for src, dst in (("en", "zh"), ("zh", "en")):
                queries.append(question(f"{src}:{qid}", "xquad:" + dst, f"xquad_{src}_to_{dst}", src,
                                        aligned[src][key][2][qid]["question"], {pids[dst]}))
            topics.add(topic)
            break
    data = {"passages": passages, "queries": queries}
    validate_dataset(data)
    return data


def manifest(data):
    return {"dataset_sha256": sha256(json_bytes(data)).hexdigest(), "source_sha256": CHECKSUMS,
            "source_revision": REVISION, "passages": len(data["passages"]),
            "query_ids": [q["id"] for q in data["queries"]]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", help="Use the two existing XQuAD downloads.")
    data = build(parser.parse_args().offline)
    frozen = manifest(data)
    if frozen != json.loads((HERE / "xquad-manifest.json").read_bytes()):
        raise ValueError("XQuAD regeneration differs from frozen selection")
    path = ARTIFACT / "xquad.json"
    path.write_bytes(json_bytes(data))
    print(f"{path.relative_to(ROOT)}: {len(data['queries'])} queries, {len(data['passages'])} passages, "
          f"sha256={frozen['dataset_sha256']}")


if __name__ == "__main__":
    main()
