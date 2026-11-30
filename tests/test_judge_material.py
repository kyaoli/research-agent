import json
from pathlib import Path

import pytest

from evaluation.external.judge_material import (
    EXCERPTS_NAME,
    checked_citations,
    load_corpus,
    raw_excerpts,
    released_excerpts,
)


EXTERNAL = Path(__file__).resolve().parents[1] / 'evaluation' / 'external'


def test_released_corpus_preserves_the_blinding_boundary_and_the_existing_checks():
    rows = load_corpus(EXTERNAL / 'results.json')
    assert len(rows) == 28
    assert len({(row['id'], row['variant']) for row in rows}) == 28
    assert sum(row['deterministic']['citations']['verified'] for row in rows) == 337
    assert any(paragraph['missing_numbers'] for row in rows for paragraph in row['deterministic']['numbers'])
    for row in rows:
        assert set(row['material']) == {'question', 'gold', 'gold_mode', 'markdown', 'excerpts'}
        assert row['material']['markdown'] == (EXTERNAL / row['report']).read_bytes().decode('utf-8')
        assert all(set(point) == {'id', 'criterion'} for point in row['material']['gold'])
        assert len(row['material']['excerpts']) == row['deterministic']['citations']['total']
    templates = [row for row in rows if row['is_missing_evidence_template']]
    assert [(row['id'], row['variant']) for row in templates] == [
        ('community-so-25943274', 'baseline'), ('community-so-25943274', 'candidate'),
    ]
    assert all(row['deterministic']['numbers'] == [] for row in templates)


def test_qasper_keeps_distinct_annotations_without_their_evidence_passages():
    rows = load_corpus(EXTERNAL / 'results.json')
    preferred = {row['id']: row['material'] for row in rows if row['variant'] == 'baseline'}
    unanswerable = preferred['44497509fdf5e87cff05cdcbe254fbd288d857ad']
    assert unanswerable['gold_mode'] == 'alternatives'
    assert unanswerable['gold'] == [
        {'id': 'annotation-1', 'criterion': 'The requested answer cannot be determined from the paper.'},
    ]
    contradictory = preferred['7705dd04acedaefee30d8b2c9978537afb2040dc']
    assert [point['criterion'] for point in contradictory['gold']] == [
        'None', 'Word-level Memory Neural Networks (MemNNs) proposed in Bordes et al. (2015)',
    ]
    assert preferred['community-so-59073556']['gold_mode'] == 'required'


def test_rejects_duplicate_releases_and_unexpected_citation_fields(tmp_path):
    first = (EXTERNAL / EXCERPTS_NAME).read_text(encoding='utf-8').splitlines()[0]
    release = tmp_path / EXCERPTS_NAME
    release.write_text(f'{first}\n{first}\n', encoding='utf-8')
    with pytest.raises(ValueError, match='Duplicate excerpt'):
        released_excerpts(release)

    record = json.loads(first)
    grade = {'references': len(record['excerpts']), 'verified_references': len(record['excerpts'])}
    record['excerpts'][0]['task_id'] = 'internal-only'
    with pytest.raises(ValueError, match='Unexpected citation fields'):
        checked_citations(record['report'], grade, record['excerpts'], record['checks'])


def test_raw_captures_must_match_report_identity_and_snapshot(tmp_path):
    case = {'id': 'q', 'track': 'qasper', 'split': 'diagnostic', 'question': 'Question?'}
    grade = {'raw': 'q.json', 'task_id': 't', 'completion': 'complete'}
    citation = {'label': 'E1', 'evidence_id': 'ev', 'source_kind': 'document', 'source_id': 'doc',
                'snapshot_id': 'hash', 'locators': [{'paragraph': 1}], 'document_id': 'doc',
                'file_url': '/private-file', 'text': 'quoted'}
    report = {'markdown': 'A report', 'completion': 'complete', 'citations': [citation]}
    raw = {'case': {**case, 'web_urls': []}, 'task_id': 't', 'task': {'id': 't'},
           'collected_at': '2026-11-22T00:00:00Z', 'request': {'question': 'Question?'},
           'result': {'report': report}, 'citation_checks': [
               {'label': 'E1', 'evidence_id': 'ev', 'endpoint_status': 200, 'in_scope': True,
                'delivered_to_model': True, 'locator_matches': True, 'excerpt_occurs_in_snapshot': True,
                'snapshot': {**citation, 'text': 'A quoted passage'}},
           ]}
    capture = tmp_path / grade['raw']
    capture.write_text(json.dumps(raw), encoding='utf-8')
    excerpts, checks = raw_excerpts(tmp_path, case, grade, 'A report')
    assert excerpts == [{'label': 'E1', 'locators': [{'paragraph': 1}], 'text': 'quoted'}]
    assert checks[0]['excerpt_occurs_in_snapshot'] is True
    assert 'snapshot' not in checks[0]

    raw['citation_checks'][0]['snapshot']['text'] = 'A different passage'
    capture.write_text(json.dumps(raw), encoding='utf-8')
    with pytest.raises(ValueError, match='Citation snapshot differs'):
        raw_excerpts(tmp_path, case, grade, 'A report')

    raw['request']['question'] = 'A different question?'
    capture.write_text(json.dumps(raw), encoding='utf-8')
    with pytest.raises(ValueError, match='Capture identity differs'):
        raw_excerpts(tmp_path, case, grade, 'A report')
