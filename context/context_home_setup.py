"""Validate a locally supplied Home Box runtime pack before setup loads its files."""
import argparse, hashlib, json, pathlib, re, shutil
def verify_payload(folder):
 root=pathlib.Path(folder).resolve(strict=True)
 m=root/'manifest.json'
 if m.stat().st_size>4_000_000:raise ValueError('pack manifest too large')
 d=json.loads(m.read_bytes())
 if d.get('version')!=1 or not isinstance(d.get('packs'),list):raise ValueError('unsupported manifest')
 verified=[]; issues=[]; claimed=set(); estimated=0; names=set()
 for pack in d['packs']:
  name=pack['name']
  if name in names or not re.fullmatch(r'[a-z][a-z0-9_-]{1,40}',name):raise ValueError('invalid or duplicate pack name')
  names.add(name); failed=False
  if not pack['files']:issues.append([name,'empty pack']);continue
  for x in pack['files']:
   rel=x['path']; n=x['bytes']; sha=x['sha256']
   try:
    bare=pathlib.PurePosixPath(rel)
    if not rel or bare.is_absolute() or len(rel)>360 or '\\' in rel or ':' in rel or any(z in ('..','','.') for z in rel.split('/')):raise ValueError('unsafe relative path')
    if not isinstance(n,int) or n<0 or not re.fullmatch('[a-f0-9]{64}',sha):raise ValueError('invalid manifest entry')
    if rel.casefold() in claimed:raise ValueError('duplicate payload path')
    claimed.add(rel.casefold())
    p=root.joinpath(*bare.parts)
    if not p.resolve(strict=True).is_relative_to(root) or p.is_symlink() or not p.is_file():raise ValueError('path escapes pack or is not a regular file')
    if p.stat().st_size!=n:raise ValueError('size mismatch')
    h=hashlib.sha256()
    with p.open('rb') as f:
     for block in iter(lambda:f.read(1024*1024),b''):h.update(block)
    if h.hexdigest()!=sha:raise ValueError('SHA-256 mismatch')
    estimated+=n
   except OSError:issues.append([name,'file unavailable']);failed=True
   except ValueError as e:issues.append([name,str(e)]);failed=True
  if not failed:verified.append(name)
 missing=['core'] if 'core' not in verified else []
 return dict(ready=not missing and not issues,verified=verified,missing_required=missing,issues=issues,verified_bytes=estimated)
def main(argv=None):
 p=argparse.ArgumentParser();p.add_argument('payload',type=pathlib.Path);p.add_argument('--destination',type=pathlib.Path)
 a=p.parse_args(argv);result=verify_payload(a.payload)
 if a.destination:
  target=a.destination.resolve()
  while not target.exists():target=target.parent
  result['destination_free_bytes']=shutil.disk_usage(target).free
  result['disk_ok']=result['destination_free_bytes']>=result['verified_bytes']
  result['ready']=result['ready'] and result['disk_ok']
 print(json.dumps(result))
 return 0 if result['ready'] else 1
if __name__=='__main__':raise SystemExit(main())
