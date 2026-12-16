"""SpaceFinder's independently refreshed, explicitly enrolled context sources."""
from __future__ import annotations

import argparse, hashlib, importlib, json, os, re, sqlite3, stat, uuid
from contextlib import closing
from datetime import date, datetime, time, timezone
from decimal import Decimal
from pathlib import Path

from context_catalog import Catalog, Observation, pathkey
from context_cli import ADAPTERS, islink
from transfer_registry import Inventory, SCHEMA as TRANSFER_SCHEMA

COLUMNS = "id,strategy,location,config,state,attempt,last_success,error,records,observations"
MAX_ROWS=100_000
MAX_OBSERVATIONS=1_000_000
MAX_BYTES=256*(1<<20)
MAX_PER_RECORD=200_000
VALID_NAME=re.compile(r"[A-Za-z_][A-Za-z_0-9]{0,63}")
SOURCE_NAME=re.compile(r"[a-z][a-z0-9-]{0,47}")
NOTE_EXT={".md",".markdown"}


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def token(x):
    return json.dumps(x,ensure_ascii=False,sort_keys=True,separators=(",",":"))


def digest(x):
    return hashlib.sha256(token(x).encode("utf-8")).hexdigest()


def absolute_path(p,strict=True):
    p=Path(os.path.abspath(os.fspath(p)))
    if strict:
        for part in reversed([p,*p.parents]):
            if islink(part,part.lstat()):
                raise ValueError("linked source paths are not allowed")
    return p.resolve(strict=strict)


def file_revision(st):
    return (st.st_size,st.st_mtime_ns,st.st_ino,st.st_dev)


def related(a,b):
    return a==b or a in b.parents or b in a.parents


class FileSource:
    def snapshots(self,source):
        inventory=source.get("_inventory")
        if inventory and inventory.excluded(""):
            raise ValueError("inventory root excluded")
        root=absolute_path(source['location'])
        if not root.is_dir():
            raise ValueError("enrolled root is not an accessible directory")
        cfg=source["config"]
        roots=[root]
        vault=source["strategy"]=="vault"
        if vault:
            roots=[absolute_path(root / prefix) for prefix in cfg["include"]]
            if any(x==root or root not in x.parents for x in roots):
                raise ValueError("vault include is outside the enrolled root")
        visited={}
        def broken(ex):
            raise ex

        def walk(item):
            if inventory:
                # os.walk classifies entries before callers can prune private
                # paths. Check each name before any metadata or descent.
                pending=[item]
                while pending:
                    parent=pending.pop()
                    st=parent.lstat()
                    if islink(parent,st) or not stat.S_ISDIR(st.st_mode):
                        raise ValueError("inventory directory changed")
                    visited[parent]=file_revision(st)
                    for name in os.listdir(parent):
                        child=parent/name
                        if inventory.excluded(child.relative_to(root).as_posix()):
                            continue
                        info=child.lstat()
                        if islink(child,info):
                            raise ValueError("incomplete inventory: linked entry")
                        if stat.S_ISDIR(info.st_mode):
                            pending.append(child)
                        elif stat.S_ISREG(info.st_mode):
                            yield parent,[name]
                        else:
                            raise ValueError("incomplete inventory: unsupported entry")
                return
            if item.is_file():
                yield item.parent,[item.name]
                return
            if not item.is_dir():
                raise ValueError("enrolled folder/include is not a file or directory")
            for parent,dirs,files in os.walk(item,onerror=broken,followlinks=False):
                parent=Path(parent)
                st=parent.lstat()
                if islink(parent,st) or not stat.S_ISDIR(st.st_mode):
                    raise ValueError("directory changed during the scan")
                visited[parent]=file_revision(st)
                dirs[:]=[i for i in dirs if not (vault and i.startswith("."))
                         and not islink(parent/i,(parent/i).lstat())]
                yield parent,files

        for selected in roots:
            for parent,files in walk(selected):
                for name in files:
                    p=parent/name
                    rel=p.relative_to(root).as_posix()
                    if vault and (p.suffix.lower() not in NOTE_EXT or any(part.startswith(".") for part in p.relative_to(root).parts)):
                        continue
                    st=p.lstat()
                    if islink(p,st) or not stat.S_ISREG(st.st_mode):
                        if inventory:raise ValueError("inventory entry changed")
                        continue
                    ext=p.suffix.lower()
                    content="inventory_only"
                    rows=[Observation("Name",p.name,"inventory"),
                          Observation("Path",rel,"inventory"),
                          Observation("Source URI",p.as_uri(),"provenance","uri"),
                          Observation("Extension",ext,"inventory"),
                          Observation("Size in bytes",str(st.st_size),"inventory","integer"),
                          Observation("Modified time (ns since epoch)",str(st.st_mtime_ns),"inventory","integer")]
                    if cfg["body"]:
                        adapter=ADAPTERS.get(ext)
                        if ext in NOTE_EXT or ext in {".csv",".tsv",".html",".htm",".log",".pptm",".xlsm",".xltx",".xltm"}:
                            adapter="context_office"
                        if adapter:
                            mod=importlib.import_module(adapter)
                            if ext not in mod.EXTENSIONS:
                                raise ValueError("configured extractor does not support this file type")
                            raw=[Observation(**r) for r in mod.extract(p)]
                            rows.extend(raw)
                            content="partial" if any(r.kind=="warning" for r in raw) else "extracted"
                    later=p.lstat()
                    if islink(p,later) or file_revision(st)!=file_revision(later):
                        raise ValueError("file changed during scan; last complete snapshot retained")
                    if inventory:inventory.observe(rel,later)
                    if vault:
                        rows.append(Observation("Note identity","root-relative path","provenance"))
                    rows.append(Observation("Extraction status",content,"inventory"))
                    yield rel, str(st.st_size)+":"+str(st.st_mtime_ns), rows
        for path,rev in visited.items():
            s=path.lstat()
            if islink(path,s) or rev!=file_revision(s):
                raise ValueError("directory changed during scan; last complete snapshot retained")
        absolute_path(root)
        if inventory:inventory.finished=True


