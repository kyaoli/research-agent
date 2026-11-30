"""Prepare blinded report pairs and aggregate their independently recorded grades."""

import argparse
import hashlib
import json
import os
import secrets
from collections import Counter
from pathlib import Path


HERE = Path(__file__).resolve().parent
TRACKS = ('qasper', 'community')
SPLITS = ('diagnostic', 'holdout')
VARIANTS = ('baseline', 'candidate')
CHECKS = ('in_scope', 'delivered_to_model', 'locator_matches', 'excerpt_occurs_in_snapshot')


def read(path):
    return json.loads(path.read_bytes())


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')


def secret(root):
    path = root / 'reviews' / 'blind.key'
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        try:
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as stream:
                stream.write(secrets.token_bytes(32))
        except FileExistsError:
            pass
    key = path.read_bytes()
    if len(key) != 32:
        raise ValueError('The private review key is incomplete')
    return key


def pair_order(key, identifier):
    bit = hashlib.blake2b(identifier.encode(), key=key, digest_size=1).digest()[0] % 2
    return dict(zip(('A', 'B'), VARIANTS if not bit else reversed(VARIANTS), strict=True))


def read_pair(root, track, split, case):
    pair = {}
    fingerprints = set()
    for variant in VARIANTS:
        directory = root / 'runs' / track / variant / split
        run = read(directory / 'run.json')
        fingerprints.add(run['dataset_sha256'])
        row = read(directory / (case['id'] + '.json'))
        if not row.get('collected_at') or row['case']['id'] != case['id']:
            raise ValueError(f"Incomplete result for {track}/{variant}/{case['id']}")
        pair[variant] = (run, row)
    if len(fingerprints) != 1 or len({r['request']['question'] for _, r in pair.values()}) != 1:
        raise ValueError(f"Changed case inputs: {case['id']}")
    return pair


def review_material(row):
    report = (row.get('result') or {}).get('report') or {}
    excerpts = [{k: c[k] for k in ('label', 'filename', 'url', 'locators', 'text') if c.get(k)}
                for c in report.get('citations', [])]
    return {'markdown': report.get('markdown'), 'excerpts': excerpts}


def packets(root, track, split):
    key = secret(root)
    for case in read(HERE / track / split / 'cases.json'):
        pair = read_pair(root, track, split, case)
        answers = {slot: review_material(pair[variant][1]) for slot, variant in pair_order(key, case['id']).items()}
        write(root / 'reviews' / 'packets' / split / track / (case['id'] + '.json'),
              {'id': case['id'], 'question': case['question'], 'answers': answers})


def scored(run, row, grade):
    if grade.get('answer') not in ('full', 'partial', 'incorrect') or type(grade.get('evidence')) is not bool:
        raise ValueError('Each grade needs an answer category and a separate evidence verdict')
    if not grade.get('reason') or not grade.get('source_check') or not isinstance(grade.get('labels'), list):
        raise ValueError('Each grade needs an explanation, a source check and cited labels')
    report = (row.get('result') or {}).get('report') or {}
    if not report.get('markdown') and (grade['answer'] != 'incorrect' or grade['evidence']):
        raise ValueError('An unpublished answer cannot receive credit')
    citations = {c['label'] for c in report.get('citations', [])}
    if set(grade['labels']) - citations:
        raise ValueError(f"Score cites nonexistent labels for task {row['task_id']}")
    checks = row['citation_checks']
    if {c['label'] for c in checks} != citations:
        raise ValueError(f"Citation checks differ from the published report for {row['task_id']}")
    verified = sum(c['endpoint_status'] == 200 and all(c[k] for k in CHECKS) for c in checks)
    metrics = row['metrics']
    return {'task_id': row['task_id'], 'service_revision': run['service_revision'],
            'status': row['status'], 'error': row.get('error'), 'completion': report.get('completion'),
            'report_sha256': hashlib.sha256(report['markdown'].encode()).hexdigest() if report.get('markdown') else None,
            'model_requests': metrics['model_requests'], 'tool_calls': metrics['tool_calls'],
            'elapsed_ms': metrics['elapsed_ms'], 'total_tokens': metrics['trace_usage']['total_tokens']['observed_total'],
            'references': len(checks), 'verified_references': verified, **grade}


