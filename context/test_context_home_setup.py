import hashlib,json,pathlib,tempfile,unittest
from context_home_setup import verify_payload
class PackTests(unittest.TestCase):
 def test_missing_required_capability_is_not_a_pass(self):
  with tempfile.TemporaryDirectory() as temp:
   p=pathlib.Path(temp)
   (p/'manifest.json').write_text('{"version":1,"packs":[]}',encoding='utf8')
   r=verify_payload(p)
   self.assertFalse(r['ready']);self.assertIn('core',r['missing_required'])
 def test_bad_hash_and_path_traversal(self):
  with tempfile.TemporaryDirectory() as temp:
   p=pathlib.Path(temp);(p/'local').write_bytes(b'actual')
   def run(target,digest):
    (p/'manifest.json').write_text(json.dumps(dict(version=1,packs=[dict(name='core',files=[dict(path=target,sha256=digest,bytes=6)])])),encoding='utf8')
    return verify_payload(p)
   h=hashlib.sha256(b'actual').hexdigest()
   self.assertFalse(run('../local',h)['ready'])
   self.assertFalse(run('local','0'*64)['ready'])
   self.assertTrue(run('local',h)['ready'])
if __name__=='__main__':unittest.main()
