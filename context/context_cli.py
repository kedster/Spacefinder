"""Context scan CLI for the staged Home Box build; never modifies source files."""
import argparse, collections, importlib, json, os, pathlib, stat, sys
from context_catalog import Catalog, Observation
ADAPTERS={
 '.pdf':'context_documents','.docx':'context_documents','.docm':'context_documents','.dotx':'context_documents','.dotm':'context_documents',
 '.xlsx':'context_office','.xlsm':'context_office','.xls':'context_office','.pptx':'context_office','.txt':'context_office',
 '.csv':'context_office','.md':'context_office','.html':'context_office','.htm':'context_office',
 '.jpg':'context_media','.jpeg':'context_media','.png':'context_media','.gif':'context_media','.bmp':'context_media',
 '.tif':'context_media','.tiff':'context_media','.webp':'context_media','.heic':'context_media',
 '.mp4':'context_media','.mov':'context_media','.avi':'context_media','.mkv':'context_media','.wmv':'context_media'}
REPARSE=0x400
def islink(p,s):
 return p.is_symlink() or bool(getattr(s,'st_file_attributes',0)&REPARSE)
def scan(catalog,root,root_id,*,reconcile=False):
 if islink(root,root.lstat()):raise ValueError('select the real root, not a linked path')
 root=root.resolve(strict=True)
 if not root.is_dir():raise ValueError('root must be a directory')
 all_present=[];tally=collections.Counter();errors=collections.Counter()
 def walk_error(_):errors['directory_unreadable']+=1
 for parent,dirs,files in os.walk(root,topdown=True,onerror=walk_error,followlinks=False):
  for name in list(dirs):
   p=pathlib.Path(parent)/name
   try:
    if islink(p,p.lstat()): dirs.remove(name);tally['skipped_link']+=1
   except OSError:dirs.remove(name);errors['directory_stat_failed']+=1
  for name in files:
   p=pathlib.Path(parent)/name; rel=p.relative_to(root).as_posix()
   try:s=p.lstat()
   except OSError:errors['file_stat_failed']+=1;continue
   if islink(p,s) or not stat.S_ISREG(s.st_mode):tally['skipped_link_or_nonfile']+=1;continue
   all_present.append(rel);tally['files']+=1
   suffix=p.suffix.lower();rev=f'{s.st_size}:{s.st_mtime_ns}'
   fields=[Observation('Name',name,'inventory'),Observation('Path',rel,'inventory'),Observation('Extension',suffix,'inventory'),
           Observation('Size in bytes',str(s.st_size),'inventory','integer'),Observation('Modified time (ns since epoch)',str(s.st_mtime_ns),'inventory','integer')]
   adapter=ADAPTERS.get(suffix)
   status='inventory_only'
   if adapter:
    try:
     mod=importlib.import_module(adapter)
     if suffix not in mod.EXTENSIONS:raise ValueError('extension not implemented by adapter')
     raw=[Observation(**v).validate() for v in mod.extract(p)]
     after=p.lstat()
     if islink(p,after) or (after.st_size,after.st_mtime_ns)!=(s.st_size,s.st_mtime_ns):
      errors['changed_during_read']+=1;continue
     fields.extend(raw);status='partial' if any(row.kind=='warning' for row in raw) else 'extracted'
    except Exception as e:
     status='extraction_unavailable';errors[adapter+':'+type(e).__name__]+=1
   fields.append(Observation('Extraction status',status,'inventory'))
   catalog.ingest(root_id,rel,rev,fields);tally[status]+=1
 good=not any(k in errors for k in ('directory_unreadable','directory_stat_failed','file_stat_failed','changed_during_read'))
 tally['withdrawn']=catalog.reconcile(root_id,all_present,complete=reconcile and good)
 return {'counts':tally,'errors':errors,'root_read_complete':good,'reconciled':reconcile and good}
def main(argv=None):
 parser=argparse.ArgumentParser()
 parser.add_argument('--db',type=pathlib.Path,required=True)
 sub=parser.add_subparsers(dest='op',required=True)
 p=sub.add_parser('scan');p.add_argument('root',type=pathlib.Path);p.add_argument('--root-id',required=True);p.add_argument('--reconcile',action='store_true')
 p=sub.add_parser('search');p.add_argument('query')
 p=sub.add_parser('export-rdf');p.add_argument('output',type=pathlib.Path)
 for op in ('exclude','restore'):
  p=sub.add_parser(op);p.add_argument('root_id');p.add_argument('path');p.add_argument('--field',default='');p.add_argument('--source',default='');p.add_argument('--tree',action='store_true')
 p=sub.add_parser('correct')
 for attr in ('root_id','path','field','value','source'):p.add_argument(attr)
 p=parser.parse_args(argv)
 if p.op=='scan' and p.db.resolve().is_relative_to(p.root.resolve()):parser.error('context DB must be outside the scan root')
 c=Catalog(p.db)
 try:
  if p.op=='scan':print(json.dumps(scan(c,p.root,p.root_id,reconcile=p.reconcile)))
  elif p.op=='search':print(json.dumps(c.search(p.query)))
  elif p.op=='export-rdf':
   if p.output.resolve()==p.db.resolve() or p.output.exists():parser.error('use a new RDF output path')
   c.export_rdf(p.output)
  elif p.op=='exclude':c.exclude(p.root_id,p.path,p.field,p.source,p.tree)
  elif p.op=='restore':c.restore(p.root_id,p.path,p.field,p.source,p.tree)
  elif p.op=='correct':c.correct(p.root_id,p.path,Observation(p.field,p.value,p.source))
 finally:c.close()
 return 0
if __name__=='__main__':sys.exit(main())
