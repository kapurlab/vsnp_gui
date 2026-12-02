#!/usr/bin/env python3
"""Generate an RVFV run summary from saved per-sample results, without analysis.

Unknown import provenance stays unknown. Missing, malformed, and unresolved
calls remain in the denominator. A matching lineage does not establish a shared
introduction. The report never changes sample results or their exit status.
"""
from __future__ import annotations
import argparse
import json
from collections import Counter
from datetime import datetime
from pathlib import Path
from urllib.parse import quote
import rvfv_sample_report as R


def collect(project, samples=None):
    rows=[]
    for directory in sorted((project/'step1').iterdir()) if (project/'step1').is_dir() else []:
        if not directory.is_dir() or directory.name.startswith(('.', '_')) or (samples is not None and directory.name not in samples):
            continue
        typ=R.load_json(directory/'rvfv_gn_type.json')
        cons=R.load_json(directory/'rvfv_consensus.json')
        imp=R.load_json(directory/'imported_sequence.json') or R.load_json(directory/'fmdv_import.json')
        linked=R.load_json(directory/'rvfv_linked_segments.json')
        stats,source=R.stats_row(directory)
        provenance='Imported sequence' if imp or stats.get('read_type')=='simulated' else 'Sequenced reads' if stats.get('FASTQ_R1') else 'Not recorded'
        called=typ.get('status')=='typed' and bool(typ.get('lineage'))
        notes=[]
        if provenance=='Imported sequence': notes.append('Reads simulated; QC not applicable')
        if not called: notes.append(typ.get('reason') or 'Typing result missing or no reason recorded')
        margin=R.number(typ.get('margin'))
        if called and margin is not None and margin<10: notes.append('Thin margin; inspect phylogeny')
        rows.append(dict(sample=directory.name,typ=typ,cons=cons,provenance=provenance,called=called,notes='; '.join(notes) or 'No additional flag',stats_source=source,linked=linked,segment_typing=R.State.segment_result(directory)))
    return rows


