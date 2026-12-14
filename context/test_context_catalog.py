import pathlib,tempfile,unittest
from context_catalog import Catalog, Observation
class CatalogTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory()
  self.cat=Catalog(pathlib.Path(self.tmp.name)/'context.db')
 def tearDown(self):
  self.cat.close();self.tmp.cleanup()
 def put(self,rel='lesson/one.docx',revision='r1'):
  return self.cat.ingest('drive-1',rel,revision,[Observation('Novel field','a new raw value','core.xml'),Observation('Title','Original','core.xml')])
 def test_unknown_visible_and_provenance(self):
  file_id=self.put()
  self.assertEqual(self.cat.search('new raw')[0]['file_id'],file_id)
  self.assertEqual(self.cat.search('new raw')[0]['source'],'core.xml')
 def test_override_and_exclusion_survive_rescan(self):
  self.put()
  self.cat.correct('drive-1','lesson/one.docx',Observation('Title','Preferred','core.xml'))
  self.put(revision='r2')
  self.assertEqual(self.cat.search('preferred')[0]['value'],'Preferred')
  self.assertFalse(self.cat.search('Original'))
  self.cat.exclude('drive-1','lesson/one.docx')
  self.put(revision='r3')
  self.assertFalse(self.cat.search('preferred'))
  self.cat.restore('drive-1','lesson/one.docx')
  self.assertTrue(self.cat.search('preferred'))
 def test_reconcile_requires_complete(self):
  self.put()
  self.assertEqual(self.cat.reconcile('drive-1',[],complete=False),0)
  self.assertTrue(self.cat.search('Original'))
  self.assertEqual(self.cat.reconcile('drive-1',[],complete=True),1)
  self.assertFalse(self.cat.search('Original'))
 def test_folder_excludes_descendant_but_not_neighbor(self):
  self.put(); self.put('lessonsafe/one.docx')
  self.cat.exclude('drive-1','lesson',tree=True)
  self.assertEqual(len(self.cat.search('Original')),1)
 def test_rdf_never_exports_suppressed_rows(self):
  self.put(); self.cat.exclude('drive-1','lesson/one.docx',field='Novel field',source='core.xml')
  p=pathlib.Path(self.tmp.name)/'context.nt'
  self.cat.export_rdf(p)
  t=p.read_text(encoding='utf8')
  self.assertIn('Original',t);self.assertNotIn('a new raw value',t)
if __name__=='__main__':unittest.main()
