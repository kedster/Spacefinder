"""Local, read-only-to-sources context catalog and atomically replaced RDF projection."""
from dataclasses import dataclass
import json, pathlib, sqlite3, unicodedata, uuid
from tempfile import NamedTemporaryFile
NS='urn:spacefinder:'
APP_ID=0x53464358
SCHEMA="""
CREATE TABLE IF NOT EXISTS files(id TEXT PRIMARY KEY,root TEXT NOT NULL,path TEXT NOT NULL,key TEXT NOT NULL,
 rev TEXT NOT NULL,present INTEGER NOT NULL CHECK(present IN(0,1)),UNIQUE(root,key));
CREATE TABLE IF NOT EXISTS raw(file TEXT NOT NULL REFERENCES files(id) ON DELETE CASCADE,
 field TEXT NOT NULL, source TEXT NOT NULL, value TEXT NOT NULL, kind TEXT NOT NULL,
 PRIMARY KEY(file,field,source,value,kind));
CREATE TABLE IF NOT EXISTS corrections(file TEXT NOT NULL REFERENCES files(id) ON DELETE CASCADE,
 field TEXT NOT NULL, source TEXT NOT NULL, value TEXT NOT NULL, kind TEXT NOT NULL,
 PRIMARY KEY(file,field,source));
CREATE TABLE IF NOT EXISTS exclusions(root TEXT NOT NULL,key TEXT NOT NULL,tree INTEGER NOT NULL,
 field TEXT NOT NULL,source TEXT NOT NULL,PRIMARY KEY(root,key,tree,field,source));
CREATE VIEW IF NOT EXISTS active_observations AS
 WITH rows(file,field,source,value,kind,edited) AS (
 SELECT r.file,r.field,r.source,r.value,r.kind,0 FROM raw r WHERE NOT EXISTS(
 SELECT 1 FROM corrections c WHERE c.file=r.file AND c.field=r.field AND c.source=r.source)
 UNION ALL SELECT c.file,c.field,c.source,c.value,c.kind,1 FROM corrections c)
 SELECT f.id AS file_id,f.root,f.path,f.rev,rows.field,rows.source,rows.value,rows.kind,rows.edited
 FROM files f JOIN rows ON rows.file=f.id WHERE f.present=1 AND NOT EXISTS (
 SELECT 1 FROM exclusions e WHERE e.root=f.root
 AND (e.key=f.key OR (e.tree=1 AND (e.key='' OR substr(f.key,1,length(e.key)+1)=e.key||'/')))
 AND (e.field='' OR e.field=rows.field) AND (e.source='' OR e.source=rows.source));
"""
@dataclass(frozen=True)
class Observation:
 field:str
 value:str
 source:str
 kind:str='text'
 def validate(self):
  if not all(isinstance(x,str) for x in (self.field,self.value,self.source,self.kind)):raise ValueError('expected text observation')
  if not self.field.strip() or not self.source.strip() or not self.kind.strip() or max(len(self.field),len(self.source),len(self.kind))>2048 or len(self.value)>1_000_000:raise ValueError('invalid observation size')
  for x in (self.field,self.value,self.source,self.kind):x.encode('utf-8')
  return self
def pathkey(rel,allow_root=False):
 if not isinstance(rel,str):raise ValueError('expected path text')
 d=rel.replace('\\','/')
 if not d and allow_root:return '', ''
 if '\0' in d or ':' in d or any(x in ('','.','..') for x in d.split('/')): raise ValueError('expected root-relative file path')
 return d,unicodedata.normalize('NFC',d).casefold()