def sql_scalar(v,pk=False):
    if type(v) is int:return "integer",str(v)
    if type(v) is str and (not pk or v):return "text",v
    if pk:raise ValueError("primary keys must be nonempty text or integer")
    if type(v) is float and v not in (float("inf"),float("-inf")) and v==v:return "decimal",repr(v)
    if type(v) is Decimal and v.is_finite():return "decimal",str(v)
    if type(v) in (datetime,date,time):return type(v).__name__,v.isoformat()
    if v is None:return "null",""
    if type(v) is bytes and len(v)<=500_000:return "hex",v.hex()
    raise ValueError("unsupported relational value type/size")


class SqliteView:
    def snapshots(self,source):
        p=absolute_path(source["location"])
        def before_read():
            if any(Path(str(p)+x).exists() for x in ("-wal","-shm","-journal")):
                raise ValueError("selected SQLite file has active sidecars; use a quiesced snapshot")
            s=p.lstat()
            if not stat.S_ISREG(s.st_mode):
                raise ValueError("relational source must be an existing regular SQLite file")
            return file_revision(s)
        before=before_read()
        c=sqlite3.connect(p.as_uri()+"?mode=ro&immutable=1",uri=True,timeout=5)
        cfg=source["config"]
        try:
            c.execute("PRAGMA query_only=ON")
            c.execute("PRAGMA trusted_schema=OFF")
            name=cfg["view"]
            if not c.execute("SELECT 1 FROM sqlite_schema WHERE type='view' AND name=?", (name,)).fetchone():
                raise ValueError("selected relational object is not a view")
            allowed={r[1] for r in c.execute('PRAGMA table_info("'+name+'")')}
            fields=[*cfg["pk"],*cfg["columns"]]
            if not set(fields).issubset(allowed):raise ValueError("selected columns or primary key are missing")
            names=",".join('"'+col+'"' for col in fields)
            for raw in c.execute('SELECT '+names+' FROM "'+name+'"'):
                yield relational_row(p.as_uri(),name,fields,len(cfg["pk"]),raw)
        finally:c.close()
        if before != before_read():
            raise ValueError("SQLite snapshot changed during the read")


