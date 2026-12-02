import hashlib
import json
import unittest
import test_state

class SavedTreeViewTests(unittest.TestCase):
    setUp = test_state.SavedResultTests.setUp
    routes = test_state.SavedResultTests.routes
    def test_tree_view_is_read_only_and_escapes_labels(self):
        run=self.project/'step2'/'saved';run.mkdir(parents=True)
        (run/'comparison_manifest.json').write_text(json.dumps({'staged':['one']}))
        tree=run/'context.treefile';tree.write_text('(one:1,(panel:1,context:1)42:1);')
        tree.with_suffix('.treefile.json').write_text(json.dumps({'segment':'M','sequence_source':'<script>bad</script>'}))
        before={str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in self.project.rglob('*') if p.is_file()}
        body=self.routes()['rvfv_saved_trees']('demo').body.decode()
        self.assertIn('<svg',body)
        self.assertIn('42',body)
        self.assertIn('Recorded node labels',body)
        self.assertNotIn('<script>bad</script>',body)
        self.assertEqual(self.jobs,[])
        self.assertEqual(before,{str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in self.project.rglob('*') if p.is_file()})
    def test_empty_tree_view_is_explicit(self):
        body=self.routes()['rvfv_saved_trees']('demo').body.decode()
        self.assertIn('No readable saved tree',body)
        self.assertEqual(self.jobs,[])
