"""Grade collected reports and summarize both regression suites without submitting questions."""

import argparse
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.workbench_eval import evaluation_client

from evaluation.external.judge import run_provider
from evaluation.external.judge_client import Settings, atomic_json
from evaluation.external.judge_material import case_gold, load_corpus
from evaluation.external.review import CHECKS
from research_core.report_review import number_tokens, review_report

STAGE_GOLD = ROOT / "tests/fixtures/stage2b/gold.json"
EXTERNAL = ROOT / "evaluation/external"
TRACKS = ("qasper", "community")
TERMINAL = {"succeeded", "failed", "cancelled", "interrupted"}
EXTERNAL_CASE_FIELDS = ("id", "track", "split", "question", "documents", "web_urls", "web_domains")


def read(path):
    return json.loads(path.read_bytes())


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def holdout_identity(track, *, check_files=False):
    manifest = EXTERNAL / track / "holdout/cases.json"
    cases = read(manifest)
    hashes = {}
    for case in cases:
        for path in case["documents"]:
            expected = case["document_sha256"] if track == "qasper" else digest(ROOT / path)
            if track == "qasper" and check_files and expected != digest(ROOT / path):
                raise ValueError(f"Holdout source differs from freeze for {case['id']}")
            hashes[path] = expected
    encoded = json.dumps([digest(manifest), hashes], sort_keys=True, ensure_ascii=False).encode()
    return cases, hashes, hashlib.sha256(encoded).hexdigest()


def check_captures(rows, manifest):
    task_ids = set()
    conversations = set()
    for row in rows:
        if row.get("status") not in TERMINAL or "trace" not in row:
            raise ValueError(f"Incomplete capture for {manifest}")
        if row["task_id"] in task_ids or row["conversation_id"] in conversations:
            raise ValueError(f"Repeated task or conversation for {manifest}")
        task_ids.add(row["task_id"])
        conversations.add(row["conversation_id"])


def validate_inputs(directory, stage):
    raw = STAGE_GOLD.read_bytes()
    gold = json.loads(raw)
    hashes = {name: digest(STAGE_GOLD.parent / name) for names in gold["knowledge_bases"].values() for name in names}
    dataset = hashlib.sha256(raw + json.dumps(hashes, sort_keys=True).encode()).hexdigest()
    if stage["dataset_sha256"] != dataset or stage["document_sha256"] != hashes or stage["gold"] != gold:
        raise ValueError("Stage 2B capture differs from frozen inputs")
    for case in gold["questions"]:
        row = stage["cases"][f"{case['id']}:research"]
        expected = {"question": case["question"], "mode": "research", "allow_web": case["allow_web"],
                    "web_domains": case.get("web_domains", []),
                    "document_ids": [stage["documents"][name]["id"] for name in case["document_keys"]]}
        if row["payload"] != expected:
            raise ValueError(f"Stage 2B request differs for {case['id']}")

    datasets = {}
    for track in TRACKS:
        cases, hashes, dataset = holdout_identity(track, check_files=True)
        datasets[track] = dataset
        for label in (track, f"{track}-retry"):
            captures = directory / label / "holdout"
            if label != track and not captures.exists():
                continue
            if read(captures / "run.json")["dataset_sha256"] != dataset:
                raise ValueError(f"Holdout capture differs from frozen inputs for {track}")
            for case in cases:
                path = captures / f"{case['id']}.json"
                if label != track and not path.is_file():
                    continue
                row = read(path)
                question = case["question"]
                urls = [url for url in case["web_urls"] if url not in question]
                if urls:
                    question += "\n\nSources:\n" + "\n".join(urls)
                scope = {"conversation_id": row["conversation_id"], "question": question, "mode": "research",
                         "document_ids": [row["documents"][name]["id"] for name in case["documents"]],
                         "allow_web": bool(case["web_domains"]), "web_domains": case["web_domains"]}
                expected = {key: case[key] for key in EXTERNAL_CASE_FIELDS}
                if (row["case"] != expected or row["request"] != scope or
                        any(row["documents"][name]["sha256"] != hashes[name] for name in case["documents"])):
                    raise ValueError(f"Holdout request differs for {case['id']}")
    return datasets