class MysqlView:
    """Explicit MySQL strategy; secrets are injected through an operator-owned environment."""
    def snapshots(self,source):
        alias=source["location"]
        try:
            from mysql import connector
        except ImportError as ex:
            raise ValueError("MySQL refresh needs the optional mysql-connector-python driver") from ex
        try:
            settings=json.loads(os.environ["SPACEFINDER_MYSQL_"+alias])
            keys={"host","port","database","user","password","ssl_ca"}
            if not isinstance(settings,dict) or set(settings)-keys:
                raise ValueError
            for k in ("host","database","user","password"):
                if not isinstance(settings[k],str) or not settings[k]:
                    raise ValueError
            if type(settings.get("port",3306)) is not int or not 0<settings.get("port",3306)<65536:
                raise ValueError
            if "ssl_ca" in settings and not isinstance(settings["ssl_ca"],str):
                raise ValueError
        except (KeyError,ValueError,TypeError) as ex:
            raise ValueError("missing or invalid private MySQL settings for the enrolled alias") from ex
        cfg=source["config"]
        fields=[*cfg["pk"],*cfg["columns"]]
        name=cfg["view"]
        conn=cur=None
        try:
            conn=connector.connect(**settings,ssl_verify_cert=True,ssl_verify_identity=True,
                                   connection_timeout=8,read_timeout=20,write_timeout=20,
                                   autocommit=False,allow_local_infile=False)
            conn.start_transaction(consistent_snapshot=True,isolation_level="REPEATABLE READ",readonly=True)
            cur=conn.cursor(buffered=True)
            cur.execute("SELECT COUNT(*) FROM information_schema.views WHERE table_schema=DATABASE() AND table_name=%s",(name,))
            result=cur.fetchone()
            if not result or result[0]!=1:
                raise ValueError("selected relational object is not a visible MySQL view")
            cur.close()
            cur=conn.cursor(buffered=False)
            cur.execute("SELECT "+",".join(chr(96)+f+chr(96) for f in fields)+" FROM "+chr(96)+name+chr(96))
            for raw in cur:
                yield relational_row("mysql://"+alias+"/",name,fields,len(cfg["pk"]),raw)
        except Exception as ex:
            # SQL driver exceptions can include hostnames, connection strings,
            # parameters or row values. Never put them in catalog receipts.
            raise ValueError("authorized MySQL view refresh failed; verify driver, TLS, permissions and selected key/columns") from ex
        finally:
            if cur is not None:
                try:cur.close()
                except Exception:pass
            if conn is not None:
                try:conn.rollback()
                except Exception:pass
                try:conn.close()
                except Exception:pass


def relational_row(base,name,fields,key_length,raw):
    key=[sql_scalar(x,pk=True) for x in raw[:key_length]]
    revvals=[sql_scalar(x) for x in raw]
    row_id=digest(key)
    uri=base+"#view="+name+"&key="+row_id
    rows=[Observation("Source URI",uri,"provenance","uri"),
          Observation("Selected view",name,"provenance"),
          Observation("Record kind","relational row","provenance")]
    rows += [Observation(col,v,"view:"+name+":"+col,kind)
             for col,(kind,v) in zip(fields,revvals)]
    return "rows/"+name+"/"+row_id,digest(revvals),rows


STRATEGIES={"folder":FileSource(),"vault":FileSource(),"relational":SqliteView(),"mysql":MysqlView()}


