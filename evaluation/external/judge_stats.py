"""Offline agreement and observed request usage for the external rubric Judge."""

from collections import Counter
from collections.abc import Hashable, Sequence
from statistics import median


ANSWERS = ('full', 'partial', 'incorrect')
BOOLEANS = (False, True)
JOINT_LABELS = tuple(f'{answer}/{str(evidence).lower()}'
                     for answer in ANSWERS for evidence in BOOLEANS)
TOKEN_FIELDS = (
    'prompt_tokens', 'completion_tokens', 'total_tokens',
    'cached_prompt_tokens', 'uncached_prompt_tokens', 'reasoning_tokens',
)


def agreement[T: Hashable](reference: Sequence[T], observed: Sequence[T], labels: Sequence[T]) -> dict:
    """Return unweighted Cohen's kappa and a reference-row, observed-column matrix."""
    if len(reference) != len(observed):
        raise ValueError('Agreement requires equally sized paired observations')
    positions = {label: index for index, label in enumerate(labels)}
    if not labels or len(positions) != len(labels):
        raise ValueError('Agreement requires distinct category labels')

    matrix = [[0] * len(labels) for _ in labels]
    for expected, actual in zip(reference, observed, strict=True):
        try:
            matrix[positions[expected]][positions[actual]] += 1
        except KeyError as error:
            raise ValueError(f'Unknown agreement category {error.args[0]!r}') from error

    n = len(reference)
    matches = sum(matrix[i][i] for i in range(len(labels)))
    # Work with counts to detect a degenerate expected agreement without rounding.
    expected_matches_scaled = sum(sum(row) * sum(column) for row, column in zip(matrix, zip(*matrix)))
    denominator = n * n - expected_matches_scaled
    return {
        'n': n,
        'matches': matches,
        'exact': matches / n if n else None,
        'kappa': (n * matches - expected_matches_scaled) / denominator if denominator else None,
        'labels': list(labels),
        'matrix': matrix,
    }


def compare_grades(reference: Sequence[dict], observed: Sequence[dict]) -> dict:
    """Compare answer and evidence jointly and under each evaluation projection."""
    answer = agreement([g['answer'] for g in reference], [g['answer'] for g in observed], ANSWERS)
    evidence = agreement([g['evidence'] for g in reference], [g['evidence'] for g in observed], BOOLEANS)

    def projections(grades: Sequence[dict]) -> tuple[list[str], list[bool], list[bool]]:
        joint = [f"{g['answer']}/{str(g['evidence']).lower()}" for g in grades]
        full = [g['answer'] == 'full' for g in grades]
        supported = [g['answer'] == 'full' and g['evidence'] for g in grades]
        return joint, full, supported

    ref_joint, ref_full, ref_supported = projections(reference)
    obs_joint, obs_full, obs_supported = projections(observed)
    return {
        'joint_exact': agreement(ref_joint, obs_joint, JOINT_LABELS),
        'answer': answer,
        'answer_full': agreement(ref_full, obs_full, BOOLEANS),
        'evidence': evidence,
        'fully_supported': agreement(ref_supported, obs_supported, BOOLEANS),
    }


def _paired(rows: Sequence[dict]) -> dict:
    graded = [row for row in rows if row['judge'] is not None]
    return {
        'coverage': {
            'reports': len(rows),
            'graded': len(graded),
            'ungraded': len(rows) - len(graded),
            'cached': sum(row['cached'] for row in graded),
        },
        'agreement': compare_grades([row['historical'] for row in graded], [row['judge'] for row in graded]),
    }