def load_cases(directory):
    gold = read(STAGE_GOLD)
    stage_path = directory / "stage2b.json"
    stage = read(stage_path) if stage_path.is_file() else {"cases": {}}
    cases = []
    for question in gold["questions"]:
        identifier = question["id"]
        points = [{"id": point["id"], "criterion": point["expected"]} for point in question["points"]]
        capture = stage["cases"].get(f"{identifier}:research", {})
        cases.append((identifier, "stage2b", question["question"], points, capture.get("attempts", [])))
    for track in TRACKS:
        benchmark = EXTERNAL / track / "holdout"
        points = case_gold(benchmark, track)
        for case in read(benchmark / "cases.json"):
            identifier = case["id"]
            attempts = []
            for label in (track, f"{track}-retry"):
                path = directory / label / "holdout" / f"{identifier}.json"
                if path.is_file():
                    attempts.append(read(path))
            cases.append((identifier, track, case["question"], points[identifier], attempts))
    return cases


def material_for(case, report):
    _, track, question, points, _ = case
    excerpts = [{key: citation[key] for key in ("label", "text")} for citation in report["citations"]]
    return {"question": question, "gold": points, "gold_mode": "alternatives" if track == "qasper" else "required",
            "markdown": report["markdown"], "excerpts": excerpts}


def report_for(attempt):
    return (attempt.get("result") or {}).get("report")


def capture_live(directory):
    """Cross-check the published report and review endpoints before shutting down the API."""
    receipts = {}
    _, _, origin, _ = (directory / "identity").read_text().splitlines()
    with evaluation_client(origin) as client:
        def get(path):
            response = client.get(path)
            response.raise_for_status()
            return response.json()

        for case in load_cases(directory):
            for attempt in case[-1]:
                check_captures([attempt], case[0])
                task_id = attempt["task_id"]
                endpoint = f"/api/tasks/{task_id}"
                task = get(endpoint)
                if task["result"] != attempt["result"] or task["status"] != attempt["status"]:
                    raise ValueError(f"Task readback differs for {task_id}")
                report = report_for(attempt)
                rows = get(endpoint + "/report-review")["rows"] if report else None
                if report and rows != review_report(report):
                    raise ValueError(f"Published paragraph review differs for {task_id}")
                receipts[task_id] = {"task": task, "usage": get(endpoint + "/usage"), "report_review": rows}
                atomic_json(directory / "live-readback.json", receipts)


def judge(directory, jobs, offline, retry_failed):
    rows = []
    for case in load_cases(directory):
        for attempt in case[-1]:
            report = report_for(attempt)
            if not report or attempt.get("status") != "succeeded" or "trace" not in attempt:
                continue
            rows.append({"id": case[0], "report": attempt["task_id"], "historical": None,
                         "material": material_for(case, report)})
    if not rows:
        return 0
    settings = Settings.load(ROOT, "cpa", "gpt-6.2-sol", offline=offline)
    args = SimpleNamespace(timeout=120, cache=directory / "judge-cache", offline=offline,
                           retry_failed=retry_failed, attempts=3, jobs=jobs, material=True)
    result = run_provider(rows, settings, args)
    atomic_json(directory / "judge.json", result)
    return int(any(row["error"] for row in result["rows"]))


def number_summary(rows):
    return {"paragraphs": len(rows), "unlabeled": sum(not row["labels"] for row in rows),
            "unlabeled_with_numbers": sum(not row["labels"] and bool(number_tokens(row["text"])) for row in rows),
            "flagged": [{"paragraph": i, "section": row["section"], "labels": row["labels"],
                         "missing_numbers": row["missing_numbers"]} for i, row in enumerate(rows, 1)
                        if row["missing_numbers"]]}