class Sources:
    def __init__(self, db):
        self.path=absolute_path(db,strict=False)
        self.catalog=Catalog(self.path)
        self.db=self.catalog.db
        try:
            self.db.executescript("""
               CREATE TABLE IF NOT EXISTS context_sources(
                    id TEXT PRIMARY KEY,strategy TEXT NOT NULL,location TEXT NOT NULL,config TEXT NOT NULL,
                    state TEXT NOT NULL,attempt TEXT,last_success TEXT,error TEXT,
                    records INTEGER NOT NULL DEFAULT 0,observations INTEGER NOT NULL DEFAULT 0);
               CREATE TEMP TABLE candidate_file(key TEXT PRIMARY KEY,id TEXT NOT NULL,path TEXT NOT NULL,rev TEXT NOT NULL);
               CREATE TEMP TABLE candidate_raw(file TEXT NOT NULL, field TEXT NOT NULL, source TEXT NOT NULL,
                       value TEXT NOT NULL, kind TEXT NOT NULL,PRIMARY KEY(file,field,source,value,kind));
            """)
            self.db.executescript(TRANSFER_SCHEMA)
        except BaseException:
            self.catalog.close()
            raise
    def close(self):self.catalog.close()
    @staticmethod
    def public(row):
        x=dict(row);x["config"]=json.loads(x["config"])
        if x["state"]=="removed":
            x["location"]=None;x["config"]={}
        return x
    def status(self,id):
        r=self.db.execute("SELECT "+COLUMNS+" FROM context_sources WHERE id=?",(id,)).fetchone()
        if r is None:raise ValueError("unknown source")
        return self.public(r)
    def list(self):
        return [self.public(x) for x in self.db.execute("SELECT "+COLUMNS+" FROM context_sources ORDER BY id")]
    def register(self,id,strategy,location,*,include=(),body=False,view=None,pk=(),columns=()):
        if not SOURCE_NAME.fullmatch(id or "") or strategy not in STRATEGIES:
            raise ValueError("invalid source ID or strategy")
        if strategy=="mysql":
            alias=str(location)
            if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,39}",alias):
                raise ValueError("MySQL expects a credential-free uppercase connection alias")
            p=None
        else:p=absolute_path(location)
        if p==self.path or (strategy!="relational" and p in self.path.parents):
            raise ValueError("the catalog cannot be inside a source")
        if strategy=="vault":
            cleaned=[]
            for z in include:
                d,_=pathkey(z)
                e=absolute_path(p / d)
                if p not in e.parents or any(t.startswith(".") for t in e.relative_to(p).parts):
                    raise ValueError("vault include must be a non-hidden descendant")
                if any(related(e,x[1]) for x in cleaned):
                    raise ValueError("duplicate or overlapping vault include")
                cleaned.append((d,e))
            if not cleaned:raise ValueError("vault requires an explicit nonempty include allowlist")
            cfg={"include":[d for d,_ in cleaned],"body":bool(body)}
        elif strategy=="folder":
            if not p.is_dir() or include or view or pk or columns:
                raise ValueError("folder source expects only an allowed directory")
            cfg={"body":bool(body)}
        else:
            if (p is not None and not p.is_file()) or body or include:
                raise ValueError("relational source expects an explicitly selected SQLite file")
            pk=[pk] if isinstance(pk,str) else list(pk)
            columns=list(columns)
            fields=pk+columns
            if (not pk or not columns or len(fields)>64 or not VALID_NAME.fullmatch(view or "") or
                any(not VALID_NAME.fullmatch(x) for x in fields) or
                len(set(x.casefold() for x in fields))!=len(fields)):
                raise ValueError("view, explicit columns, and unique typed key columns are required")
            cfg={"view":view,"pk":pk,"columns":columns}
        self.db.execute("BEGIN IMMEDIATE")
        try:
            for row in self.db.execute("SELECT strategy,location,config,state FROM context_sources"):
                if strategy=="mysql" or row["strategy"]=="mysql":
                    if (strategy==row["strategy"]=="mysql" and row["state"]!="removed" and
                        alias==row["location"] and view.casefold()==json.loads(row["config"])["view"].casefold()):
                        raise ValueError("MySQL view is already enrolled")
                    continue
                q=absolute_path(row["location"],strict=False)
                if row["state"]=="removed":continue
                if strategy==row["strategy"]=="relational":
                    overlap=(p==q and view.casefold()==json.loads(row["config"])["view"].casefold())
                else:
                    overlap=related(p,q)
                if overlap:raise ValueError("source is already enrolled or overlaps an enrolled source")
            row=self.db.execute("SELECT state,location,strategy,config FROM context_sources WHERE id=?",(id,)).fetchone()
            if row is None:
                self.db.execute("INSERT INTO context_sources(id,strategy,location,config,state) VALUES(?,?,?,?,?)",
                                (id,strategy,alias if p is None else str(p),token(cfg),"never"))
            elif (row["state"],row["location"],row["strategy"],row["config"])==("removed",alias if p is None else str(p),strategy,token(cfg)):
                self.db.execute("UPDATE context_sources SET state='never' WHERE id=?",(id,))
            else:raise ValueError("source ID is already assigned; use a different ID")
            self.db.commit()
        except BaseException:
            self.db.rollback();raise
        return self.status(id)
    def set_paused(self,id,paused):
        row=self.status(id)
        if row["state"]=="removed":raise ValueError("removed source must be explicitly re-enrolled")
        state="paused" if paused else ("stale" if row["last_success"] else "never")
        with self.db:
            self.db.execute("UPDATE context_sources SET state=?,attempt=NULL WHERE id=? AND state!='removed'",(state,id))
        return self.status(id)
    def remove(self,id):
        self.status(id)
        with self.db:
            self.db.execute("DELETE FROM transfer_coverage WHERE source=?",(id,))
            self.db.execute("DELETE FROM files WHERE root=?",("source:"+id,))
            self.db.execute("DELETE FROM exclusions WHERE root=?",("source:"+id,))
            self.db.execute("""UPDATE context_sources SET state='removed',attempt=NULL,last_success=NULL,
                             error=NULL,records=0,observations=0 WHERE id=?""",(id,))
        return self.status(id)
    def refresh(self,id):
        r=self.status(id)
        if r["state"] in {"removed","paused"}:return r
        a=uuid.uuid4().hex
        namespace="source:"+id
        with self.db:
            if not self.db.execute("""UPDATE context_sources SET attempt=? WHERE id=?
                                    AND state NOT IN ('removed','paused')""",(a,id)).rowcount:
                return self.status(id)
        n=total=byte_count=0
        # Staging tables are private and connection-local. A cancelled or malformed
        # snapshot never modifies live per-source observations.
        try:
            inventory=None
            if r["strategy"]=="folder" and r["config"].get("body") is False:
                inventory=Inventory(self.db,id)
                r["_inventory"]=inventory
            with self.db:
                self.db.execute("DELETE FROM candidate_file");self.db.execute("DELETE FROM candidate_raw")
                with closing(STRATEGIES[r["strategy"]].snapshots(r)) as snapshot:
                    for rel,rev,observations in snapshot:
                        p,k=pathkey(rel)
                        f=str(uuid.uuid5(uuid.NAMESPACE_URL,json.dumps([namespace,k],ensure_ascii=False)))
                        if not isinstance(rev,str) or not rev or len(rev)>2048 or len(observations)>MAX_PER_RECORD:
                            raise ValueError("invalid or oversized source record")
                        n+=1
                        if n>MAX_ROWS:raise ValueError("source snapshot exceeds the local record budget")
                        total+=len(observations)
                        self.db.execute("INSERT INTO candidate_file VALUES(?,?,?,?)",(k,f,p,rev))
                        packed=[]
                        for o in observations:
                            o.validate()
                            byte_count+=sum(len(s.encode("utf8")) for s in (o.field,o.source,o.value,o.kind))
                            if n>MAX_ROWS or total>MAX_OBSERVATIONS or byte_count>MAX_BYTES:
                                raise ValueError("source snapshot exceeds the local staging budget")
                            packed.append((f,o.field,o.source,o.value,o.kind))
                        self.db.executemany("INSERT OR IGNORE INTO candidate_raw VALUES(?,?,?,?,?)",packed)
            self.db.execute("BEGIN IMMEDIATE")
            # If a UI or CLI paused/removed/restarted this source during staging,
            # discard the superseded attempt without touching any other source.
            if self.db.execute("SELECT attempt FROM context_sources WHERE id=?",(id,)).fetchone()[0]!=a:
                self.db.rollback()
                return self.status(id)
            self.db.execute("UPDATE files SET present=0 WHERE root=? AND key NOT IN (SELECT key FROM candidate_file)",(namespace,))
            self.db.execute("""INSERT INTO files
                    SELECT id,?,path,key,rev,1 FROM candidate_file WHERE 1
                    ON CONFLICT(id) DO UPDATE SET path=excluded.path,rev=excluded.rev,present=1""",(namespace,))
            self.db.execute("DELETE FROM raw WHERE file IN (SELECT id FROM files WHERE root=?)",(namespace,))
            self.db.execute("INSERT INTO raw SELECT * FROM candidate_raw")
            active=self.db.execute("SELECT count(*) FROM candidate_raw").fetchone()[0]
            completed=stamp()
            if inventory:inventory.commit(self.db,completed,n)
            self.db.execute("""UPDATE context_sources SET state='current',attempt=NULL,last_success=?,
                            error=NULL,records=?,observations=? WHERE id=?""",(completed,n,active,id))
            self.db.commit()
        except Exception as e:
            self.db.rollback()
            if isinstance(e,sqlite3.IntegrityError):
                detail="snapshot contains a duplicate stable key or conflicting record"
            elif isinstance(e,(OSError,sqlite3.Error)):
                detail="source or catalog unavailable ("+type(e).__name__+")"
            elif isinstance(e,ValueError):
                detail=str(e)[:300]
            else:
                detail="snapshot failed ("+type(e).__name__+")"
            with self.db:
                self.db.execute("""UPDATE context_sources SET state=CASE WHEN last_success IS NULL THEN 'error'
                                ELSE 'stale' END, attempt=NULL,error=? WHERE id=? AND attempt=?""",(detail,id,a))
        return self.status(id)
    def refresh_all(self):
        return [self.refresh(r["id"]) for r in self.list() if r["state"] not in {"paused","removed"}]


