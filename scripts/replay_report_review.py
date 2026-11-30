"""Reproduce the paragraph review counts for one saved stage-2B evaluation round."""

import argparse
import json
from pathlib import Path

from research_core.report_review import review_report


def replay(run: dict, revision: str) -> dict:
    cases = []
    total_rows = total_without_label = total_with_missing = 0
    for question in run["gold"]["questions"]:
        case_id = question["id"]
        history = run["cases"][f"{case_id}:research"]["attempts"]
        attempts = [item for item in history if item.get("research_revision") == revision]
        if len(attempts) != 1 or not (attempts[0].get("result") or {}).get("report"):
            raise ValueError(f"Expected one published {revision} report for {case_id}")
        attempt = attempts[0]
        rows = review_report(attempt["result"]["report"])
        flags = []
        for number, row in enumerate(rows, 1):
            if not row["labels"] or row["missing_numbers"]:
                flags.append({"paragraph": number, "section": row["section"], "labels": row["labels"],
                              "missing_numbers": row["missing_numbers"]})
        total_rows += len(rows)
        total_without_label += sum(not row["labels"] for row in rows)
        total_with_missing += sum(bool(row["missing_numbers"]) for row in rows)
        cases.append({"case": case_id, "task_id": attempt["task_id"], "paragraphs": len(rows), "flags": flags})
    return {
        "revision": revision, "dataset_sha256": run["dataset_sha256"], "reports": len(cases),
        "paragraphs": total_rows, "without_label": total_without_label, "with_missing_numbers": total_with_missing,
        "flagged_paragraphs": sum(len(case["flags"]) for case in cases), "cases": cases,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("answers", type=Path, help="Saved answers.json produced by eval_stage2b.py")
    parser.add_argument("--revision", default="stage2b-release")
    args = parser.parse_args()
    print(json.dumps(replay(json.loads(args.answers.read_bytes()), args.revision), ensure_ascii=False, indent=2))