class Catalog:
 def __init__(self,p):
  self.db=sqlite3.connect(p,timeout=15)
  self.db.row_factory=sqlite3.Row
  if self.db.execute('pragma application_id').fetchone()[0] not in (0,APP_ID) or (self.db.execute('pragma application_id').fetchone()[0]==0 and self.db.execute("select 1 from sqlite_master limit 1").fetchone()):
   self.db.close();raise ValueError('not a SpaceFinder context database')
  self.db.execute('pragma foreign_keys=on')
  self.db.execute(f'pragma application_id={APP_ID}')
  self.db.executescript(SCHEMA)
 def close(self):self.db.close()
 def ingest(self,root,rel,revision,observations):
  if not root or not revision:raise ValueError('root and revision are required')
  display,key=pathkey(rel)
  file_id=str(uuid.uuid5(uuid.NAMESPACE_URL,json.dumps([root,key],ensure_ascii=False)))
  rs=[o.validate() for o in observations]
  if len(rs)>200_000:raise ValueError('observation count exceeds file budget')
  with self.db:
   self.db.execute('INSERT INTO files VALUES(?,?,?,?,?,1) ON CONFLICT(id) DO UPDATE SET path=excluded.path,rev=excluded.rev,present=1',(file_id,root,display,key,revision))
   self.db.execute('DELETE FROM raw WHERE file=?',(file_id,))
   self.db.executemany('INSERT OR IGNORE INTO raw VALUES(?,?,?,?,?)',[(file_id,o.field,o.source,o.value,o.kind) for o in rs])
  return file_id
 def correct(self,root,rel,observation):
  _,key=pathkey(rel); o=observation.validate()
  found=self.db.execute('SELECT id FROM files WHERE root=? AND key=?',(root,key)).fetchone()
  if not found:raise KeyError(rel)
  with self.db:self.db.execute('INSERT OR REPLACE INTO corrections VALUES(?,?,?,?,?)',(found[0],o.field,o.source,o.value,o.kind))
 def exclude(self,root,rel,field='',source='',tree=False):
  _,key=pathkey(rel,tree)
  with self.db:self.db.execute('INSERT OR IGNORE INTO exclusions VALUES(?,?,?,?,?)',(root,key,int(tree),field,source))
 def restore(self,root,rel,field='',source='',tree=False):
  _,key=pathkey(rel,tree)
  with self.db:self.db.execute('DELETE FROM exclusions WHERE root=? AND key=? AND tree=? AND field=? AND source=?',(root,key,int(tree),field,source))
 def reconcile(self,root,all_present,*,complete):
  if not complete:return 0
  keys=[(pathkey(r)[1],) for r in all_present]
  with self.db:
   self.db.execute('CREATE TEMP TABLE IF NOT EXISTS seen(key TEXT PRIMARY KEY)')
   self.db.execute('DELETE FROM seen')
   self.db.executemany('INSERT OR IGNORE INTO seen VALUES(?)',keys)
   return self.db.execute('UPDATE files SET present=0 WHERE root=? AND present=1 AND NOT EXISTS(SELECT 1 FROM seen WHERE seen.key=files.key)',(root,)).rowcount
 def search(self,q,limit=100):
  cap=min(500,max(1,limit))
  sq='SELECT * FROM active_observations WHERE instr(lower(path),lower(?)) OR instr(lower(field),lower(?)) OR instr(lower(value),lower(?)) ORDER BY path,field,source,value LIMIT ?'
  return [dict(r) for r in self.db.execute(sq,(q,q,q,cap))]
 def export_rdf(self,dest):
  p=pathlib.Path(dest)
  with NamedTemporaryFile('w',delete=False,dir=p.parent,encoding='utf8',newline='\n') as f:
   tmp=pathlib.Path(f.name)
   try:
    for r in self.db.execute('SELECT * FROM active_observations ORDER BY file_id,field,source,value,kind'):
     data=dict(r); fid=data['file_id']; obs=str(uuid.uuid5(uuid.NAMESPACE_URL,json.dumps(data,ensure_ascii=False,sort_keys=True)))
     s=f'<{NS}observation:{obs}>'; file=f'<{NS}file:{fid}>'
     f.write(f'{file} <{NS}hasObservation> {s} .\n')
     for k,v in data.items():
      if k=='file_id':continue
      f.write(f'{s} <{NS}{k}> {json.dumps(str(v),ensure_ascii=False)} .\n')
    f.flush();f.close();tmp.replace(p)
   finally:
    tmp.unlink(missing_ok=True)
