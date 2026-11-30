"""Reproduce the paper-disjoint external QA slice from the pinned QASPER release."""

import argparse
import hashlib
import json
import re
import tarfile
import urllib.request
from pathlib import Path


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
ARTIFACT = ROOT / 'artifacts/external-eval/qasper'
ARCHIVE = 'qasper-train-dev-v0.3.tgz'
URL = f'https://qasper-dataset.s3.us-west-2.amazonaws.com/{ARCHIVE}'
ARCHIVE_SHA = 'a28fdf966db827bcee3d873107d6b6669864fb7ca8fbf73a192f5e39191bdb5a'
MEMBER = 'qasper-dev-v0.3.json'
MEMBER_SHA = '2ae7ee62a65b1c4225791c70de80c2aad4e8998cf1fd4f09a53103db4f21af93'
STRATA = ('unanswerable', 'cross_section', 'within_section', 'multi_span')
TOPIC = re.compile(r'translat|summari[sz]|parsing|dialog|word embedding|language model|coreference|multilingual|semantic role|text classif|sentiment|question answer|knowledge graph|speech recognition|natural language|information (?:extraction|retrieval)', re.I)
EXCLUDED = re.compile(r'\b(?:bio(?:medic|log)|medic|clinic|drug|virus|viral|pathogen|genom|cyber|malware|exploit|attack|adversari|weapon|vulnerabil|suicid|militar|toxic|hate speech)', re.I)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def json_bytes(value, *, compact=False):
    if compact:
        return json.dumps(value, ensure_ascii=False, separators=(',', ':'), sort_keys=True).encode()
    return (json.dumps(value, ensure_ascii=False, indent=2) + '\n').encode()


def load_papers(check_only):
    archive = ARTIFACT / 'downloads' / ARCHIVE
    if not archive.exists() and not check_only:
        archive.parent.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(URL, timeout=90) as response:
            payload = response.read()
        if sha(payload) != ARCHIVE_SHA:
            raise ValueError('Downloaded QASPER archive failed its publisher checksum')
        archive.write_bytes(payload)
    if sha(archive.read_bytes()) != ARCHIVE_SHA:
        raise ValueError('Incorrect QASPER archive')
    with tarfile.open(archive, 'r:gz') as bundle:
        raw = bundle.extractfile(MEMBER).read()
    if sha(raw) != MEMBER_SHA:
        raise ValueError('Incorrect QASPER dev file')
    return json.loads(raw)


def evidence_index(paper):
    """Keep exact source strings and zero-based locations. Ambiguous duplicate paragraphs are ineligible."""
    positions = {}
    for i, section in enumerate(paper['full_text']):
        for j, paragraph in enumerate(section['paragraphs']):
            positions[paragraph] = None if paragraph in positions else (i, j)
    return positions


def eligible_strata(question, positions):
    if question['nlp_background'] not in {'five', 'infinity'} or len(question['question'].split()) < 5:
        return set()
    annotations = question['answers']
    if len({a['worker_id'] for a in annotations if a['worker_id']}) < 2:
        return set()
    answers = [a['answer'] for a in annotations]
    if all(a['unanswerable'] for a in answers):
        return {'unanswerable'}
    if any(a['unanswerable'] or not a['evidence'] or any(positions.get(e) is None for e in a['evidence']) for a in answers):
        return set()
    # Require at least one annotator to select multiple actual body paragraphs. Captions and floats do not qualify.
    groups = [set(positions[e] for e in answer['evidence']) for answer in answers]
    if not any(len(group) >= 2 for group in groups):
        return set()
    strata = set()
    if any(len({section for section, _ in group}) >= 2 for group in groups):
        strata.add('cross_section')
    if any(len(group) > len({section for section, _ in group}) for group in groups):
        strata.add('within_section')
    if any(len(answer['extractive_spans']) >= 2 for answer in answers):
        strata.add('multi_span')
    return strata


