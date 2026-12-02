"""Render saved Newick trees without inference, rerooting, or support estimation.

Sample figures show an intact displayed subtree, not a reconstructed topology.
Run figures retain every tip and split tall trees into consecutive visual panels.
"""
from __future__ import annotations
import html
import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path

@dataclass(eq=False)
class Node:
    name: str = ''
    length: float | None = None
    kids: list = field(default_factory=list)


def parse_newick(text):
    tokens=re.findall(r"'(?:[^']|'')*'|\[[^\]]*\]|[(),:;]|[^\s(),:;\[\]]+",text)
    tokens=[t for t in tokens if not t.startswith('[')]
    i=0
    def label(t):return t[1:-1].replace("''", "'") if t.startswith("'") else t
    def node():
        nonlocal i
        n=Node()
        if i>=len(tokens):raise ValueError('Truncated tree')
        if tokens[i]=='(':
            i+=1;n.kids.append(node())
            while i<len(tokens) and tokens[i]==',':i+=1;n.kids.append(node())
            if i>=len(tokens) or tokens[i]!=')':raise ValueError('Unbalanced tree')
            i+=1
        if i<len(tokens) and tokens[i] not in ':,);(':
            n.name=label(tokens[i]);i+=1
        if i<len(tokens) and tokens[i]==':':
            i+=1
            if i>=len(tokens):raise ValueError('Missing branch length')
            n.length=float(tokens[i]);i+=1
            if not math.isfinite(n.length) or n.length<0:raise ValueError('Invalid branch length')
        if not n.kids and not n.name:raise ValueError('Unnamed tip')
        return n
    root=node()
    if i<len(tokens) and tokens[i]==';':i+=1
    if i!=len(tokens):raise ValueError('Trailing tree data')
    names=[n.name for n in leaves(root)]
    if len(names)!=len(set(names)):raise ValueError('Duplicate tip labels')
    return root


def walk(n):
    yield n
    for k in n.kids:yield from walk(k)


def leaves(n):return [x for x in walk(n) if not x.kids]


def sample_label(name):
    for suffix in ('_zc.vcf','.vcf'):
        if name.endswith(suffix):return name[:-len(suffix)]
    return name


def matched_tips(root,samples):
    result=set()
    tips=leaves(root)
    for sample in samples:
        exact=[x.name for x in tips if x.name==sample]
        candidates=exact or [x.name for x in tips if sample_label(x.name)==sample]
        if len(candidates)==1:result.add(candidates[0])
    return result


def local_clade(root,target,max_tips=32):
    path=[]
    def find(n):
        path.append(n)
        if n.name==target and not n.kids:return True
        if any(find(k) for k in n.kids):return True
        path.pop();return False
    if not find(root):raise ValueError('Sample absent')
    eligible=[n for n in path if 1<len(leaves(n))<=max_tips]
    return eligible[0] if eligible else root


def support_value(label, method=None):
    try:
        if method == 'SH-aLRT/UFBoot':
            parts=[float(x) for x in label.split('/')]
            return parts if len(parts)==2 and all(math.isfinite(v) and 0<=v<=100 for v in parts) else None
        v=float(label)
        return [v] if math.isfinite(v) and 0<=v<=100 else None
    except (ValueError,TypeError):return None


def support_summary(root, method=None):
    values=[support_value(n.name,method) for n in walk(root) if n is not root and n.kids]
    values=[v for v in values if v is not None]
    if not values or (method is None and not any(v[0]>1 for v in values)):return None
    good=sum(v[0]>=80 and v[1]>=95 for v in values) if method=='SH-aLRT/UFBoot' else sum(v[0]>=70 for v in values)
    return good,len(values)