def attempt_summary(attempt, judged):
    report = report_for(attempt)
    metrics = attempt["metrics"]
    trace = attempt["trace"]
    decisions = [{"seq": event["seq"], **event["data"]} for event in trace if event["type"] == "graph.decision"]
    guardrails = {
        "breaker": [event for event in decisions if event["node"] == "circuit_breaker"],
        "final_round": [event for event in decisions if event["node"] == "final_round"],
        "verify_report": [event for event in decisions if event["node"] == "verify_report"],
        "repair_report": [event for event in decisions if event["node"] == "repair_report"],
        "compact_context": [event for event in decisions if event["node"] == "compact_context"],
        "pruned_numeric_paragraphs": report["markdown"].count("该段数值缺少可核对的原文，已省略。") if report else 0,
    }
    checks = attempt["citation_checks"]
    if report and {item["label"] for item in checks} != {cite["label"] for cite in report["citations"]}:
        raise ValueError(f"Citation checks differ from published report for {attempt['task_id']}")
    if len({item["label"] for item in checks}) != len(checks):
        raise ValueError(f"Duplicate citation checks for {attempt['task_id']}")
    elapsed = metrics.get("elapsed_ms")
    if elapsed is None and metrics.get("elapsed_seconds_including_queue") is not None:
        elapsed = round(metrics["elapsed_seconds_including_queue"] * 1000)
    usage = metrics["trace_usage"]["total_tokens"]
    errors = Counter(item["data"]["error"]["code"] for item in trace if item["type"] == "tool.completed"
                     and item["data"].get("error"))
    requests = {event["data"]["model"] for event in trace if event["type"] == "model.started"}
    if requests - {"deepseek-flash"}:
        raise ValueError(f"Unexpected report model for {attempt['task_id']}: {requests}")
    result = {
        "task_id": attempt["task_id"], "conversation_id": attempt["conversation_id"],
        "status": attempt["status"], "error": attempt.get("error"), "observer_errors": attempt.get("observer_errors", []),
        "completion": report["completion"] if report else None,
        "report_sha256": hashlib.sha256(report["markdown"].encode()).hexdigest() if report else None,
        "model_requests": metrics["model_requests"], "tool_calls": metrics["tool_calls"],
        "tool_counts": metrics["tool_counts"], "tool_errors": dict(errors),
        "total_tokens": usage["observed_total"], "token_reporting_requests": usage["requests_with_data"],
        "elapsed_ms": elapsed, "references": len(checks),
        "verified_references": sum(item["endpoint_status"] == 200 and all(item[key] for key in CHECKS) for item in checks),
        "citation_passes": {"endpoint_200": sum(item["endpoint_status"] == 200 for item in checks),
                            **{key: sum(item[key] for item in checks) for key in CHECKS}},
        "citation_failures": [{key: item[key] for key in ("label", "endpoint_status", *CHECKS)} for item in checks
                              if item["endpoint_status"] != 200 or not all(item[key] for key in CHECKS)],
        "numbers": number_summary(review_report(report)) if report else None, "guardrails": guardrails,
    }
    if report:
        row = judged[attempt["task_id"]]
        labels = {citation["label"] for citation in report["citations"]}
        result.update(judge=row["judge"], judge_error=row["error"], judge_attempts=row["attempts"],
                      judge_request_sha256=row["request_sha256"], labels=sorted(labels, key=lambda label: int(label[1:])))
    return result


def frozen_baselines():
    stage_path = ROOT / "docs/assets/stage-2b-eval-summary.json"
    stage_number_path = ROOT / "docs/assets/report-review-replay.json"
    stage_numbers = read(stage_number_path)
    stage_number_rows = {row["case"]: row for row in stage_numbers["cases"]}
    stage = read(stage_path)
    baselines = {}
    for case in stage["questions"]:
        row, = (row for row in case["attempts"] if row["variant"] == "stage2b-release")
        flags = stage_number_rows[case["id"]]
        if flags["task_id"] != row["task_id"]:
            raise ValueError("Stage 2B historical number review does not match release")
        baselines[case["id"]] = {
            **{key: row[key] for key in ("task_id", "status", "completion", "model_requests", "tool_calls")},
            "elapsed_ms": round(row["elapsed_seconds"] * 1000), "total_tokens": row["provider_total_tokens"],
            "references": row["citations"], "verified_references": row["verified_citations"],
            "covered": sum(point["covered"] for point in row["point_review"].values()),
            "supported": sum(point["supported"] for point in row["point_review"].values()),
            "numbers": {"paragraphs": flags["paragraphs"],
                        "unlabeled": sum(not flag["labels"] for flag in flags["flags"]),
                        "flagged": [flag for flag in flags["flags"] if flag["missing_numbers"]]},
        }

    results_path = EXTERNAL / "results.json"
    frozen_numbers = {row["id"]: number_summary(row["deterministic"]["numbers"]) for row in load_corpus(results_path)
                      if row["split"] == "holdout" and row["variant"] == "candidate"}
    for case in read(results_path)["cases"]:
        if case["split"] == "holdout":
            row = case["runs"]["candidate"]
            baselines[case["id"]] = {key: row[key] for key in (
                "task_id", "status", "completion", "answer", "evidence", "model_requests",
                "tool_calls", "total_tokens", "elapsed_ms", "references", "verified_references")}
            baselines[case["id"]]["numbers"] = frozen_numbers[case["id"]]
    return baselines, stage["dataset_sha256"], {
        "stage2b_release": digest(stage_path), "stage2b_numbers": digest(stage_number_path),
        "holdout_candidate": digest(results_path), "holdout_excerpts": digest(EXTERNAL / "judge-excerpts.jsonl"),
    }


