import pytest

from evaluation.external.judge_stats import agreement, compare_grades, summarize


def grade(answer, evidence):
    return {'answer': answer, 'evidence': evidence}


def row(identifier, historical, judge, *, track='community', split='holdout',
        variant='candidate', cached=False, attempts=(), template=False):
    return {
        'id': identifier, 'track': track, 'split': split, 'variant': variant,
        'historical': historical, 'judge': judge, 'cached': cached, 'attempts': attempts,
        'is_missing_evidence_template': template,
    }


def test_multiclass_confusion_matrix_and_kappa():
    result = agreement(['full', 'full', 'partial', 'incorrect'],
                       ['full', 'partial', 'partial', 'incorrect'],
                       ['full', 'partial', 'incorrect'])
    assert result == {
        'n': 4, 'matches': 3, 'exact': 0.75, 'kappa': pytest.approx(7 / 11),
        'labels': ['full', 'partial', 'incorrect'],
        'matrix': [[1, 1, 0], [0, 1, 0], [0, 0, 1]],
    }


def test_negative_and_undefined_kappa():
    assert agreement([True, False], [False, True], [False, True])['kappa'] == -1
    unanimous = agreement([False, False], [False, False], [False, True])
    assert unanimous['exact'] == 1
    assert unanimous['kappa'] is None
    empty = agreement([], [], [False, True])
    assert empty['exact'] is None
    assert empty['kappa'] is None
    assert empty['matrix'] == [[0, 0], [0, 0]]


@pytest.mark.parametrize(('reference', 'observed', 'labels'), [
    (['a'], ['a', 'a'], ['a']),
    (['a'], ['b'], ['a']),
    (['a'], ['a'], ['a', 'a']),
    ([], [], []),
])
def test_agreement_rejects_bad_pairing_and_labels(reference, observed, labels):
    with pytest.raises(ValueError):
        agreement(reference, observed, labels)


def test_binary_projections_and_joint_grade_criteria():
    actual = compare_grades(
        [grade('full', True), grade('partial', False), grade('incorrect', False), grade('full', False)],
        [grade('full', False), grade('incorrect', False), grade('incorrect', False), grade('partial', False)],
    )
    assert actual['answer']['matches'] == 2
    assert actual['answer_full']['matrix'] == [[2, 0], [1, 1]]
    assert actual['answer_full']['kappa'] == 0.5
    assert actual['evidence']['matrix'] == [[3, 0], [1, 0]]
    assert actual['evidence']['kappa'] == 0
    assert actual['fully_supported']['matrix'] == [[3, 0], [1, 0]]
    assert actual['joint_exact']['matches'] == 1
    assert actual['joint_exact']['matrix'][1][0] == 1  # full/true graded as full/false


def test_summary_preserves_errors_mismatches_flags_and_observed_usage():
    rows = [
        row('docker', grade('incorrect', False), grade('partial', False), cached=True, template=True,
            attempts=[{'status': 'invalid_grade', 'elapsed_ms': 6, 'usage': {
                'prompt_tokens': 100, 'completion_tokens': 25, 'total_tokens': 125,
                'prompt_tokens_details': {'cached_tokens': 10},
                'completion_tokens_details': {'reasoning_tokens': 20},
            }}, {'status': 'ok', 'elapsed_ms': 8, 'usage': {
                'prompt_tokens': 100, 'completion_tokens': 20, 'total_tokens': 120,
                'prompt_cache_hit_tokens': 90, 'prompt_cache_miss_tokens': 10,
            }}]),
        row('kafka', grade('partial', False), {
            **grade('full', True), 'flags': [{'kind': 'overreach'}, {'kind': 'overreach'}],
        }, attempts=[{'status': 'ok', 'elapsed_ms': 10, 'usage': {'prompt_tokens': 50}}]),
        row('paper', grade('full', True), None, track='qasper', split='diagnostic',
            attempts=[{'status': 'timeout', 'elapsed_ms': 12, 'usage': None}]),
        row('kafka', grade('partial', False), grade('partial', False), variant='baseline'),
    ]
    actual = summarize(rows)

    assert actual['coverage'] == {'reports': 4, 'graded': 3, 'ungraded': 1, 'cached': 1}
    assert actual['agreement']['joint_exact']['matches'] == 1
    assert actual['agreement']['evidence']['matrix'] == [[2, 1], [0, 0]]
    assert actual['by_track']['qasper']['agreement']['answer']['n'] == 0
    assert actual['by_split']['holdout']['coverage']['reports'] == 3
    assert actual['by_variant']['baseline']['agreement']['answer']['exact'] == 1
    assert actual['flagged_reports'] == {'overreach': 1}
    assert actual['mismatches'][0]['types'] == [
        'answer_overgraded', 'historical_incorrect_credited', 'missing_evidence_template_credited',
    ]
    assert actual['mismatches'][1]['types'] == [
        'answer_overgraded', 'false_full', 'false_evidence_sufficient',
    ]
    assert actual['mismatch_counts']['answer_overgraded'] == 2
    assert actual['usage'] == {
        'attempts': 4,
        'attempts_by_status': {'invalid_grade': 1, 'ok': 2, 'timeout': 1},
        'elapsed_ms_total': 36,
        'elapsed_ms_median': 9,
        'tokens': {
            'prompt_tokens': {'observed_total': 250, 'attempts_observed': 3},
            'completion_tokens': {'observed_total': 45, 'attempts_observed': 2},
            'total_tokens': {'observed_total': 245, 'attempts_observed': 2},
            'cached_prompt_tokens': {'observed_total': 100, 'attempts_observed': 2},
            'uncached_prompt_tokens': {'observed_total': 100, 'attempts_observed': 2},
            'reasoning_tokens': {'observed_total': 20, 'attempts_observed': 1},
        },
    }


def test_empty_summary_and_duplicate_reports():
    actual = summarize([])
    assert actual['coverage']['reports'] == 0
    assert actual['usage']['tokens']['total_tokens']['observed_total'] is None
    assert actual['usage']['elapsed_ms_median'] is None
    case = row('case', grade('full', True), None)
    with pytest.raises(ValueError, match='Duplicate report'):
        summarize([case, case])
