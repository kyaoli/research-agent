"""Print pooled and per-task metrics from the four completed offline runs as TSV."""

import csv
import json
import sys
from pathlib import Path

ARTIFACTS = Path(__file__).resolve().parents[2] / "artifacts/retrieval-public"
METRICS = ("queries", "answerable", "unanswerable", "with_candidates", "unanswerable_with_candidates",
           "recall_at_5", "recall_at_8", "mrr", "mrr_at_8", "ndcg_at_8", "p50_ms", "p95_ms")


def main():
    writer = csv.writer(sys.stdout, delimiter="\t", lineterminator="\n")
    writer.writerow(("corpus", "embedding", "threshold", "mode", "group", *METRICS))
    for corpus in ("dataset", "xquad"):
        for profile in ("multilingual", "bge"):
            result = json.loads((ARTIFACTS / f"{corpus}-{profile}.json").read_bytes())
            for row in result["variants"]:
                cutoff = "none" if row["threshold"] is None else row["threshold"]
                embedding = "—" if row["mode"] == "bm25" else profile
                for name, values in {"all": row["summary"], **row["by_dataset"]}.items():
                    writer.writerow((corpus, embedding, cutoff, row["mode"], name,
                                     *(values[key] for key in METRICS)))


if __name__ == "__main__":
    main()
