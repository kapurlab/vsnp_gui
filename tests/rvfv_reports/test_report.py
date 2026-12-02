import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location('report', Path(__file__).parents[2] / 'bin/rvfv_sample_report.py')
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)

class ReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.sample = self.root / 'step1/S1'
        self.sample.mkdir(parents=True)
        self.typ = {'status':'typed','lineage':'C','scheme':'Example scheme','panel':{'records':51,'digest':'original'},'marker':{'chrom':'NC_014396','start':816,'end':1305,'length':490},'best':{'accession':'Example','identity':99.0},'runner_up':{'lineage':'D'},'margin':5,'informative_sites':121,'panel_variable_sites':121}
        self.cons = {'segments':[{'chrom':'NC_014396','called_percent':97}], 'called_percent':31,'marker_called_percent':100}
        self.save()
    def save(self):
        (self.sample/'rvfv_gn_type.json').write_text(json.dumps(self.typ))
        (self.sample/'rvfv_consensus.json').write_text(json.dumps(self.cons))
    def test_minimal_and_missing_pdf(self):
        self.assertTrue(r.write_report(self.sample,self.root,self.root,no_pdf=True))
        page=(self.sample/'S1_RVFV_report.html').read_text()
        self.assertIn('No independent screen',page)
        self.assertIn('Thin margin',page)
        self.assertIn('original',page)
        self.assertNotIn(str(self.root),page)
        self.assertIn('Stage 1: mapping',page)
        self.assertIn('Stage 2: saved M/Gn',page)
        self.assertIn('Experimental RVFV',page)
    def test_no_call_and_broken_json(self):
        self.typ.update(status='unresolved',lineage=None,reason='Cross-lineage tie',called_percent=100)
        self.save()
        self.assertIn('Cross-lineage tie',r.build(self.sample,self.root,self.root))
        (self.sample/'rvfv_gn_type.json').write_text('broken')
        self.assertTrue(r.write_report(self.sample,self.root,self.root, no_pdf=True))
        self.assertEqual(r.main(['--project',str(self.root/'absent'),'--lib',str(self.root)]),1)
    def test_folder_boundaries_and_ambiguity(self):
        for name in ['S1','S10','S1_lane']:(self.root/'kraken'/name).mkdir(parents=True)
        self.assertEqual(r.screen_folder(self.root,'S1').name,'S1')
        self.assertEqual(r.screen_folder(self.root,'S1_lane_R1').name,'S1_lane')
        self.assertEqual(r.screen_folder(self.root,'S10_R1').name,'S10')
        self.assertIsNone(r.screen_folder(self.root,'S100_R1'))
    def test_screen_no_double_count(self):
        p=self.root/'kraken/S1/report.txt';p.parent.mkdir(parents=True)
        p.write_text('10\t100\t100\tU\t0\tunclassified\n90\t900\t0\tR\t1\troot\n20\t200\t0\tD\t10239\t  Viruses\n2\t20\t0\tS\t11588\t    Rift Valley fever virus\n1\t10\t10\tS1\t999\t      strain\n50\t500\t0\tC\t40674\t  Mammalia\n50\t500\t500\tS\t9606\t    Homo sapiens\n20\t200\t200\tD\t2\t  Bacteria\n')
        page=r.screen_section(self.root,'S1',100)
        self.assertIn('600 (60.00%)',page)
        self.assertIn('20 (2.00%)',page)
        self.assertIn('not a diagnosis',page)
    def test_membership_and_support(self):
        run=self.root/'step2/2026-01-01';run.mkdir(parents=True)
        (run/'comparison_manifest.json').write_text(json.dumps({'staged':['S1']}))
        (run/'tree.tre').write_text('((S1:1,S2:1)90:1,(S3:1,S4:1)20:1);')
        self.assertIn('1 of 2',r.tree_section(self.root,'S1'))
        self.assertNotIn('2026-01-01',r.tree_section(self.root,'S10'))
    def test_historical_panel_and_escaping(self):
        (self.root/'panels').mkdir()
        (self.root/'panels/gn.json').write_text(json.dumps({'digest':'newer'}))
        self.typ['reason']='<script>alert(1)</script>'
        self.typ.update(status='untyped',lineage=None)
        self.save()
        page=r.build(self.sample,self.root,self.root)
        self.assertIn('original',page)
        self.assertNotIn('newer',page)
        self.assertNotIn('<script>',page)

if __name__ == '__main__': unittest.main()
