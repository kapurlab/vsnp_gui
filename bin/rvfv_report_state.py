"""Read saved reporting evidence only. No sequence analysis or new assignments."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path

EXPERIMENTAL = 'Experimental RVFV workflow — not clinically validated'
SEGMENTS = ('L', 'M', 'S')
SOURCES = ('rvfv_gn_type.json', 'rvfv_consensus.json', 'rvfv_segment_type.json',
           'rvfv_linked_segments.json', 'imported_sequence.json', 'fmdv_import.json')


def read_json(path):
    try:
        value = json.loads(Path(path).read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def segment_result(directory):
    path = Path(directory) / 'rvfv_segment_type.json'
    saved = read_json(path)
    raw = saved.get('records')
    raw = raw if isinstance(raw, list) else []
    records = []
    for segment in SEGMENTS:
        matches = [r for r in raw if isinstance(r, dict) and r.get('segment') == segment]
        if len(matches) == 1:
            record = dict(matches[0])
            # A candidate or stale assignment field on an unresolved record is not a call.
            if record.get('status') != 'assigned':
                record['assignment'] = None
            record.setdefault('confidence', 'Not recorded')
        else:
            reason = ('Duplicate saved segment records; review source' if matches else
                      'Saved segment result missing or unreadable' if path.exists() else
                      'No saved full-segment result')
            record = dict(segment=segment, assignment=None, candidate=None,
                          status='unavailable', confidence='Not assessed', reason=reason)
        records.append(record)
    warnings = []
    linked = read_json(Path(directory) / 'rvfv_linked_segments.json').get('records', [])
    for record in records:
        accession = record.get('accession')
        for item in linked if isinstance(linked, list) else []:
            if not isinstance(item, dict) or item.get('segment') != record['segment']:
                continue
            linked_accession = item.get('accession_version')
            if accession and linked_accession and str(accession).split('.')[0] != str(linked_accession).split('.')[0]:
                warnings.append(f"{record['segment']} source linkage needs review: saved assignment uses {accession}; "
                                f"saved linked-record table uses {linked_accession}. Both are preserved; "
                                "label concordance does not resolve this mismatch.")
    return {**saved, 'records': records, 'experimental': True,
            'analysis_context': saved.get('analysis_context') or
            'Saved results only. Sequence origin was not recorded; no public records are substituted for sample data.',
            'source_present': bool(saved), 'source_file': path.name, 'report_warnings': warnings}


def concordance(records):
    by_segment = {s: [r for r in records if isinstance(r, dict) and r.get('segment') == s]
                  for s in SEGMENTS}
    accepted = [rs[0].get('assignment') for rs in by_segment.values()
                if len(rs) == 1 and rs[0].get('status') == 'assigned' and rs[0].get('assignment')]
    if len(set(accepted)) > 1:
        return 'Discordant assignments' if len(accepted) == 3 else 'Partial discordance; incomplete'
    return 'Concordant assignments' if len(accepted) == 3 else 'Unresolved / incomplete'


def fingerprint(directory):
    """Report input identity; detects changed JSON even when timestamps are preserved."""
    return {name: hashlib.sha256((Path(directory) / name).read_bytes()).hexdigest()
            for name in SOURCES if (Path(directory) / name).is_file()}


def atomic_write(path, data):
    path = Path(path)
    fd, temporary = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data.encode('utf-8') if isinstance(data, str) else data)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def sample_summary(directory):
    directory = Path(directory)
    gn = read_json(directory / 'rvfv_gn_type.json')
    consensus = read_json(directory / 'rvfv_consensus.json')
    segments = segment_result(directory)
    status = read_json(directory / 'rvfv_report_status.json')
    return dict(sample=directory.name, gn=gn, consensus=consensus,
                segment_typing=segments, concordance=concordance(segments['records']),
                reports={ext: (directory / f'{directory.name}_RVFV_report.{ext}').is_file()
                         for ext in ('html', 'pdf')},
                report_status=status,
                report_stale=bool(status) and status.get('inputs') != fingerprint(directory))
