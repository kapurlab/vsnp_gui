#!/usr/bin/env python3
"""Read existing RVFV outputs and write a per-sample HTML and optional PDF report.

The independent screen leads because mapping to a chosen reference can yield a
consensus and lineage without establishing what the sample contains. It supplies
the denominator: a fraction-of-a-percent target with 97% called is different
from an isolate with 97% called. Phylogeny follows lineage because it is the
most interpretive step and its context sequences are chosen by the lineage.
No analyses are run and no calls or sample pass/fail values are changed.
Only arithmetic summaries of saved screening counts and tree labels are made.
"""
from __future__ import annotations
import argparse
import html
import json
import math
import re
import sys
from datetime import datetime
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import rvfv_report_trees as Trees
import rvfv_report_assignments as Assignments
import rvfv_report_state as State

CSS = """
body{font-family:Helvetica,Arial,sans-serif;font-size:11pt;color:#1a1a1a;margin:0;padding:24px 28px;max-width:860px}
h1{font-size:18pt;margin:0 0 2px;overflow-wrap:anywhere}h2{font-size:12.5pt;margin:22px 0 6px;border-bottom:1px solid #ccc;padding-bottom:2px;break-after:avoid}
.sub,.source{color:#666;font-size:9pt;overflow-wrap:anywhere}.sub{margin:0 0 10px}
table{border-collapse:collapse;width:100%;font-size:9.5pt;margin:4px 0 8px;table-layout:fixed}
th,td{border-bottom:1px solid #e3e3e3;text-align:left;padding:3px 6px;vertical-align:top;overflow-wrap:anywhere}th{color:#555;font-weight:600}
.note{color:#666;font-size:9pt;margin:8px 0}.warning{padding:10px 12px;border:2px solid #b45309;background:#fff7ed;color:#7c2d12;margin:10px 0;break-inside:avoid}
.result{font-size:14pt;margin:10px 0 4px}.flag{display:inline-block;padding:1px 7px;border-radius:9px;font-size:9.5pt;background:#fff0c2;color:#6b4e00}
h3{font-size:11pt;margin:12px 0 4px}.tree-panel{break-inside:avoid}.tree-page{break-before:page}.tree-panel svg{width:100%;height:auto;display:block}li{margin-bottom:4px}a{color:inherit}.calls{font-size:8pt}.calls td:first-child{font-weight:bold}
@page{size:A4;margin:14mm 12mm;@bottom-left{content:"Experimental RVFV - not clinically validated";font-size:8pt;color:#985313}@bottom-right{content:counter(page);font-size:8pt;color:#777}}tr{break-inside:avoid}thead{display:table-header-group}
"""
MISSING = 'Not available'
SEGMENTS = {'NC_014397': 'L', 'NC_014396': 'M', 'NC_014395': 'S'}


def log(message):
    print('rvfv_report: ' + message, file=sys.stderr)


def clean(value):
    """Never echo arbitrary local paths or email addresses into shared reports."""
    text = str(value if value is not None else MISSING)
    text = re.sub(r'(?<![A-Za-z0-9])(?:[A-Za-z]:[\\/]|/|~/)[^\s<>]+', '[local path omitted]', text)
    text = re.sub(r'\b[^\s@]+@[^\s@]+\b', '[address omitted]', text)
    return text.replace('\u2014', '; ').replace('\u2013', '-')


def esc(value):
    return html.escape(clean(value))


def number(value):
    try:
        n = float(str(value).replace(',', '').rstrip('%'))
        return n if math.isfinite(n) else None
    except (ValueError, TypeError):
        return None


def pct(value):
    n = number(value)
    return f'{n:.2f}%' if n is not None else MISSING


def load_json(path):
    try:
        obj = json.loads(path.read_text())
        if not isinstance(obj, dict):
            raise ValueError('Expected object')
        return obj
    except Exception as exc:
        if path.exists():
            log(f'{path.name}: unreadable ({type(exc).__name__})')
        return {}


