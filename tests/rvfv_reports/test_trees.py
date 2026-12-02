import sys
import json
import tempfile
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).parents[2]/'bin'))
import rvfv_report_trees as T

class TreeTests(unittest.TestCase):
    def test_quoted_names_support_and_suffixes(self):
        root=T.parse_newick("(('sample one_zc.vcf':0.1,'O''Brien':0.2)90:0.3,S10_zc.vcf:0.1);")
        self.assertEqual(T.matched_tips(root,{'sample one'}),{'sample one_zc.vcf'})
        self.assertFalse(T.matched_tips(root,{'S1'}))
        self.assertEqual(T.support_summary(root),(1,1))
        svg=T.svg_panels(root,{'sample one_zc.vcf'})[0][0]
        self.assertIn('sample one_zc.vcf',svg)
        self.assertIn('#b00020',svg)
    def test_local_clade_preserves_original_nodes(self):
        root=T.parse_newick('(((A:1,B:2)90:3,C:1)80:4,(D:1,E:1)70:1);')
        clade=T.local_clade(root,'A',max_tips=3)
        self.assertEqual([n.name for n in T.leaves(clade)],['A','B','C'])
        self.assertEqual(clade.length,4)
        self.assertEqual(clade.kids[0].name,'90')
        self.assertEqual(len(T.leaves(root)),5)
    def test_all_tips_paginated_without_omission(self):
        root=T.parse_newick('('+','.join(f'S{i}:0.1' for i in range(101))+');')
        pages=T.svg_panels(root,set())
        self.assertEqual([(a,b) for _,a,b in pages],[(1,40),(41,80),(81,101)])
        self.assertEqual(sum(svg.count('<title>') for svg,_,_ in pages),101)
    def test_missing_length_cladogram_and_bad_data(self):
        root=T.parse_newick('((A,B),C);')
        self.assertIn('Cladogram',T.svg_panels(root,set())[0][0])
        for text in ['(A:1,B:-2);','(A:1,A:2);','(A:1,B:2','(A:nan,B:1);']:
            with self.assertRaises(ValueError):T.parse_newick(text)
    def test_segment_claim_requires_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp);d=p/'step2/run';d.mkdir(parents=True)
            (d/'comparison_manifest.json').write_text('{"staged":["A"]}')
            f=d/'tree.tre';f.write_text('(A_zc.vcf:1,B:1);')
            self.assertEqual(T.segment_status(p,{'A'}),{'A':set()})
            self.assertIn('Segment scope not recorded',T.figures(p,{'A'}))
            f.with_suffix('.tre.json').write_text('{"segment":"L"}')
            self.assertEqual(T.segment_status(p,{'A'}),{'A':{'L'}})
            self.assertIn('L segment',T.figures(p,{'A'}))

if __name__=='__main__':unittest.main()

class IQTreeSupportTests(unittest.TestCase):
    def test_dual_support_is_not_read_as_one_percentage(self):
        root=T.parse_newick('((A:1,B:1)90/99:1,(C:1,D:1)99/70:1);')
        self.assertIsNone(T.support_summary(root))
        self.assertEqual(T.support_summary(root,'SH-aLRT/UFBoot'),(1,2))
        svg=T.svg_panels(root,{'A'},meta={'support_method':'SH-aLRT/UFBoot','branch_length_unit':'substitutions/site'})[0][0]
        self.assertIn('90/99',svg)
        self.assertNotIn('99/70',svg)
        self.assertIn('substitutions/site',svg)
