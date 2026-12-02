import sys,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).parents[2]/'bin'))
import rvfv_report_assignments as A

class AssignmentReportTests(unittest.TestCase):
    def test_candidates_cannot_establish_concordance(self):
        r=[dict(segment=s,candidate='C',assignment='',status='unresolved') for s in 'LMS']
        self.assertEqual(A.concordance(r),'Unresolved / incomplete')
    def test_partial_discordance_is_retained(self):
        r=[dict(segment='L',assignment='C',status='assigned'),dict(segment='M',assignment='H',status='assigned')]
        self.assertEqual(A.concordance(r),'Partial discordance; incomplete')
    def test_complete_concordance_needs_three_accepted_segments(self):
        r=[dict(segment=s,assignment='C',status='assigned') for s in 'LMS']
        self.assertEqual(A.concordance(r),'Concordant assignments')
        r[2]['status']='unresolved'
        self.assertEqual(A.concordance(r),'Unresolved / incomplete')
    def test_escaping_and_provenance(self):
        page=A.sample_section(dict(records=[dict(segment='L',accession='<script>',candidate='C',status='unresolved',reason='low coverage')]))
        self.assertNotIn('<script>',page)
        self.assertIn('&lt;script&gt;',page)
        self.assertIn('not support for this new assignment',page)
        self.assertIn('not a calibrated probability',page)
    def test_missing_assignment_file_is_optional(self):
        self.assertEqual(A.sample_section({}),'')
        self.assertEqual(A.run_section([dict(sample='x')]),'')

if __name__=='__main__':unittest.main()