def totals_for(rows):
    return {
        'n': len(rows),
        'answers': dict(Counter(r['answer'] for r in rows)),
        'published': sum(r['report_sha256'] is not None for r in rows),
        'complete': sum(r['completion'] == 'complete' for r in rows),
        'evidence_sufficient': sum(r['evidence'] for r in rows),
        'fully_supported_answers': sum(r['evidence'] and r['answer'] == 'full' for r in rows),
        'model_requests': sum(r['model_requests'] for r in rows),
        'tool_calls': sum(r['tool_calls'] for r in rows),
        'total_tokens': sum(r['total_tokens'] for r in rows),
        'verified_references': sum(r['verified_references'] for r in rows),
        'references': sum(r['references'] for r in rows),
    }


def release_report(directory, track, split, identifier, variant, row):
    report = (row.get('result') or {}).get('report') or {}
    if not report.get('markdown'):
        return None
    relative = Path('reports') / track / split / f'{identifier}-{variant}.md'
    path = directory / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(report['markdown'].encode())
    return str(relative)


def summary(root, directory):
    key = secret(root)
    cases, totals = [], {}
    for track in TRACKS:
        for split in SPLITS:
            grades = read(root / 'reviews' / 'grades' / f'{track}-{split}.json')
            source = read(HERE / track / split / 'cases.json')
            if set(grades) != {c['id'] for c in source}:
                raise ValueError(f'Incomplete {track}/{split} grades')
            for case in source:
                identifier = case['id']
                pair = read_pair(root, track, split, case)
                outcomes = {}
                for slot, variant in pair_order(key, identifier).items():
                    run, row = pair[variant]
                    score = scored(run, row, grades[identifier][slot])
                    score['report'] = release_report(directory, track, split, identifier, variant, row)
                    score['raw'] = f'runs/{track}/{variant}/{split}/{identifier}.json'
                    outcomes[variant] = score
                cases.append({'id': identifier, 'track': track, 'split': split, 'question': case['question'],
                              'source_url': case['source_url'], 'runs': outcomes})
            for variant in VARIANTS:
                rows = [r['runs'][variant] for r in cases if r['track'] == track and r['split'] == split]
                totals[f'{track}/{split}/{variant}'] = totals_for(rows)
    return {'totals': totals, 'cases': cases}


def verify_release(path):
    data = read(path)
    checked = 0
    for track in TRACKS:
        for split in SPLITS:
            expected = [case['id'] for case in read(HERE / track / split / 'cases.json')]
            cases = [c for c in data['cases'] if c['track'] == track and c['split'] == split]
            if sorted(expected) != sorted(c['id'] for c in cases):
                raise ValueError(f'Missing, duplicate or unexpected case in {track}/{split}')
            for variant in VARIANTS:
                rows = [case['runs'][variant] for case in cases]
                if totals_for(rows) != data['totals'][f'{track}/{split}/{variant}']:
                    raise ValueError(f'Inconsistent totals in {track}/{split}/{variant}')
                for row in rows:
                    if row['report']:
                        body = (path.parent / row['report']).read_bytes()
                        if hashlib.sha256(body).hexdigest() != row['report_sha256']:
                            raise ValueError(f"Changed report text: {row['report']}")
                        checked += 1
                    elif row['report_sha256'] or row['answer'] != 'incorrect' or row['evidence']:
                        raise ValueError('Missing published output must score zero')
    return checked


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('action', choices=('packets', 'summary', 'verify'))
    p.add_argument('--artifacts', type=Path, default=HERE.parents[1] / 'artifacts/external-eval')
    p.add_argument('--track', choices=TRACKS)
    p.add_argument('--split', choices=SPLITS)
    p.add_argument('--output', type=Path)
    args = p.parse_args()
    if args.action == 'packets':
        if not args.track or not args.split:
            p.error('Specify --track and --split for the reports to blind')
        packets(args.artifacts, args.track, args.split)
    elif args.action == 'summary':
        if not args.output:
            p.error('Specify --output for the scored cases and totals')
        write(args.output, summary(args.artifacts, args.output.parent))
    else:
        print(f"Verified {verify_release(args.output or HERE / 'results.json')} published reports and all case totals.")
