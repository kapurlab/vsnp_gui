"""Render saved segment assignments; never infer confidence from tree presence."""
import html
from collections import Counter
from rvfv_report_state import concordance

def esc(v):return html.escape(str(v if v is not None else 'Not available'))

def table(headers,rows,widths=None):
    cols='<colgroup>'+''.join(f'<col style="width:{w}%">' for w in widths)+'</colgroup>' if widths else ''
    return '<table>'+cols+'<thead><tr>'+''.join('<th>'+esc(x)+'</th>' for x in headers)+'</tr></thead><tbody>'+''.join('<tr>'+''.join('<td>'+esc(v)+'</td>' for v in r)+'</tr>' for r in rows)+'</tbody></table>'

def evidence_label(r):
    return r.get('confidence') or 'Not assessed'


def sample_section(data):
    if not data:return ''
    records=data.get('records',[])
    h=['<h2>Saved L/M/S assignments and concordance</h2>',
       '<p>'+esc(data.get('analysis_context','Analysis context not recorded'))+'</p>',
       '<p><b>'+esc(concordance(records))+'</b>. This compares accepted segment lineage labels; it is not a test of phylogenetic topology or a reassortment diagnosis.</p>']
    rows=[]
    for r in records:
        rows.append((r.get('segment'),r.get('accession') or 'Not recorded',r.get('candidate') or 'None',
            r.get('assignment') or 'Unassigned',evidence_label(r),r.get('reason') or 'Not assessed'))
    h.append(table(('Seg.','Accession','Candidate','Assignment','Evidence level','Reason'),rows,[7,15,14,15,21,28]))
    details=[]
    for r in records:
        if not r.get('accession'):continue
        distance=r.get('nearest_distance');margin=r.get('margin_reference_bases')
        details.append((r.get('segment'),r.get('nearest_accession') or 'None',
            f'{100*(1-distance):.3f}%' if distance is not None else 'Not available',
            r.get('comparable_bases') or 'Not available',f'{margin:.2f}' if margin is not None else 'Not available',
            r.get('lineage_training_groups',0)))
    if details:h.append(table(('Segment','Nearest training record','Identity','Comparable bases','Margin (base equivalents)','Candidate reference groups'),details))
    h.append('<p class="source">Margin is the difference in mismatch fractions multiplied by reference length, not a BLAST bitscore. Identity is calculated only over shared A/C/G/T positions.</p>')
    audits=[]
    for r in records:
        if r.get('accession'):
            audits.append((r.get('segment'),r.get('paper_lineage'),r.get('repository_lineage') or 'Not matched',
                r.get('repository_status') or 'Not matched',str(r.get('source_status') or 'Not recorded').replace('_',' '),r.get('repository_UFbootstrap') or 'Not available'))
    if audits:h.append('<h3>Annotation provenance</h3>'+table(('Segment','Paper label','Repository label','Repository status','Reconciliation','Repository UFBoot'),audits))
    h.append('<p class="source">Repository support belongs to the repository analysis. It is not support for this new assignment. Reference inclusion and exclusion must be checked against the saved method and panel version.</p>')
    validation=[]
    for r in records:
        v=r.get('validation_evidence') or {}
        if v:
            validation.append((r.get('segment'),r.get('candidate'),v.get('records'),v.get('assigned'),
                v.get('correct'),v.get('assigned_holdout_groups'),v.get('group_accuracy_wilson95_percent') if int(v.get('assigned_holdout_groups') or 0) else 'Not estimable'))
    if validation:
        h.append('<h3>Internal validation for the candidate lineage</h3>'+table(('Segment','Lineage','Evaluated records','Assigned','Correct','Assigned groups','95% group interval (%)'),validation))
        h.append('<p class="source">Counts use only reconciled reference labels and held-out predictions. Intervals summarize all-correct isolate/duplicate groups; related isolates can still be correlated. They are not a probability that this individual call is correct.</p>')
    for note in list(data.get('notes',[]))+list(data.get('report_warnings',[])):h.append('<p class="warning">'+esc(note.replace('repository_unassigned','repository unassigned').replace('label_conflict','label conflict'))+'</p>')
    h.append('<p class="source">Scheme: '+esc(data.get('scheme'))+'. Policy: '+esc(data.get('policy_version'))+'. Sources: rvfv_segment_type.json as recorded with the saved result. Evidence labels are displayed as saved, not calculated by this report. Confidence is not a calibrated probability. External validation remains necessary.</p>')
    return '\n'.join(h)

def run_section(rows):
    available=[r for r in rows if r.get('segment_typing')]
    if not available:return ''
    counts=Counter(concordance(r['segment_typing'].get('records',[])) for r in available)
    h=['<h2>Full-segment assignment summary</h2>',
       '<p>These are saved experimental full-segment results. Missing results remain unavailable. Source context is recorded in each sample report; linked public sequences must not be interpreted as sequence recovered from the sample. No classification is rerun.</p>',
       table(('Assignment concordance','Isolates'),sorted(counts.items()))]
    h.append('<p>Concordance compares accepted lineage labels. Unassigned segments remain unresolved; candidate letters alone never establish concordance. Discordance requires review and is not a reassortment call.</p>')
    summary=[]
    for row in available:
        rs={r['segment']:r for r in row['segment_typing'].get('records',[])}
        cells=[]
        for s in 'LMS':
            r=rs.get(s,{})
            suffix=evidence_label(r)
            cells.append(r.get('assignment')+' ('+suffix+')' if r.get('assignment') and r.get('status')=='assigned' else 'Unassigned'+(' (candidate '+r['candidate']+')' if r.get('candidate') else ''))
        summary.append((row['sample'],*cells,concordance(list(rs.values())), 'Needs review: record mismatch' if row['segment_typing'].get('report_warnings') else 'No mismatch detected'))
    h.append(table(('Sample','L','M','S','Concordance','Source linkage'),summary))
    h.append('<p class="source">See each sample report for coverage, nearest reference, separation, source conflicts and reasons for abstention. Panel-supported is experimental evidence, not a probability of correctness.</p>')
    return '\n'.join(h)
