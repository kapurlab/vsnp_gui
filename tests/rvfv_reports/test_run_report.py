import sys
import tempfile
import json
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).parents[2]/'bin'))
import rvfv_run_report as R

class RunReportTests(unittest.TestCase):
    def test_missing_calls_and_unknown_provenance_stay_visible(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)
            for name in ['Called','Missing','Unresolved']:(p/'step1'/name).mkdir(parents=True)
            (p/'step1/Called/rvfv_gn_type.json').write_text(json.dumps({'status':'typed','lineage':'C','scheme':'Scheme','panel':{'digest':'old'},'best':{'identity':99}}))
            (p/'step1/Called/imported_sequence.json').write_text('{"reads":"simulated"}')
            (p/'step1/Unresolved/rvfv_gn_type.json').write_text('{"status":"unresolved","reason":"Cross-lineage tie"}')
            page=R.build(p)
            self.assertIn('1 of 3',page)
            self.assertIn('Cross-lineage tie',page)
            self.assertIn('provenance is not recorded for 2',page)
            self.assertIn('different or missing scheme/panel',page)
            self.assertEqual(len(R.collect(p,['Missing'])),1)
            self.assertTrue(R.write_report(p,True))
    def test_failure_does_not_raise(self):
        self.assertFalse(R.write_report(Path('/nonexistent-report-fixture'),True))

if __name__=='__main__':unittest.main()

class LinkedOnlyReportTests(unittest.TestCase):
    def test_missing_original_call_is_reported_in_project_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp);d=p/'step1/Missing';d.mkdir(parents=True)
            (d/'rvfv_linked_segments.json').write_text('{"records":[{"segment":"M","accession_version":"EXAMPLE.1","tree_status":"Included in segment tree"}]}')
            import rvfv_sample_report as S
            self.assertEqual(S.main(['--project',str(p),'--lib',str(p/'library'),'--no-pdf']),0)
            page=(d/'Missing_RVFV_report.html').read_text()
            self.assertIn('Original M consensus or Gn typing result is missing',page)
            self.assertIn('EXAMPLE.1',page)
            self.assertNotIn('Lineage C',page)