def desktop_db(disk_index):
    p=Path(disk_index).expanduser().resolve()
    return p.with_name(p.stem+".context-sources.sqlite")


def main(argv=None):
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db",type=Path,required=True,help="private local context catalog, not the disk-usage DB")
    sub=ap.add_subparsers(dest="command",required=True)
    reg=sub.add_parser("add")
    reg.add_argument("id");reg.add_argument("strategy",choices=STRATEGIES);reg.add_argument("location")
    reg.add_argument("--include",action="append",default=[]);reg.add_argument("--body",action="store_true")
    reg.add_argument("--view");reg.add_argument("--pk",action="append",default=[]);reg.add_argument("--column",action="append",default=[])
    sub.add_parser("list");sub.add_parser("refresh-all")
    for cmd in ("show","refresh","pause","resume","remove"):
        p=sub.add_parser(cmd);p.add_argument("id")
    p=sub.add_parser("search");p.add_argument("query")
    p=sub.add_parser("export-rdf");p.add_argument("output",type=Path)
    a=ap.parse_args(argv)
    s=None
    try:
        # Check this before Catalog can initialize a mistaken input file.
        if a.command=="add" and a.strategy!="mysql" and related(a.db.resolve(),Path(a.location).resolve()) and (a.db.resolve()==Path(a.location).resolve() or Path(a.location).is_dir()):
            raise ValueError("the private catalog must be outside the source")
        s=Sources(a.db)
        if a.command=="add":out=s.register(a.id,a.strategy,a.location,include=a.include,body=a.body,view=a.view,pk=a.pk,columns=a.column)
        elif a.command=="list":out=s.list()
        elif a.command=="refresh-all":out=s.refresh_all()
        elif a.command=="show":out=s.status(a.id)
        elif a.command=="refresh":out=s.refresh(a.id)
        elif a.command in ("pause","resume"):out=s.set_paused(a.id,a.command=="pause")
        elif a.command=="remove":out=s.remove(a.id)
        elif a.command=="search":out=s.catalog.search(a.query)
        else:
            if a.output.exists() or a.output.resolve()==s.path:
                raise ValueError("RDF export requires a new file outside the sources")
            output=a.output.resolve()
            if any(r["strategy"]!="mysql" and r["location"] and related(output,Path(r["location"])) for r in s.list()):
                raise ValueError("RDF export must be outside enrolled sources")
            s.catalog.export_rdf(output)
            out={"export":str(output)}
        print(json.dumps(out,ensure_ascii=True))
        relevant=(out if isinstance(out,list) else [out])
        if a.command in ("refresh","refresh-all") and any(x["state"] in {"stale","error"} for x in relevant):
            return 1
        return 0
    except (ValueError,OSError,sqlite3.Error) as e:
        ap.exit(2,str(e)+"\n")
    finally:
        if s is not None:s.close()


if __name__=="__main__":
    raise SystemExit(main())