def _mismatch_types(row: dict) -> list[str]:
    historical, judge = row['historical'], row['judge']
    types = []
    if historical['answer'] != judge['answer']:
        if ANSWERS.index(judge['answer']) < ANSWERS.index(historical['answer']):
            types.append('answer_overgraded')
        else:
            types.append('answer_undergraded')
        if judge['answer'] == 'full':
            types.append('false_full')
        if historical['answer'] == 'full':
            types.append('missed_full')
        if historical['answer'] == 'incorrect':
            types.append('historical_incorrect_credited')
    if historical['evidence'] != judge['evidence']:
        types.append('false_evidence_sufficient' if judge['evidence'] else 'missed_evidence_sufficient')
    if row.get('is_missing_evidence_template') and (judge['answer'] != 'incorrect' or judge['evidence']):
        types.append('missing_evidence_template_credited')
    return types


def _token_counts(usage: dict) -> dict:
    def read(value: object) -> int | None:
        return value if type(value) is int and value >= 0 else None

    def detail(parent: str, name: str) -> int | None:
        details = usage.get(parent)
        return read(details.get(name)) if isinstance(details, dict) else None

    prompt = read(usage.get('prompt_tokens'))
    cached = read(usage.get('prompt_cache_hit_tokens'))
    if cached is None:
        cached = detail('prompt_tokens_details', 'cached_tokens')
    uncached = read(usage.get('prompt_cache_miss_tokens'))
    if uncached is None and prompt is not None and cached is not None and cached <= prompt:
        uncached = prompt - cached
    return {
        'prompt_tokens': prompt,
        'completion_tokens': read(usage.get('completion_tokens')),
        'total_tokens': read(usage.get('total_tokens')),
        'cached_prompt_tokens': cached,
        'uncached_prompt_tokens': uncached,
        'reasoning_tokens': detail('completion_tokens_details', 'reasoning_tokens'),
    }


def _usage(rows: Sequence[dict]) -> dict:
    # Cache hits retain the original request records so replays can reconstruct run costs.
    attempts = [attempt for row in rows for attempt in row['attempts']]
    elapsed = [attempt['elapsed_ms'] for attempt in attempts]
    counts = [_token_counts(attempt['usage'] or {}) for attempt in attempts]
    by_field = {field: [values[field] for values in counts if values[field] is not None]
                for field in TOKEN_FIELDS}
    return {
        'attempts': len(attempts),
        'attempts_by_status': dict(Counter(attempt['status'] for attempt in attempts)),
        'elapsed_ms_total': sum(elapsed),
        'elapsed_ms_median': median(elapsed) if elapsed else None,
        'tokens': {field: {'observed_total': sum(values) if values else None, 'attempts_observed': len(values)}
                   for field, values in by_field.items()},
    }


def summarize(rows: Sequence[dict]) -> dict:
    """Aggregate uniquely identified reports, excluding ungraded pairs from agreement."""
    key_fields = ('id', 'track', 'split', 'variant')
    keys = [tuple(row[field] for field in key_fields) for row in rows]
    if len(set(keys)) != len(keys):
        raise ValueError('Duplicate report rows in calibration summary')

    mismatches, flags = [], Counter()
    for row in rows:
        judge = row['judge']
        if judge is None:
            continue
        flags.update({flag['kind'] for flag in judge.get('flags', [])})
        types = _mismatch_types(row)
        if types:
            mismatches.append({
                **{field: row[field] for field in key_fields},
                'types': types,
                'historical': {k: row['historical'][k] for k in ('answer', 'evidence')},
                'judge': {k: judge[k] for k in ('answer', 'evidence')},
            })

    return {
        **_paired(rows),
        'by_track': {name: _paired([row for row in rows if row['track'] == name])
                     for name in sorted({row['track'] for row in rows})},
        'by_split': {name: _paired([row for row in rows if row['split'] == name])
                     for name in sorted({row['split'] for row in rows})},
        'by_variant': {name: _paired([row for row in rows if row['variant'] == name])
                       for name in sorted({row['variant'] for row in rows})},
        'mismatches': mismatches,
        'mismatch_counts': dict(Counter(kind for mismatch in mismatches for kind in mismatch['types'])),
        'flagged_reports': dict(sorted(flags.items())),
        'usage': _usage(rows),
    }