def quality_counts(reviews):
    return {
        "answers": dict(Counter(row["answer"] for row in reviews)),
        "evidence_sufficient": sum(row.get("evidence") is True for row in reviews),
        "fully_supported_answers": sum(row["answer"] == "full" and row.get("evidence") is True for row in reviews),
    }


def rollup(rows):
    totals = {key: sum(row[key] or 0 for row in rows) for key in (
        "model_requests", "tool_calls", "elapsed_ms", "references", "verified_references")}
    tokens = [row["total_tokens"] for row in rows if row["total_tokens"] is not None]
    return {"n": len(rows), "status": dict(Counter(row["status"] for row in rows)),
            "completion": dict(Counter(row["completion"] or "unpublished" for row in rows)),
            **totals, "total_tokens": sum(tokens) if tokens else None,
            "flagged_numeric_paragraphs": sum(len(row["numbers"]["flagged"]) for row in rows if row["numbers"]),
            "reviewed_paragraphs": sum(row["numbers"]["paragraphs"] for row in rows if row["numbers"])}


def point_counts(reviews):
    points = [point for review in reviews for point in review["points"]]
    return {"covered": sum(point["coverage"] == "covered" for point in points),
            "supported": sum(point["faithfulness"] == "supported" for point in points), "total": len(points)}


def agreement(pairs):
    pairs = [(judge, review) for judge, review in pairs if judge]
    return {"evaluated": len(pairs),
            "answer": sum(a["answer"] == b["answer"] for a, b in pairs),
            "evidence": sum(a["evidence"] == b["evidence"] for a, b in pairs),
            "both": sum((a["answer"], a["evidence"]) == (b["answer"], b["evidence"]) for a, b in pairs)}


def aggregate(cases):
    groups = {"stage2b": {"stage2b"}, "holdout": set(TRACKS), **{track: {track} for track in TRACKS}}
    totals = {}
    for name, tracks in groups.items():
        selected = [case for case in cases if case["track"] in tracks]
        pi = [case["pi"] for case in selected]
        primary = [case["attempts"][0] for case in selected]
        attempts = [attempt for case in selected for attempt in case["attempts"]]
        final_quality = [case["original_review"] for case in selected]
        supplemental_quality = [case["attempts"][-1].get("original_review", case["original_review"]) for case in selected]
        grades = [attempt.get("judge") for attempt in primary]
        pairs = list(zip(grades, final_quality, strict=True))
        supplement_pairs = [(attempt.get("judge"), attempt["original_review"]) for case in selected
                            for attempt in case["attempts"][1:]]
        graph = [attempt["guardrails"] for attempt in primary]
        judge_attempts = [request for attempt in attempts for request in attempt.get("judge_attempts", [])]
        judge_tokens = [(request["usage"] or {}).get("total_tokens") for request in judge_attempts]
        totals[name] = {
            "pi": rollup(pi), "langgraph": rollup(primary), "all_langgraph_attempts": rollup(attempts),
            "judge": quality_counts([g for g in grades if g]),
            "judge_reports": sum(g is not None for g in grades),
            "judge_all_published_reports": sum(attempt.get("judge") is not None for attempt in attempts),
            "judge_usage": {"requests": len(judge_attempts),
                            "total_tokens": sum(tokens for tokens in judge_tokens if tokens is not None),
                            "requests_with_tokens": sum(tokens is not None for tokens in judge_tokens)},
            "langgraph_token_reporting": {
                "primary": sum(row["token_reporting_requests"] for row in primary),
                "all_attempts": sum(row["token_reporting_requests"] for row in attempts),
            },
            "original_review": quality_counts(final_quality),
            "original_review_after_supplements": quality_counts(supplemental_quality),
            "judge_agreement": agreement(pairs),
            "judge_agreement_all_published": agreement(pairs + supplement_pairs),
            "langgraph_guardrails": {key: sum(len(item[key]) for item in graph) for key in (
                "breaker", "final_round", "verify_report", "repair_report", "compact_context")},
        }
        result = totals[name]
        result["langgraph_guardrails"].update(
            targeted_repairs=sum(event["reason"] == "targeted_revision" for item in graph for event in item["repair_report"]),
            pruned_numeric_paragraphs=sum(item["pruned_numeric_paragraphs"] for item in graph),
        )
        if name == "stage2b":
            result["pi_points"] = {key: sum(row[key] for row in pi) for key in ("covered", "supported")}
            result["langgraph_points"] = point_counts(final_quality)
            result["langgraph_points_after_supplements"] = point_counts(supplemental_quality)
            result["judge_points"] = point_counts([grade for grade in grades if grade])
        else:
            result["pi_quality"] = quality_counts(pi)
    return totals