def build(project, samples=None):
    rows=collect(project,samples)
    calls=[r for r in rows if r['called']]
    groups=Counter((r['typ'].get('scheme') or 'Scheme not recorded',r['typ']['lineage']) for r in calls)
    provenance=Counter(r['provenance'] for r in rows)
    h=[f'<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{R.esc(project.name)} RVFV run report</title><style>{R.CSS}</style></head><body>',
       f'<h1>RVFV run report: {R.esc(project.name)}</h1><p class="sub">{len(rows)} sample folders · written {datetime.now():%Y-%m-%d %H:%M}</p>', R.note(R.State.EXPERIMENTAL + '. Saved results only; no analysis is rerun.', True), '<h2>Summary</h2>']
    context=R.State.read_json(project/'project.json').get('report_context')
    if context:h.append(R.note(context,True))
    h.append(f'<p>{len(calls)} of {len(rows)} samples have a saved M/Gn lineage call; {len(rows)-len(calls)} have no call or a missing result. '
             f'{provenance["Imported sequence"]} sequences are imported, {provenance["Sequenced reads"]} have sequencing-read evidence, and import provenance is not recorded for {provenance["Not recorded"]}. '
             'Imported-read depth, mapping, and coverage describe the simulation, not a biological measurement.</p>')
    h.append(R.table([(scheme,lineage,count) for (scheme,lineage),count in sorted(groups.items())],('Scheme','Gn lineage','Called samples')))
    h.append('<p>Sharing a Gn lineage does not establish a shared introduction. Read the comparisons in their sequence and sampling context; M/Gn typing does not assess reassortment.</p>')
    h.append('<h2>Two-stage workflow</h2><p><b>Stage 1: mapping and sequence recovery.</b> The coordinate reference describes where reads were mapped and which segments were recovered. <b>Stage 2: typing.</b> The saved M/Gn call uses a separate marker panel; any saved full-segment assignments retain their own method and evidence. Mapping success is not lineage confidence. Phylogeny provides subsequent context.</p>')
    h.append(R.Assignments.run_section(rows))
    h.append('<h2>Saved M/Gn calls</h2><table class="calls"><colgroup><col style="width:18%"><col style="width:9%"><col style="width:15%"><col style="width:10%"><col style="width:10%"><col style="width:10%"><col style="width:28%"></colgroup><thead><tr>')
    h.append(''.join(f'<th>{x}</th>' for x in ['Sample','Lineage','Nearest record','Identity','Gn called','Margin (bits)','Status / note'])+'</tr></thead><tbody>')
    for row in rows:
        t,c=row['typ'],row['cons'];name=row['sample'];best=t.get('best') or {}
        report=project/'step1'/name/f'{name}_RVFV_report.html'
        label=R.esc(name)
        if report.is_file():label=f'<a href="step1/{quote(name,safe="")}/{quote(report.name,safe="")}">{label}</a>'
        if row['provenance']=='Imported sequence':label+='<br><span class="flag">imported sequence</span>'
        values=[t.get('lineage') if row['called'] else 'No call',best.get('accession',R.MISSING),R.pct(best.get('identity')),R.pct(c.get('marker_called_percent')),t.get('margin',R.MISSING),f"{t.get('status') or 'Result missing'}; {row['notes']}"]
        h.append('<tr><td>'+label+'</td>'+''.join('<td>'+R.esc(v)+'</td>' for v in values)+'</tr>')
    h.append('</tbody></table><p class="source">Call, nearest record, identity, margin, and status: each sample\'s rvfv_gn_type.json. Gn called: rvfv_consensus.json. Import status: imported_sequence.json, fmdv_import.json, or the sample statistics workbook. Missing files stay missing.</p>')
    h.append('<h2>Segment completeness</h2>')
    placement=R.Trees.segment_status(project,{r['sample'] for r in rows})
    segment_rows=[]
    for segment in ('L','M','S'):
        called=[]
        for r in rows:
            segs={R.SEGMENTS.get(str(x.get('chrom')).split('.')[0],x.get('segment')): R.number(x.get('called_percent')) for x in r['cons'].get('segments',[])}
            called.append(segs.get(segment))
        segment_rows.append((segment,sum(v is not None and v>0 for v in called),sum(v==0 for v in called),sum(v is None for v in called),sum(segment in v for v in placement.values())))
    h.append(R.table(segment_rows,('Segment','Any called bases','Zero called','Not recorded','Saved segment tree')))
    h.append('<p>Any called bases is a recovery count, not a quality threshold. Sources: each sample&#x27;s rvfv_consensus.json and saved tree metadata. M/Gn lineage calls do not assign L or S lineages. Gn calls do not establish cross-segment concordance. A separate full-segment assessment is shown above when available. Reassortment has not been assessed.</p>')
    if any(r['linked'] for r in rows):
        h.append('<h2>Public segment records linked by isolate</h2>')
        linked_counts=[]
        for seg in ('L','M','S'):
            records=[rec for row in rows for rec in row['linked'].get('records',[]) if rec.get('segment')==seg]
            linked_counts.append((seg,sum(bool(rec.get('accession_version')) for rec in records),sum(rec.get('tree_status')=='Included in segment tree' for rec in records)))
        h.append(R.table(linked_counts,('Segment','Matched public records','Included in segment tree')))
        complete=sum(all(any(rec.get('segment')==seg and rec.get('tree_status')=='Included in segment tree' for rec in row['linked'].get('records',[])) for seg in ('L','M','S')) for row in rows)
        h.append(f'<p>{complete} isolates have matched records included in all three segment trees. These are separately downloaded GenBank records, not additional bases recovered from the original M-only imports. Matching evidence and exclusions are recorded in the accompanying metadata tables.</p>')
        flagged=[(row['sample'], '; '.join(row['linked'].get('notes',[]))) for row in rows if row['linked'].get('notes')]
        if flagged:h.append(R.table(flagged,('Sample','Linked-record caveats')))
    h.append('<h2>Panel versions</h2>')
    versions=Counter((r['typ'].get('scheme') or R.MISSING,(r['typ'].get('panel') or {}).get('digest') or R.MISSING) for r in rows)
    h.append(R.table([(s,d,n) for (s,d),n in sorted(versions.items())],('Scheme','Panel digest','Samples')))
    if len(versions)>1:h.append(R.note('This run contains different or missing scheme/panel versions. Interpret calls against each sample\'s recorded version.',True))
    h.append('<h2>Comparisons</h2>')
    known={r['sample'] for r in rows};found=False
    for run in sorted((project/'step2').glob('*'),reverse=True):
        if not run.is_dir():continue
        m=R.load_json(run/'comparison_manifest.json');included=known.intersection(m.get('staged') or [])
        if included:
            found=True
            h.append(f'<p><b>{R.esc(run.name)}</b>: {len(included)} report samples staged. Source: comparison_manifest.json. Staging does not establish tree completion.</p>')
    if not found:h.append('<p>No comparison manifest confirms inclusion of these samples.</p>')
    h.append(R.Trees.figures(project,known))
    h.append('<p>Full saved trees are shown across consecutive panels, with report samples highlighted. Fine branching order should not be treated as established without support.</p>')
    h.append('<h2>Method and caveats</h2><p>The M/Gn section retains saved nearest-panel calls. The separate full-segment section, when present, renders the versioned experimental assignments and their confidence without rerunning classification. A lineage absent from the panel cannot be reported. The called-fraction floor refuses a thin marker, and a cross-lineage tie is never broken. Scheme and panel digest belong with every call. No QC verdict is inferred by this report.</p></body></html>')
    return '\n'.join(h)


def write_report(project,no_pdf=False,samples=None):
    out=project/f'{project.name}_RVFV_run_report.html'
    status={'experimental': True, 'written': datetime.now().astimezone().isoformat(),
            'html': False, 'pdf': False}
    try:
        page=build(project,samples)
        R.State.atomic_write(out,page)
        status['html']=True
        if not no_pdf:
            try:
                from weasyprint import HTML
                R.State.atomic_write(out.with_suffix('.pdf'),HTML(string=page).write_pdf())
                status['pdf']=True
            except Exception as exc:
                status['pdf_error']=type(exc).__name__
                R.log(f'run PDF unavailable; HTML written ({type(exc).__name__})')
        if not status['pdf']:out.with_suffix('.pdf').unlink(missing_ok=True)
    except Exception as exc:
        status['error']=type(exc).__name__
        R.log(f'run report failed ({type(exc).__name__})')
        for ext in ('html','pdf'):out.with_suffix('.'+ext).unlink(missing_ok=True)
    try:
        R.State.atomic_write(project/'rvfv_run_report_status.json',json.dumps(status,indent=2))
    except OSError:
        return False
    return status['html'] and (no_pdf or status['pdf'])


def main(argv=None):
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--project',required=True,type=Path);ap.add_argument('--samples',nargs='*');ap.add_argument('--no-pdf',action='store_true')
    a=ap.parse_args(argv);return 0 if write_report(a.project,a.no_pdf,a.samples) else 1

if __name__=='__main__':raise SystemExit(main())