def table(rows, headings=('Measure', 'Result', 'Source')):
    return '<table><thead><tr>' + ''.join(f'<th>{esc(x)}</th>' for x in headings) + '</tr></thead><tbody>' + ''.join('<tr>' + ''.join(f'<td>{esc(x)}</td>' for x in row) + '</tr>' for row in rows) + '</tbody></table>'


def note(text, warning=False):
    return '<div class="' + ('warning' if warning else 'note') + '">' + esc(text) + '</div>'


def stats_row(directory):
    files = sorted(directory.glob(f'{directory.name}_*_stats.xlsx'), key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
    if not files:
        return {}, MISSING
    try:
        import openpyxl
        book = openpyxl.load_workbook(files[0], read_only=True, data_only=True)
        try:
            it = book.worksheets[0].iter_rows(values_only=True)
            header, row = next(it, ()), next(it, ())
            return dict(zip(map(str, header), row)), files[0].name
        finally:
            book.close()
    except Exception as exc:
        log(f'statistics unavailable ({type(exc).__name__})')
        return {}, files[0].name + ' (could not read)'


def screen_folder(project, sample):
    root = project / 'kraken'
    if not root.is_dir():
        return None
    dirs = sorted(p for p in root.iterdir() if p.is_dir())
    exact = root / sample
    if exact.is_dir():
        return exact
    longer = [p for p in dirs if p.name.startswith(sample + '_')]
    if len(longer) == 1:
        return longer[0]
    if longer:
        log('multiple screen folders match; screen omitted')
        return None
    shorter = [p for p in dirs if sample.startswith(p.name + '_')]
    return max(shorter, key=lambda p: len(p.name)) if shorter else None


def screen_rows(path):
    rows, stack = [], []
    for line in path.read_text().splitlines():
        cells = line.split('\t', 5)
        if len(cells) != 6:
            raise ValueError('Not a six-column screen')
        percent, clade, direct, rank, taxid, raw = cells
        depth = len(raw) - len(raw.lstrip())
        while stack and stack[-1][0] >= depth:
            stack.pop()
        ancestors = [x[1] for x in stack]
        row = dict(percent=float(percent), count=int(clade), rank=rank, taxid=taxid,
                   name=raw.strip(), ancestors=ancestors)
        rows.append(row)
        stack.append((depth, taxid))
    if not any(r['taxid'] == '1' for r in rows):
        raise ValueError('No root denominator')
    return rows


def screen_section(project, sample, small_count):
    folder = screen_folder(project, sample)
    files = sorted(folder.rglob('*report*.txt'), key=lambda p: (p.stat().st_mtime, p.name), reverse=True) if folder else []
    if not files:
        return note('No independent screen is available for this sample. There is no independent evidence of what it contains and no denominator for the figures below. Run the Kraken screening step to supply both.', True)
    try:
        rows = screen_rows(files[0])
    except Exception as exc:
        log(f'screen unavailable ({type(exc).__name__})')
        return note('The saved screen could not be read. Run or repair the Kraken screening step; composition and its denominator are unavailable.', True)
    source = files[0].name
    def count(taxid):
        return next((r['count'] for r in rows if r['taxid'] == taxid), 0)
    total = count('0') + count('1')
    target = [r for r in rows if r['taxid'] == '11588' or r['name'].lower() in ('rift valley fever virus', 'phlebovirus riftense')]
    target_ids = {r['taxid'] for r in target}
    target_count = sum(r['count'] for r in target if not target_ids.intersection(r['ancestors']))
    mammal_ids = {r['taxid'] for r in rows if r['taxid'] in ('40674', '9606', '9913')}
    mammals = sum(r['count'] for r in rows if r['taxid'] in mammal_ids and not mammal_ids.intersection(r['ancestors']))
    def value(n):
        return f'{n:,} ({100*n/total:.2f}%)' if total else f'{n:,} (percentage unavailable)'
    content = table([('Reads screened', f'{total:,}', source + ': root + unclassified'),
                     ('RVFV target', value(target_count), source),
                     ('All viruses', value(count('10239')), source),
                     ('Bacteria', value(count('2')), source),
                     ('Host-associated / unclassified proxy', value(count('0') + mammals), source + ': unclassified + mammalian clades')])
    content += note('Unclassified reads and the mammalian fraction are shown together as a host-associated proxy, not a measured host fraction. The usual screening database includes human sequence but no bovine genome. Cow reads can therefore be unclassified or assigned to human. Database content must be checked before interpreting host assignments; unclassified reads are not necessarily host.')
    if target_count == 0:
        content += note('The screen reports no RVFV target reads. Read the reference-conditioned results below in that context.', True)
    elif target_count < small_count:
        content += note(f'The target count is small (report flag below {small_count} reads). This is a screen, not a diagnosis: the sample is worth typing, and the sections below show whether enough sequence was recovered to type it.', True)
    species = sorted((r for r in rows if r['rank'] == 'S' and '10239' in r['ancestors']), key=lambda r: r['count'], reverse=True)[:5]
    content += table([(r['name'], value(r['count']), source) for r in species], ('Top viral species', 'Reads (% screened)', 'Source')) if species else note('No species-level viral assignments are present in the saved screen.')
    return content


def tree_section(project, sample):
    return ('<p>The saved M/Gn result is a nearest-record call on a short marker. Any full-segment assignments are reported separately with their own evidence. '
            'The saved tree places the sample among the sequences included in that comparison. '
            'A local clade is not the full context for assigning a lineage.</p>'
            + Trees.figures(project, {sample}, local=True))


def build(directory, lib, project, thin_margin=10.0, small_count=100):
    typ = load_json(directory / 'rvfv_gn_type.json')
    cons = load_json(directory / 'rvfv_consensus.json')
    linked = load_json(directory / 'rvfv_linked_segments.json')
    sample = directory.name
    stats, stats_source = stats_row(directory)
    panel = typ.get('panel') or {}
    marker = typ.get('marker') or {}
    panel_source = marker_source = 'rvfv_gn_type.json'
    # Preserve historical provenance. Current library metadata is labeled as
    # current and is never silently attributed to an earlier call.
    if not panel:
        panel = load_json(lib / 'panels' / 'gn.json')
        panel_source = 'gn.json (current library; call version unavailable)'
    if not marker:
        marker = load_json(lib / 'marker.json')
        marker_source = 'marker.json (current library; call interval unavailable)'
    imp = load_json(directory / 'imported_sequence.json') or load_json(directory / 'fmdv_import.json')
    h = [f'<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{esc(sample)} RVFV report</title><style>{CSS}</style></head><body>',
         f'<h1>{esc(sample)}</h1><p class="sub">RVFV report · Step 1 run {esc(stats.get("date", MISSING))} · written {datetime.now():%Y-%m-%d %H:%M}</p>']
    h.append(note(State.EXPERIMENTAL + '. Saved results are presented without rerunning analysis.', True))
    if imp:
        h.append(note('Imported sequence, not a sequenced sample. Read counts, depth, mapping, and coverage describe the simulation, not a biological measurement. No QC verdict applies. Typing describes the imported sequence itself.', True))
    h += ['<h2>What is in the sample</h2>', screen_section(project, sample, small_count), '<h2>Stage 1: mapping and sequence recovery</h2>']
    h.append(note('Mapping establishes recovery against a coordinate reference. The mapping reference and the typing panel serve different purposes; successful mapping is not a lineage assignment.'))
    segments = cons.get('segments') or []
    h.append(table([(SEGMENTS.get(str(s.get('chrom')).split('.')[0], s.get('segment', 'Unknown')), pct(s.get('called_percent')), 'rvfv_consensus.json: ' + str(s.get('chrom'))) for s in segments], ('Segment', 'Called', 'Source')) if segments else note('Per-segment consensus figures are not available.'))
    h.append(table([('Reference', cons.get('reference', MISSING), 'rvfv_consensus.json'),
                    ('Whole-genome called', pct(cons.get('called_percent')), 'rvfv_consensus.json'),
                    ('Gn marker called', pct(cons.get('marker_called_percent')), 'rvfv_consensus.json'),
                    ('Mean depth', 'Not applicable (simulated)' if imp else stats.get('Average Depth', MISSING), stats_source),
                    ('Read 1 count', 'Not applicable (simulated)' if imp else stats.get('R1 Read Count', MISSING), stats_source),
                    ('Read 2 count', 'Not applicable (simulated)' if imp else stats.get('R2 Read Count', MISSING), stats_source),
                    ('Unmapped reads (%)', 'Not applicable (simulated)' if imp else stats.get('Unmapped Percent', MISSING), stats_source),
                    ('Quality SNPs', stats.get('Quality SNPs', MISSING), stats_source),
                    ('Ambiguous sites', stats.get('Ambiguous SNPs', MISSING), stats_source)]))
    if imp:
        h.append('<span class="flag">imported sequence: reads simulated, QC not applicable</span>')
    if not stats:
        h.append(note('Run statistics are absent or unreadable. Depth, read counts, mapping, and SNP figures are not available.'))
    placement = Trees.segment_status(project, {sample})[sample]
    recovered = {SEGMENTS.get(str(x.get('chrom')).split('.')[0], x.get('segment')): x.get('called_percent') for x in segments}
    h.append(table([(segment, pct(recovered.get(segment)), 'Saved segment tree available' if segment in placement else 'Not assessed: no labeled segment tree') for segment in ('L', 'M', 'S')], ('Segment completeness', 'Called', 'Phylogenetic placement')))
    h.append(note('The lineage below is an M/Gn call only. L and S lineage placement and cross-segment concordance are not inferred from it. A whole-genome or unlabeled tree does not replace separate segment analyses. Reassortment is not assessed by this report.'))
    if linked:
        h.append('<h3>Public records linked by isolate</h3>')
        h.append(note('These L/M/S records were downloaded independently from GenBank and matched by isolate/strain metadata. They are not additional sequence recovered from the original M-only import. Published lineage labels below are annotations from the paper, not new classifier calls.'))
        h.append(table([(r.get('segment'), r.get('accession_version') or 'No matched paper record', r.get('published_lineage') or 'Not assigned', r.get('tree_status') or 'Not assessed') for r in linked.get('records',[])], ('Segment','Linked accession','Published lineage','Tree status')))
        for warning in linked.get('notes',[]):h.append(note(warning,True))
        if not typ or not cons:h.append(note('Original M consensus or Gn typing result is missing. Linked reference sequences and their trees do not replace that missing analysis result.',True))
    h.append('<h2>Stage 2: saved M/Gn typing</h2>')
    typed = typ.get('status') == 'typed' and bool(typ.get('lineage'))
    h.append('<div class="result">' + esc('Lineage ' + str(typ['lineage']) if typed else 'No lineage call: ' + str(typ.get('status', 'not reported'))) + '</div>')
    best, runner = typ.get('best') or {}, typ.get('runner_up') or {}
    lineage_rows = [('Scheme', typ.get('scheme', MISSING), 'rvfv_gn_type.json')]
    if typed:
        lineage_rows += [('Nearest panel record', best.get('accession', MISSING), 'rvfv_gn_type.json'),
                         ('Identity to nearest record', pct(best.get('identity')), 'rvfv_gn_type.json'),
                         ('Margin over next lineage (bits)', typ.get('margin', MISSING), 'rvfv_gn_type.json'),
                         ('Next lineage', runner.get('lineage', MISSING), 'rvfv_gn_type.json')]
    else:
        lineage_rows += [('Reason', typ.get('reason') or 'No reason recorded', 'rvfv_gn_type.json'), ('Marker called', pct(typ.get('called_percent')), 'rvfv_gn_type.json')]
    lineage_rows += [('Panel-variable sites covered / total', f"{typ.get('informative_sites', MISSING)} / {typ.get('panel_variable_sites', MISSING)}", 'rvfv_gn_type.json'),
                     ('Marker (1-based, inclusive)', f"{marker.get('chrom', MISSING)}:{marker.get('start', MISSING)}-{marker.get('end', MISSING)}; {marker.get('length', MISSING)} nt", marker_source),
                     ('Panel records', panel.get('records', MISSING), panel_source),
                     ('Panel digest', panel.get('digest', MISSING), panel_source)]
    h.append(table(lineage_rows))
    margin = number(typ.get('margin'))
    if typed and margin is not None and margin < thin_margin:
        h.append(note(f'Thin margin: below the report flag of {thin_margin:g} bits. The call sits close to the next lineage. A sample whose own lineage is absent from the panel can still receive a neighboring lineage at ordinary identity and margin. Review the saved evidence and phylogenetic context. This presentation flag does not change the saved call or its confidence.', True))
    h.append(Assignments.sample_section(State.segment_result(directory)))
    h += ['<h2>Phylogeny</h2>', tree_section(project, sample), '<h2>Caveats</h2>', '<ul>']
    for text in ['The decision rule assigns the nearest lineage. It cannot report a lineage absent from the panel.',
                 'The called-fraction floor refuses a thin marker rather than calling from it.',
                 'A cross-lineage tie is never broken.',
                 'Simulated or imported reads make depth, mapping, and coverage describe the simulation, not a measurement.',
                 'Lineage letters depend on the scheme. Retain the scheme and panel digest with every call.']:
        h.append('<li>' + esc(text) + '</li>')
    h.append('</ul><p class="source">Values are read from the named files. Screen percentages and tree-support fractions summarize those saved counts; no typing or phylogenetic analysis is rerun.</p></body></html>')
    return '\n'.join(h)


def write_report(directory, lib, project, no_pdf=False, **options):
    output = directory / f'{directory.name}_RVFV_report.html'
    status = {'inputs': State.fingerprint(directory), 'experimental': True,
              'written': datetime.now().astimezone().isoformat(), 'html': False, 'pdf': False}
    try:
        page = build(directory, lib, project, **options)
        State.atomic_write(output, page)
        status['html'] = True
        if not no_pdf:
            try:
                from weasyprint import HTML
                State.atomic_write(output.with_suffix('.pdf'), HTML(string=page).write_pdf())
                status['pdf'] = True
            except Exception as exc:
                status['pdf_error'] = type(exc).__name__
                log(f'PDF unavailable; HTML written ({type(exc).__name__})')
        if not status['pdf']:
            output.with_suffix('.pdf').unlink(missing_ok=True)
    except Exception as exc:
        status['error'] = type(exc).__name__
        log(f'report failed ({type(exc).__name__})')
        for ext in ('html', 'pdf'):
            output.with_suffix('.' + ext).unlink(missing_ok=True)
    try:
        State.atomic_write(directory / 'rvfv_report_status.json', json.dumps(status, indent=2))
    except OSError:
        return False
    return status['html'] and (no_pdf or status['pdf'])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--sample-dir', type=Path)
    group.add_argument('--project', type=Path)
    parser.add_argument('--lib', type=Path, required=True)
    parser.add_argument('--samples', nargs='*')
    parser.add_argument('--no-pdf', action='store_true')
    parser.add_argument('--thin-margin', type=float, default=10.0, help='Presentation flag only, default: below 10 bits')
    parser.add_argument('--small-count', type=int, default=100, help='Presentation flag only, default: below 100 screened target reads')
    args = parser.parse_args(argv)
    try:
        project = args.project or args.sample_dir.resolve().parent.parent
        dirs = [args.sample_dir] if args.sample_dir else sorted(p for p in (project / 'step1').iterdir() if p.is_dir() and not p.name.startswith(('.', '_')) and (not args.samples or p.name in args.samples))
        ok = True
        for directory in dirs:
            ok = write_report(directory, args.lib, project, args.no_pdf, thin_margin=args.thin_margin, small_count=args.small_count) and ok
        if args.project:
            from rvfv_run_report import write_report as write_run_report
            ok = write_run_report(project, args.no_pdf, args.samples) and ok
        return 0 if ok else 1
    except Exception as exc:
        log(f'report batch skipped ({type(exc).__name__})')
    return 1


if __name__ == '__main__':
    sys.exit(main())