def svg_panels(root,highlight,per_panel=40,meta=None):
    meta=meta or {}; method=meta.get("support_method")
    tips=leaves(root);nodes=list(walk(root));xs={};ys={}
    metric=all(n.length is not None for n in nodes if n is not root)
    def layout(n,x):
        xs[n]=x
        for k in n.kids:layout(k,x+(k.length if metric else 1))
    layout(root,0)
    positions={n:i for i,n in enumerate(tips)}
    def height(n):
        ys[n]=positions[n] if not n.kids else sum([height(k) for k in n.kids])/len(n.kids)
        return ys[n]
    height(root)
    xmax=max(xs.values()) or 1
    plot=365;width=760;row=17
    summaries=support_summary(root,method)
    pages=[]
    prefix=hashlib.sha256("|".join(n.name for n in tips).encode()).hexdigest()[:12]
    for start in range(0,len(tips),per_panel):
        end=min(start+per_panel,len(tips));h=(end-start)*row+55
        y=lambda n: 18+(ys[n]-start)*row
        x=lambda n: 10+xs[n]/xmax*plot
        esc=lambda v:html.escape(str(v))
        parts=[f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{h}" viewBox="0 0 {width} {h}" role="img" aria-label="Saved phylogenetic tree, tips {start+1} to {end}">',f'<defs><clipPath id="plot{prefix}{start}"><rect x="0" y="4" width="{width}" height="{(end-start)*row+20}"/></clipPath></defs>',f'<g clip-path="url(#plot{prefix}{start})" font-family="Helvetica,Arial,sans-serif" font-size="11">']
        for n in nodes:
            if n.kids:
                low=min(y(k) for k in n.kids);high=max(y(k) for k in n.kids)
                parts.append(f'<path d="M{x(n):.2f},{low:.2f} V{high:.2f}" fill="none" stroke="#333"/>')
                for k in n.kids:parts.append(f'<path d="M{x(n):.2f},{y(k):.2f} H{x(k):.2f}" fill="none" stroke="#333"/>')
                if summaries and n is not root and start<=ys[n]<end:
                    value=support_value(n.name,method)
                    show=value and ((value[0]>=80 and value[1]>=95) if method=='SH-aLRT/UFBoot' else value[0]>=50)
                    if show:parts.append(f'<text x="{max(35,x(n)-3):.2f}" y="{y(n)-3:.2f}" text-anchor="end" fill="#777" font-size="8">{esc(n.name)}</text>')

            elif start<=positions[n]<end:
                label=n.name;highlighted=label in highlight
                accession=(meta.get('tip_accessions') or {}).get(n.name)
                lineage=(meta.get('tip_lineages') or {}).get(n.name)
                if accession:label += ' | ' + (str(lineage)+' | ' if lineage else '') + str(accession)
                # Full labels are retained in title text; wrap visible labels
                # to two lines, keeping each row readable for usual IDs.
                visible=label if len(label)<=48 else label[:45]+'...'
                if highlighted:parts.append(f'<rect x="{x(n)+3:.2f}" y="{y(n)-10:.2f}" width="{min(375,len(visible)*6+8)}" height="15" fill="#f9d6d6" rx="2"/>')
                parts.append(f'<text x="{x(n)+6:.2f}" y="{y(n)+2:.2f}" fill="{"#b00020" if highlighted else "#222"}" font-weight="{"bold" if highlighted else "normal"}"><title>{esc(label)}</title>{esc(visible)}</text>')
        parts.append('</g>')
        if metric and xmax>0:
            unit=10**math.floor(math.log10(xmax/5));bar=unit/xmax*plot
            parts.append(f'<path d="M10,{h-22} h{bar:.2f}" stroke="#333"/><text x="10" y="{h-7}" font-family="Helvetica,Arial,sans-serif" font-size="10">{unit:g} {esc(meta.get("branch_length_unit", "branch-length units (as saved)"))}</text>')
        else:parts.append(f'<text x="10" y="{h-7}" font-size="10">Cladogram: branch lengths absent; horizontal spacing is not distance</text>')
        parts.append('</svg>');pages.append((''.join(parts),start+1,end))
    return pages


def read_json(p):
    try:
        d=json.loads(p.read_text());return d if isinstance(d,dict) else {}
    except (OSError,ValueError):return {}


def available(project,samples):
    for run in sorted((project/'step2').glob('*'),reverse=True):
        if not run.is_dir():continue
        m=read_json(run/'comparison_manifest.json')
        if not set(samples).intersection(m.get('staged') or []):continue
        files=sorted(set(run.rglob('*.tre'))|set(run.rglob('*.treefile'))|set(run.rglob('RAxML_bipartitions.*')))
        for tree in files:
            try:
                root=parse_newick(tree.read_text());matched=matched_tips(root,samples)
                if matched:yield run,tree,root,matched,read_json(tree.with_suffix(tree.suffix+'.json'))
            except (OSError,ValueError,RecursionError):continue


def figures(project,samples,local=False):
    esc=lambda x:html.escape(str(x))
    content=[];seen=set()
    for run,tree,root,matched,meta in available(project,samples):
        segment=meta.get('segment') if meta.get('segment') in ('L','M','S') else 'Unspecified'
        # Keep newest available tree per segment and comparison group.
        key=(segment,str(tree.parent.relative_to(run)))
        if key in seen:continue
        seen.add(key)
        whole=root;total=len(leaves(root))
        if local and len(matched)==1:root=local_clade(root,next(iter(matched)))
        n=len(leaves(root));summary=support_summary(whole,meta.get("support_method"))
        scope=f'{segment} segment' if segment!='Unspecified' else 'Segment scope not recorded'
        caption=f'{scope}. Source: {run.name}/{tree.relative_to(run)}. Original topology, rooting, and available branch lengths retained. '
        caption+=f'Local displayed subtree: {n} of {total} tips; other clades omitted. See the run report for the full tree. ' if n<total else f'All {total} tips shown. '
        caption+='Red labels identify report samples. '
        if meta.get('support_method')=='SH-aLRT/UFBoot':
            caption+='Labels are SH-aLRT/UFBoot percentages; displayed when SH-aLRT is at least 80 and UFBoot at least 95. '
            if summary:caption+=f'{summary[0]} of {summary[1]} labeled internal nodes ({100*summary[0]/summary[1]:.1f}%) meet both thresholds in the full tree. '
            caption+='Inference is unrooted; the saved display root is not an inferred ancestor. '
        else:
            caption+='Numeric support labels of 50 or more are shown on a recognizable 0-100 scale; their statistical method is not inferred. '
            if summary:caption+=f'{summary[0]} of {summary[1]} labeled internal nodes ({100*summary[0]/summary[1]:.1f}%) have support at least 70 in the full saved tree. '
            else:caption+='Comparable support values are not available. '
        if meta.get('sequence_source'):caption+=str(meta['sequence_source'])+' '
        for warning in meta.get('warnings',[]):caption+=str(warning)+' '
        if segment=='Unspecified':caption+='This tree is not presented as separate L, M, and S evidence.'
        for svg,first,last in svg_panels(root,matched,meta=meta):
            panel_class = "tree-panel tree-page" if n > 40 else "tree-panel"
            content.append(f'<div class="{panel_class}"><h3>{esc(scope)}: tree tips {first}-{last}</h3><p class="source">{esc(caption)}</p>{svg}</div>')
    return '\n'.join(content) or '<p class="source">No readable saved tree contains these sample labels. Tree figures will appear after a matching comparison tree is available.</p>'


def segment_status(project,samples):
    found={s:set() for s in samples}
    for _,_,root,_,meta in available(project,samples):
        segment=meta.get('segment')
        if segment not in ('L','M','S'):continue
        for s in samples:
            if matched_tips(root,{s}):found[s].add(segment)
    return found
