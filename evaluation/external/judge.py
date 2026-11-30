"""Grade external reports individually and compare with frozen historical grades."""

import argparse
import hashlib
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from research_core.report_review import review_report

from .judge_client import DEFAULT_MODELS, Settings, atomic_json, score
from .judge_material import load_corpus
from .judge_rubric import make_prompt, validate_grade
from .judge_stats import compare_grades, summarize


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
ARTIFACTS = ROOT / "artifacts"
RECEIPTS = HERE / "judge-calibration-receipts.jsonl"


def artifact_path(value):
    path = Path(value).resolve()
    if not path.is_relative_to(ARTIFACTS.resolve()) or path == ARTIFACTS.resolve():
        raise argparse.ArgumentTypeError("Use a path inside the repository's artifacts/ directory")
    return path


def load_rows(args):
    if args.material:
        material = json.loads(args.material.read_text())
        numbers = review_report({"markdown": material["markdown"], "citations": material["excerpts"]})
        return [{
            "id": "standalone",
            "report": args.material.name,
            "historical": None,
            "material": material,
            "deterministic": {"citations": None, "numbers": numbers},
        }]

    rows = load_corpus(args.results, args.captures)
    if args.report:
        report = args.report.resolve()
        rows = [row for row in rows if (args.results.parent / row["report"]).resolve() == report]
        if len(rows) != 1:
            raise ValueError("--report must name one Markdown report in the frozen results")
    return rows


def run_provider(rows, settings, args):
    started = time.monotonic()
    with httpx.Client(timeout=httpx.Timeout(args.timeout, connect=15), trust_env=False) as client:
        def judge_row(row):
            material = row["material"]
            result = score(
                material, settings, args.cache, client,
                record_key=row["report"] if row["historical"] is not None else None,
                offline=args.offline, retry_failed=args.retry_failed, max_attempts=args.attempts,
            )
            print(
                f"{settings.provider} {row['report']}: "
                f"{result['error'] or ('cached' if result['cached'] else 'graded')}",
                file=sys.stderr, flush=True,
            )
            return {**{key: value for key, value in row.items() if key != "material"}, **result}

        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            scored = list(pool.map(judge_row, rows))
    return {
        "model": settings.model,
        "wall_ms": round((time.monotonic() - started) * 1000),
        "summary": None if args.material else summarize(scored),
        "rows": scored,
    }


def compare(providers):
    if len(providers) != 2:
        return None
    left, right = (providers[p]["rows"] for p in ("cpa", "deepseek"))
    aligned = zip(left, right, strict=True)
    pairs = []
    for cpa, ds in aligned:
        if cpa["report"] != ds["report"]:
            raise ValueError("Provider report paths are not aligned")
        if cpa["judge"] is not None and ds["judge"] is not None:
            pairs.append((cpa["judge"], ds["judge"]))
    return compare_grades([cpa for cpa, _ in pairs], [ds for _, ds in pairs])


def prompt_digest(material):
    messages = json.dumps(make_prompt(material), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(messages.encode()).hexdigest()


def replay_receipts(rows, path, names):
    """Recompute calibration from structured verdicts without a provider or private cache."""
    with path.open(encoding="utf-8") as stream:
        manifest = json.loads(next(stream, "{}"))
        index = {}
        for line in stream:
            entry = json.loads(line)
            key = (entry["provider"], entry["report"])
            if key in index:
                raise ValueError(f"Duplicate receipt for {key}")
            index[key] = entry
    expected = {(name, row["report"]) for name in manifest for row in rows}
    if set(index) != expected or not set(names).issubset(manifest):
        raise ValueError("Receipt coverage differs from the selected corpus and providers")
    digests = {row["report"]: prompt_digest(row["material"]) for row in rows}
    runs = {}
    for name in names:
        graded = []
        for row in rows:
            entry = index[name, row["report"]]
            if entry["prompt_sha256"] != digests[row["report"]]:
                raise ValueError(f"Changed prompt input for {row['report']}")
            grade = validate_grade(json.dumps(entry["judge"]), row["material"])
            graded.append({
                **{key: value for key, value in row.items() if key != "material"},
                "judge": grade, "attempts": entry["attempts"], "cached": False, "error": None,
            })
        runs[name] = {**manifest[name], "rows": graded, "summary": summarize(graded)}
    return runs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", choices=(*DEFAULT_MODELS, "both"), required=True)
    parser.add_argument("--model", help="Override the model for a single provider")
    parser.add_argument("--results", type=Path, default=HERE / "results.json")
    parser.add_argument("--captures", type=Path, help="Audit and use the original external run captures")
    single = parser.add_mutually_exclusive_group()
    single.add_argument("--report", type=Path, help="Grade just one of the frozen Markdown reports")
    single.add_argument("--material", type=Path, help="Grade one standalone JSON rubric packet")
    parser.add_argument("--cache", type=artifact_path, default=ARTIFACTS / "judge-calibration/cache")
    parser.add_argument("--output", type=artifact_path, help="Write JSON here instead of standard output")
    parser.add_argument("--offline", action="store_true", help="Require cached responses, with zero API requests")
    parser.add_argument("--receipts", type=Path, nargs="?", const=RECEIPTS,
                        help="Recompute the frozen batch from published structured verdicts with zero API requests")
    parser.add_argument("--retry-failed", action="store_true", help="Allow a new retry budget for failed cache entries")
    parser.add_argument("--attempts", type=int, default=3)
    parser.add_argument("--jobs", type=int, default=1)
    parser.add_argument("--timeout", type=float, default=120)
    args = parser.parse_args()
    if args.model and args.provider == "both":
        parser.error("--model requires a single provider")
    if args.offline and args.retry_failed:
        parser.error("--offline cannot be combined with --retry-failed")
    if args.receipts and (args.report or args.material or args.model or args.retry_failed):
        parser.error("--receipts replays the frozen batch without live model or retry options")
    if args.jobs < 1 or args.attempts < 1 or not 0 < args.timeout < float("inf"):
        parser.error("--jobs, --attempts and --timeout must be positive")
    try:
        rows = load_rows(args)
        names = tuple(DEFAULT_MODELS) if args.provider == "both" else (args.provider,)
        if args.receipts:
            providers = replay_receipts(rows, args.receipts, names)
        else:
            providers = {}
            for provider in names:
                settings = Settings.load(ROOT, provider, args.model, offline=args.offline)
                providers[provider] = run_provider(rows, settings, args)
        result = {
            "providers": providers,
            "between_judges": compare(providers),
        }
        if args.output:
            atomic_json(args.output, result)
        else:
            print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
        return int(any(row["error"] for run in providers.values() for row in run["rows"]))
    except (KeyError, OSError, TypeError, ValueError, httpx.InvalidURL) as exc:
        print(f"Judge run failed: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
