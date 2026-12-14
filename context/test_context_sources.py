import json, pathlib, sqlite3, tempfile, unittest, os, sys, types
from unittest.mock import patch
from contextlib import closing

from context_sources import Sources

class SourcesTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.d=pathlib.Path(tmp.name)
        self.db=self.d/'private'/'context.sqlite'
        self.db.parent.mkdir()
        self.root=self.d/'folder'; self.root.mkdir()
        self.vault=self.d/'vault'; self.vault.mkdir()
        self.selected=self.vault/'Selected'; self.selected.mkdir()
        self.source=self.d/'sample.sqlite'
        with closing(sqlite3.connect(self.source)) as c:
            c.executescript('CREATE TABLE input(id INTEGER PRIMARY KEY, label TEXT, note TEXT); '
                            "INSERT INTO input VALUES(1,'sql sentinel','never select'); "
                            'CREATE VIEW vetted AS SELECT id,label,note FROM input; '
                            'CREATE VIEW duplicated AS SELECT 1 AS id,label FROM input UNION ALL SELECT 1,label FROM input;')
        self.s=Sources(self.db);self.addCleanup(self.s.close)

    def test_independent_refresh_pause_stale_and_remove(self):
        (self.root/'file.txt').write_text('folder sentinel',encoding='utf8')
        (self.selected/'note.md').write_text('vault sentinel',encoding='utf8')
        (self.vault/'blocked.md').write_text('vault should not include this',encoding='utf8')
        self.s.register('one','folder',self.root,body=True)
        self.s.register('two','vault',self.vault,include=['Selected'],body=True)
        self.s.register('three','relational',self.source,view='vetted',pk='id',columns=['label'])
        self.assertEqual({r['state'] for r in self.s.refresh_all()},{'current'})
        self.assertEqual({r['root'] for r in self.s.catalog.search('sentinel')},{'source:one','source:two','source:three'})
        self.assertFalse(self.s.catalog.search('never select'))
        self.assertFalse(self.s.catalog.search('should not'))
        before=self.s.status('one')['last_success']
        self.root.rename(self.d/'offline')
        self.assertEqual(self.s.refresh('one')['state'],'stale')
        self.assertEqual(self.s.status('one')['last_success'],before)
        self.assertTrue(self.s.catalog.search('folder sentinel'))
        self.s.set_paused('three',True)
        self.assertEqual(self.s.refresh('three')['state'],'paused')
        self.assertTrue(self.s.catalog.search('sql sentinel'))
        self.s.remove('two')
        self.assertEqual(self.s.status('two')['state'],'removed')
        self.assertFalse(self.s.catalog.search('vault sentinel'))
        self.assertTrue((self.selected/'note.md').is_file())
        self.assertTrue(self.s.catalog.search('sql sentinel'))

    def test_fresh_snapshot_deletes_missing_with_stable_ids(self):
        p=self.root/'one.txt';p.write_text('FIRST',encoding='utf8')
        q=self.root/'two.txt';q.write_text('SECOND',encoding='utf8')
        self.s.register('one','folder',self.root,body=True)
        self.s.refresh('one')
        old=self.s.catalog.search('FIRST')[0]['file_id']
        q.unlink();p.write_text('AFTER',encoding='utf8')
        self.assertEqual(self.s.refresh('one')['records'],1)
        self.assertFalse(self.s.catalog.search('SECOND'))
        self.assertEqual(self.s.catalog.search('AFTER')[0]['file_id'],old)

    def test_duplicate_pk_never_activates(self):
        self.s.register('three','relational',self.source,view='duplicated',pk='id',columns=['label'])
        row=self.s.refresh('three')
        self.assertEqual(row['state'],'error')
        self.assertFalse(self.s.catalog.search('sql sentinel'))

    def test_vault_default_no_body_and_no_duplicate_roots(self):
        note=self.selected/'note.md';note.write_text('body sentinel',encoding='utf8')
        private=self.selected/'.obsidian';private.mkdir()
        (private/'private.md').write_text('private sentinel',encoding='utf8')
        self.s.register('two','vault',self.vault,include=['Selected'])
        self.assertEqual(self.s.refresh('two')['records'],1)
        self.assertFalse(self.s.catalog.search('body sentinel'))
        with self.assertRaises(ValueError):
            self.s.register('dup','folder',self.selected)
        with self.assertRaises(ValueError):
            self.s.register('broad','vault',self.d)

    def test_empty_selection_never_erases_previous_vault(self):
        p=self.selected/'note.md';p.write_text('retained',encoding='utf8')
        self.s.register('v','vault',self.vault,include=['Selected'],body=True)
        self.s.refresh('v')
        self.selected.rename(self.vault/'unavailable')
        self.assertEqual(self.s.refresh('v')['state'],'stale')
        self.assertTrue(self.s.catalog.search('retained'))

    def test_view_and_columns_are_explicit_and_read_only(self):
        before=self.source.read_bytes()
        self.s.register('three','relational',self.source,view='vetted',pk='id',columns=['label'])
        self.s.refresh('three')
        self.assertEqual(self.source.read_bytes(),before)
        self.assertFalse(list(self.d.glob('sample.sqlite-*')))
        with self.assertRaises(ValueError):
            self.s.register('four','relational',self.source,view='vetted; DROP',pk='id',columns=['label'])
        self.s.register('four','relational',self.source,view='input',pk='id',columns=['label'])
        self.assertEqual(self.s.refresh('four')['state'],'error')

    def test_mysql_explicit_refresh_fake_reorder_and_secret_failure(self):
        auth={"host":"db.invalid","port":3306,"database":"sample","user":"reader","password":"dont-leak"}
        calls=[]
        rows=[(1,"en","original"),(2,"es","segundo")]
        class Cursor:
            def execute(self,sql,args=None):
                calls.append((sql,args))
            def fetchone(self): return (1,)
            def __iter__(self): return iter(rows)
            def close(self): pass
        class Connection:
            def start_transaction(self,**opts): calls.append(opts)
            def cursor(self,**opts): return Cursor()
            def rollback(self):calls.append("rollback")
            def close(self):calls.append("close")
        def connect(**kwargs):
            calls.append({k:v for k,v in kwargs.items() if k!="password"})
            return Connection()
        mod=types.ModuleType("mysql");mod.connector=types.SimpleNamespace(connect=connect)
        self.s.register("warehouse","mysql","WAREHOUSE",view="vetted",pk=["id","language"],columns=["label"])
        self.assertEqual(calls,[])
        with patch.dict(sys.modules,{"mysql":mod}), patch.dict(os.environ,{"SPACEFINDER_MYSQL_WAREHOUSE":json.dumps(auth)}):
            self.assertEqual(self.s.refresh("warehouse")["state"],"current")
            old=self.s.catalog.search("original")[0]["file_id"]
            rows.reverse()
            self.assertEqual(self.s.refresh("warehouse")["state"],"current")
            self.assertEqual(self.s.catalog.search("original")[0]["file_id"],old)
            rows.append(rows[0])
            self.assertEqual(self.s.refresh("warehouse")["state"],"stale")
            self.assertTrue(self.s.catalog.search("original"))
            def failure(**kwargs): raise RuntimeError("dont-leak")
            mod.connector.connect=failure
            self.assertNotIn("dont-leak",json.dumps(self.s.refresh("warehouse")))
        self.assertTrue(any(isinstance(x,dict) and x.get("readonly") for x in calls))
        self.assertTrue(any(isinstance(x,dict) and x.get("ssl_verify_identity") for x in calls))
        self.assertNotIn("dont-leak",json.dumps(self.s.status("warehouse")))

if __name__=='__main__':
    unittest.main()
