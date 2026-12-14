import pathlib,tempfile,unittest
from context_catalog import Catalog
from context_cli import scan
class ScanTests(unittest.TestCase):
 def test_binary_or_cad_still_indexed_and_deletion_updates(self):
  with tempfile.TemporaryDirectory() as d:
   outer=pathlib.Path(d); root=outer/'src'; root.mkdir()
   f=root/'gear.sldprt'; f.write_bytes(b'Never interpret this as a document')
   c=Catalog(outer/'context.sqlite')
   try:
    self.assertEqual(scan(c,root,'synthetic')['counts']['inventory_only'],1)
    self.assertTrue(c.search('gear.sldprt'));self.assertEqual(f.read_bytes(),b'Never interpret this as a document')
    f.unlink();self.assertEqual(scan(c,root,'synthetic',reconcile=True)['counts']['withdrawn'],1)
    self.assertFalse(c.search('gear.sldprt'))
   finally:c.close()
if __name__=='__main__':unittest.main()