def select(papers, split):
    candidates = {stratum: [] for stratum in STRATA}
    for paper_id, paper in papers.items():
        in_diagnostic = int(sha(paper_id.encode()), 16) % 2 == 0
        if in_diagnostic != (split == 'diagnostic') or not TOPIC.search(paper['title']):
            continue
        if EXCLUDED.search(paper['title'] + ' ' + paper['abstract']):
            continue
        if sum(len(p.split()) for s in paper['full_text'] for p in s['paragraphs']) < 2500:
            continue
        positions = evidence_index(paper)
        for q in paper['qas']:
            if EXCLUDED.search(q['question']):
                continue
            for stratum in eligible_strata(q, positions):
                rank = sha(('qasper-external-v1:' + q['question_id']).encode())
                candidates[stratum].append((rank, paper_id, q))
    selected, used = [], set()
    for stratum, pool in candidates.items():
        for _, paper_id, q in sorted(pool, key=lambda c: (c[0], c[1], c[2]['question_id'])):
            if paper_id not in used:
                used.add(paper_id)
                selected.append((stratum, paper_id, q))
                break
        else:
            raise ValueError(f'{split}: no unused paper for {stratum}')
    return sorted(selected, key=lambda entry: entry[2]['question_id'])


def paper_markdown(paper):
    # Allowlist public paper fields. The official source's separate qas collection is never rendered.
    blocks = ['# ' + paper['title'], '## Abstract', paper['abstract']]
    for section in paper['full_text']:
        if section['section_name']:
            blocks.append('## ' + section['section_name'])
        blocks.extend(section['paragraphs'])
    if paper['figures_and_tables']:
        blocks.append('## Figures and tables')
        blocks.extend(figure['caption'] for figure in paper['figures_and_tables'])
    return ('\n\n'.join(blocks) + '\n').encode()


def emit(path, data, check_only):
    if check_only:
        if not path.is_file() or path.read_bytes() != data:
            raise ValueError(f'Missing or changed: {path.relative_to(ROOT)}')
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def prepare(papers, split, check_only):
    cases, gold = [], {}
    for stratum, paper_id, question in select(papers, split):
        qid, paper = question['question_id'], papers[paper_id]
        path = ARTIFACT / 'papers' / (paper_id + '.md')
        content = paper_markdown(paper)
        emit(path, content, check_only)
        cases.append({
            'id': qid, 'track': 'qasper', 'split': split, 'paper_id': paper_id, 'question': question['question'],
            'documents': [path.relative_to(ROOT).as_posix()], 'document_sha256': sha(content),
            'source_url': 'https://arxiv.org/abs/' + paper_id, 'web_urls': [], 'web_domains': [],
            'source_record_sha256': sha(json_bytes(paper, compact=True)),
            'question_record_sha256': sha(json_bytes(question, compact=True)),
        })
        positions = evidence_index(paper)
        annotations = []
        for annotation in question['answers']:
            answer = annotation['answer']
            locations = []
            for excerpt in answer['evidence']:
                if positions.get(excerpt) is None:
                    raise ValueError(f'No unique paragraph for {qid}')
                i, j = positions[excerpt]
                locations.append({'section_index': i, 'paragraph_index': j, 'section': paper['full_text'][i]['section_name'],
                                  'sha256': sha(excerpt.encode())})
            annotations.append({'annotation_id': annotation['annotation_id'], 'answer': answer, 'evidence_locations': locations})
        gold[qid] = {'paper_id': paper_id, 'stratum': stratum, 'official_split': 'dev',
                     'nlp_background': question['nlp_background'], 'annotations': annotations}
    frozen = json.loads((HERE / 'provenance.json').read_text())['splits'][split]
    for name, value in (('cases', cases), ('gold', gold)):
        data = json_bytes(value)
        if sha(data) != frozen[name + '_sha256']:
            raise ValueError(f'{split}/{name}: output differs from frozen selection')
        emit(HERE / split / (name + '.json'), data, check_only)
    print(f'{split}: {len(cases)} questions, {len({c["paper_id"] for c in cases})} different papers, '
          f'{sum(len(g["annotations"]) for g in gold.values())} original answer annotations')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--split', choices=['diagnostic', 'holdout', 'all'], default='all')
    parser.add_argument('--check', action='store_true', help='Verify existing files byte-for-byte, offline')
    args = parser.parse_args()
    papers = load_papers(args.check)
    for split in (['diagnostic', 'holdout'] if args.split == 'all' else [args.split]):
        prepare(papers, split, args.check)


if __name__ == '__main__':
    main()
