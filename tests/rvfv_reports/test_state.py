import json
import sys
import tempfile
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parents[2] / 'bin'))
sys.path.insert(0, str(Path(__file__).parents[2] / 'backend'))
import rvfv_report_state as state
from app import rvfv_mode
from fastapi import HTTPException

class SavedResultTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name) / 'demo'
        self.sample = self.project / 'step1' / 'one'
        self.sample.mkdir(parents=True)
    def save(self, name, data):
        (self.sample / name).write_text(json.dumps(data))
    def test_m_only_never_supplies_l_or_s(self):
        self.save('rvfv_gn_type.json', {'status':'typed', 'lineage':'C'})
        self.save('rvfv_linked_segments.json', {'records':[{'segment':'L','published_lineage':'C'}]})
        result=state.sample_summary(self.sample)
        self.assertEqual(result['gn']['lineage'],'C')
        self.assertTrue(all(r['assignment'] is None for r in result['segment_typing']['records']))
        self.assertEqual(result['concordance'],'Unresolved / incomplete')
    def test_unresolved_assignment_does_not_count(self):
        self.save('rvfv_segment_type.json', {'records':[{'segment':s,'status':'unresolved','assignment':'C','candidate':'C'} for s in 'LMS']})
        result=state.segment_result(self.sample)
        self.assertTrue(all(r['assignment'] is None for r in result['records']))
        self.assertEqual(state.concordance(result['records']), 'Unresolved / incomplete')
    def test_duplicate_and_malformed_records_are_unavailable(self):
        self.save('rvfv_segment_type.json', {'records':[None, {'segment':'L','status':'assigned','assignment':'C'}, {'segment':'L','status':'assigned','assignment':'D'}]})
        result=state.segment_result(self.sample)
        self.assertEqual(result['records'][0]['status'],'unavailable')
        self.assertIn('Duplicate',result['records'][0]['reason'])
    def test_confidence_preserved_without_deriving_probability(self):
        self.save('rvfv_segment_type.json', {'records':[{'segment':'M','status':'assigned','assignment':'C','confidence':'Saved evidence label'}]})
        self.assertEqual(state.segment_result(self.sample)['records'][1]['confidence'],'Saved evidence label')
    def test_record_linkage_disagreement_is_visible(self):
        self.save('rvfv_segment_type.json', {'records':[{'segment':'L','status':'assigned','assignment':'C','accession':'ID1'}]})
        self.save('rvfv_linked_segments.json', {'records':[{'segment':'L','accession_version':'ID2.1'}]})
        result=state.segment_result(self.sample)
        self.assertEqual(result['records'][0]['assignment'],'C')
        self.assertIn('ID1',result['report_warnings'][0])
        self.assertIn('ID2.1',result['report_warnings'][0])
    def test_report_stale_after_changed_input(self):
        self.save('rvfv_consensus.json', {'reference':'old'})
        self.save('rvfv_report_status.json', {'inputs':state.fingerprint(self.sample)})
        self.assertFalse(state.sample_summary(self.sample)['report_stale'])
        self.save('rvfv_consensus.json', {'reference':'new'})
        self.assertTrue(state.sample_summary(self.sample)['report_stale'])
    def routes(self, mode='rvfv'):
        self.jobs=[]
        router=rvfv_mode.make_router(lambda:{},lambda cfg,p:self.project,lambda p:mode,lambda cfg:self.project/'lib',lambda **kw:self.jobs.append(kw) or 'j1',lambda:{},self.project,lambda *a:{})
        return {r.endpoint.__name__:r.endpoint for r in router.routes}
    def test_report_endpoint_is_presentation_only(self):
        routes=self.routes()
        self.assertEqual(routes['rvfv_reports_generate']('demo')['analysis_rerun'],False)
        cmd=self.jobs[0]['command']
        self.assertIn('rvfv_sample_report.py',cmd)
        self.assertNotIn('gn_type.py',cmd)
        self.assertNotIn('segment_type.py',cmd)
        self.assertEqual(len(routes['rvfv_results']('demo')['samples']),1)
    def test_report_endpoint_restricts_paths_and_modes(self):
        routes=self.routes()
        (self.sample/'one_RVFV_report.html').write_text('ok')
        self.assertEqual(routes['rvfv_report_file']('demo','step1/one/one_RVFV_report.html').media_type,'text/html')
        for path in ('../../outside.html','step1/one/rvfv_consensus.json','/etc/passwd'):
            with self.assertRaises(HTTPException):routes['rvfv_report_file']('demo',path)
        outside=Path(self.tmp.name)/'outside.html';outside.write_text('private')
        target=self.sample/'one_RVFV_report.html';target.unlink();target.symlink_to(outside)
        with self.assertRaises(HTTPException):routes['rvfv_report_file']('demo','step1/one/one_RVFV_report.html')
        with self.assertRaises(HTTPException):self.routes('fmdv')['rvfv_results']('demo')

if __name__=='__main__':unittest.main()
