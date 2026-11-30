"""Assemble the judge's blinded inputs from the frozen external evaluation."""

import hashlib
import json
from pathlib import Path

from research_core.report_review import review_report

from .review import CHECKS, SPLITS, TRACKS, VARIANTS, read, review_material, verify_release


EXCERPTS_NAME = 'judge-excerpts.jsonl'
CHECK_FIELDS = ('label', 'endpoint_status', *CHECKS)
HISTORICAL_FIELDS = ('answer', 'evidence', 'reason', 'source_check', 'labels', 'extra_errors')


def case_gold(directory: Path, track: str) -> dict:
    gold = read(directory / 'gold.json')
    if track == 'community':
        return {row['id']: [{key: point[key] for key in ('id', 'criterion')} for point in row['points']]
                for row in gold}

    cases = {}
    for identifier, row in gold.items():
        alternatives = []
        for annotation in row['annotations']:
            answer = annotation['answer']
            if answer['unanswerable']:
                criterion = 'The requested answer cannot be determined from the paper.'
            elif answer['yes_no'] is not None:
                criterion = 'Yes.' if answer['yes_no'] else 'No.'
            elif answer['free_form_answer'].strip():
                criterion = answer['free_form_answer'].strip()
            else:
                criterion = '\n'.join(f'- {span.strip()}' for span in answer['extractive_spans'])
            if not criterion:
                raise ValueError(f'Empty QASPER answer for {identifier}')
            if criterion not in alternatives:
                alternatives.append(criterion)
        cases[identifier] = [{'id': f'annotation-{i}', 'criterion': criterion}
                             for i, criterion in enumerate(alternatives, 1)]
    return cases


def raw_excerpts(root: Path, case: dict, grade: dict, markdown: str) -> tuple[list[dict], list[dict]]:
    row = read(root / grade['raw'])
    raw_case = row['case']
    fields = ('id', 'track', 'split', 'question')
    question = case['question']
    additional = [url for url in raw_case['web_urls'] if url not in question]
    if additional:
        question += '\n\nSources:\n' + '\n'.join(additional)
    if (not row.get('collected_at') or any(raw_case[key] != case[key] for key in fields)
            or row['task_id'] != grade['task_id'] or row['task']['id'] != grade['task_id']
            or row['request']['question'] != question):
        raise ValueError(f"Capture identity differs for {grade['raw']}")

    material = review_material(row)
    report = row['result']['report']
    if material['markdown'] != markdown or report['completion'] != grade['completion']:
        raise ValueError(f"Capture report differs for {grade['raw']}")
    citations = {item['label']: item for item in report['citations']}
    for check in row['citation_checks']:
        citation = citations.get(check['label'])
        snapshot = check['snapshot'] or {}
        if citation is None or check['evidence_id'] != citation['evidence_id']:
            raise ValueError(f"Citation identity differs for {grade['raw']} {check['label']}")
        excerpt = citation['text']
        local_document = citation['source_kind'] == 'document'
        fields = ['evidence_id', 'source_kind', 'source_id', 'snapshot_id', 'locators']
        fields += ['document_id', 'file_url'] if local_document else ['url', 'fetched_at']
        locator_matches = bool(snapshot) and all(citation.get(key) and citation[key] == snapshot.get(key) for key in fields)
        if (check['excerpt_occurs_in_snapshot'] != (bool(excerpt) and excerpt in snapshot.get('text', ''))
                or check['locator_matches'] != locator_matches):
            raise ValueError(f"Citation snapshot differs for {grade['raw']} {check['label']}")
    return material['excerpts'], [{key: check[key] for key in CHECK_FIELDS} for check in row['citation_checks']]


def released_excerpts(path: Path) -> dict:
    rows = {}
    with path.open(encoding='utf-8') as stream:
        for line in stream:
            row = json.loads(line)
            report = row['report']
            if report in rows:
                raise ValueError(f'Duplicate excerpt record for {report}')
            rows[report] = row
    return rows