def summarize(directory):
    baselines, stage_digest, hashes = frozen_baselines()
    stage = read(directory / "stage2b.json")
    if stage["dataset_sha256"] != stage_digest:
        raise ValueError("Stage 2B capture uses different inputs from the frozen baseline")
    datasets = validate_inputs(directory, stage)
    cases = load_cases(directory)
    check_captures([attempt for case in cases for attempt in case[-1]], "both benchmarks")
    judged = read(directory / "judge.json")
    if judged["model"] != "gpt-6.2-sol":
        raise ValueError("Unexpected Judge model")
    by_task = {row["report"]: row for row in judged["rows"]}
    published = {attempt["task_id"] for case in cases for attempt in case[-1] if report_for(attempt)}
    if set(by_task) != published or len(by_task) != len(judged["rows"]) or any(
        row["error"] or not row["judge"] for row in by_task.values()
    ):
        raise ValueError("Judge must have one valid grade per published attempt")
    live = read(directory / "live-readback.json")
    if set(live) != {attempt["task_id"] for case in cases for attempt in case[-1]}:
        raise ValueError("Live validation is missing task receipts")
    reviews = {key: value for track in ("stage2b", *TRACKS)
               for key, value in read(directory / f"final-{track}.json").items()}
    supplements = {key: value for path in directory.glob("final-*-retry.json")
                   for key, value in read(path).items()}
    rows = []
    for identifier, track, _, points, attempts in cases:
        if not attempts:
            raise ValueError(f"No primary attempt for {identifier}")
        if len(attempts) > 2 or len(attempts) == 2 and report_for(attempts[0]):
            raise ValueError(f"Unexpected supplemental attempt for {identifier}")
        review = reviews[identifier]
        receipts = [attempt_summary(attempt, by_task) for attempt in attempts]
        for receipt in receipts:
            readback = live[receipt["task_id"]]
            if receipt["elapsed_ms"] != readback["usage"]["elapsed_ms"]:
                raise ValueError(f"Elapsed time differs from API readback for {receipt['task_id']}")
            if receipt["numbers"] is not None and receipt["numbers"] != number_summary(readback["report_review"]):
                raise ValueError(f"Paragraph review differs from API readback for {receipt['task_id']}")
        for receipt, grade in zip(receipts, [review] + ([supplements[identifier]] if len(receipts) == 2 else []),
                                  strict=True):
            validate_review(grade, points, receipt)
        if len(receipts) == 2:
            receipts[1]["original_review"] = supplements[identifier]
        rows.append({"id": identifier, "track": track, "pi": baselines[identifier], "original_review": review,
                     "attempts": receipts})
    return {"schema_version": 1, "service_revision": (directory / "identity").read_text().splitlines()[3],
            "started_at": stage["started_at"], "runner": "langgraph", "model": "deepseek-flash",
            "judge_model": judged["model"], "baseline_sha256": hashes, "stage2b_dataset_sha256": stage_digest,
            "holdout_dataset_sha256": datasets,
            "cases": rows, "totals": aggregate(rows)}


def validate_review(grade, points, receipt):
    expected = [point["id"] for point in points]
    if sorted(expected) != sorted(point["id"] for point in grade["points"]):
        raise ValueError(f"Original review coverage does not match gold for {receipt['task_id']}")
    if grade["answer"] not in {"full", "partial", "incorrect"} or type(grade["evidence"]) is not bool:
        raise ValueError(f"Invalid review verdict for {receipt['task_id']}")
    if not receipt["report_sha256"] and (grade["answer"] != "incorrect" or grade["evidence"]):
        raise ValueError(f"No published answer for {receipt['task_id']}")
    labels = set(receipt.get("labels", []))
    if any(set(point["labels"]) - labels for point in grade["points"]):
        raise ValueError(f"Original review references an unknown citation for {receipt['task_id']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--judge", action="store_true")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--retry-failed-judge", action="store_true")
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--summary", type=Path)
    parser.add_argument("--verify-live", action="store_true")
    args = parser.parse_args()
    directory = args.directory.resolve()
    if not directory.is_relative_to(ROOT / "artifacts"):
        parser.error("Run directory must be inside artifacts/")
    if not args.judge and not args.summary and not args.verify_live:
        parser.error("Choose --judge, --summary or --verify-live")
    if args.offline and args.retry_failed_judge:
        parser.error("Offline Judge replay cannot retry network requests")
    status = judge(directory, args.jobs, args.offline, args.retry_failed_judge) if args.judge else 0
    if args.verify_live:
        capture_live(directory)
    if args.summary:
        atomic_json(args.summary, summarize(directory))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