def checked_citations(report: str, grade: dict, excerpts: list[dict], checks: list[dict]) -> dict:
    labels = {citation['label'] for citation in excerpts}
    if (labels != {check['label'] for check in checks} or len(labels) != len(excerpts)
            or len(labels) != len(checks) or len(labels) != grade['references']):
        raise ValueError(f'Citation labels or count differ for {report}')
    for citation in excerpts:
        if (set(citation) - {'label', 'filename', 'url', 'locators', 'text'}
                or not isinstance(citation.get('text'), str) or not citation['text']):
            raise ValueError(f'Unexpected citation fields or missing excerpt for {report}')
    if any(set(check) != set(CHECK_FIELDS) or type(check['endpoint_status']) is not int
           or any(type(check[key]) is not bool for key in CHECKS) for check in checks):
        raise ValueError(f'Invalid citation check for {report}')
    verified = sum(check['endpoint_status'] == 200 and all(check[key] for key in CHECKS) for check in checks)
    if verified != grade['verified_references']:
        raise ValueError(f'Citation verification count differs for {report}')
    return {'total': len(checks), 'verified': verified, 'checks': checks}


def load_corpus(results_path: Path, captures_root: Path | None = None) -> list[dict]:
    """Load released excerpts by default, or recheck them against local captures."""
    verify_release(results_path)
    directory = results_path.parent
    gold = {(track, split): case_gold(directory / track / split, track)
            for track in TRACKS for split in SPLITS}
    released = released_excerpts(directory / EXCERPTS_NAME) if captures_root is None else None
    rows = []
    for case in read(results_path)['cases']:
        track, split, identifier = case['track'], case['split'], case['id']
        points = gold[track, split][identifier]
        for variant in VARIANTS:
            grade = case['runs'][variant]
            report = grade['report']
            if not report:
                raise ValueError(f'No published report for {identifier}/{variant}')
            report_path = directory / report
            markdown = report_path.read_bytes().decode('utf-8')
            if captures_root is None:
                record = released.pop(report, None)
                if record is None or grade['report_sha256'] != record['report_sha256']:
                    raise ValueError(f'Missing or mismatched excerpts for {report}')
                excerpts, checks = record['excerpts'], record['checks']
            else:
                excerpts, checks = raw_excerpts(captures_root, case, grade, markdown)
            citations = checked_citations(report, grade, excerpts, checks)
            # Match the frozen report template's two fixed markers. Free-form abstentions can be valid answers.
            template = (not excerpts and markdown.startswith('# 部分研究成果\n')
                        and '## 主要发现\n\n目前没有可发布的综合发现。' in markdown)
            number_input = {'markdown': markdown, 'citations': excerpts, 'completion': grade['completion'],
                            'reason': 'Missing evidence' if template else None}
            rows.append({'id': identifier, 'track': track, 'split': split, 'variant': variant, 'report': report,
                         'is_missing_evidence_template': template,
                         'material': {'question': case['question'], 'gold': points, 'markdown': markdown,
                                      'gold_mode': 'required' if track == 'community' else 'alternatives',
                                      'excerpts': excerpts},
                         'historical': {key: grade[key] for key in HISTORICAL_FIELDS if key in grade},
                         'deterministic': {'citations': citations, 'numbers': review_report(number_input)}})
    if released:
        raise ValueError(f'Unexpected excerpt records: {sorted(released)}')
    return rows


def export_excerpts(results_path: Path, captures_root: Path, output: Path) -> None:
    """Release only the report references, excerpts and their observed citation checks."""
    rows = load_corpus(results_path, captures_root)
    with output.open('w', encoding='utf-8', newline='\n') as stream:
        for row in rows:
            material = row['material']
            record = {'report': row['report'], 'report_sha256': hashlib.sha256(material['markdown'].encode()).hexdigest(),
                      'excerpts': material['excerpts'], 'checks': row['deterministic']['citations']['checks']}
            stream.write(json.dumps(record, ensure_ascii=False, separators=(',', ':')) + '\n')
