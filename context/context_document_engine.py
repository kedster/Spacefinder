import collections, concurrent.futures, hashlib, json, os, pathlib, re, sqlite3, subprocess, sys, time, unicodedata, warnings, zipfile
from xml.etree import ElementTree as ET
import pymupdf as fitz
from pypdf import PdfReader
from pypdf.generic import NameObject, TextStringObject, ByteStringObject, NumberObject, FloatObject, BooleanObject

HERE=pathlib.Path(__file__).resolve().parent
TESS=os.environ.get('SPACEFINDER_TESSDATA',str(HERE/'tessdata'))
PDF='.pdf'
WORD={'.docx','.docm','.dotx','.dotm'}
ALIASES={'author':'author','creator':'author','created by':'author','prepared by':'author','written by':'author',
 'lastmodifiedby':'lasteditor','last modified by':'lasteditor','last saved by':'lasteditor','title':'title','subject':'subject',
 'description':'description','keywords':'keywords','tags':'keywords','creationdate':'created','created':'created',
 'date created':'created','moddate':'modified','modified':'modified','date modified':'modified','revision':'revision',
 'revision number':'revision','doc number':'document number','document number':'document number','department':'department',
 'project':'project','classification':'classification','identifier':'identifier','language':'language','producer':'producer',
 'producer_tool':'producer_tool','company':'company','category':'category','manager':'manager','document modified':'modified'}
EXPLICIT=re.compile(r"^\s*([A-Za-z][A-Za-z0-9 _()./-]{1,59})\s*[:：]\s*(\S.{0,159})\s*$")
NS_WORD={'http://schemas.openxmlformats.org/wordprocessingml/2006/main','http://purl.oclc.org/ooxml/wordprocessingml/main'}
OFFICIAL={'http://purl.org/dc/elements/1.1/','http://purl.org/dc/terms/','http://ns.adobe.com/pdf/1.3/','http://ns.adobe.com/xap/1.0/','http://schemas.openxmlformats.org/package/2006/metadata/core-properties','http://schemas.openxmlformats.org/officeDocument/2006/extended-properties'}
def split(tag):
 return tuple(tag[1:].split('}',1)) if tag.startswith('{') else ('',tag)
def norm(s):
 return ' '.join(unicodedata.normalize('NFKC',str(s)).strip().casefold().split())
def safe_xml(blob):
 t=blob.replace(b'\0',b'').upper()
 if b'<!DOCTYPE' in t or b'<!ENTITY' in t: raise ValueError('XML declarations not permitted')
 return ET.fromstring(blob)
def row(key,value,source,namespace='',_type='text'):
 return dict(key=str(key),value=str(value),source=source,namespace=namespace,type=_type)
def fields_from_text(text,source,notes):
 out=[]
 for line_no,line in enumerate(text.splitlines(),1):
  m=EXPLICIT.fullmatch(line)
  if m:
   out.append(row(*m.groups(),f'{source}:line:{line_no}'))
   if len(out)==250:
    notes.append(source+':visible_field_limit'); break
 return out
def compare(metadata,visible):
 groups={}
 for side,rr in [('embedded',metadata),('visible',visible)]:
  for x in rr:
   key=norm(x['key'])
   if key=='creator' and x['source']=='pdf:Info': key='producer_tool'
   if x.get('namespace')=='http://ns.adobe.com/xap/1.0/':
    key={'creatortool':'producer_tool','createdate':'created','modifydate':'modified'}.get(key,key)
   if x.get('namespace') and x['namespace'] not in OFFICIAL: key=x['namespace']+'|'+key
   term=ALIASES.get(key)
   g=groups.setdefault(term or key,dict(field=term or key,known=bool(term),embedded=[],visible=[]))
   g[side].append(x)
 for g in groups.values():
  a={norm(x['value']) for x in g['embedded']}; b={norm(x['value']) for x in g['visible']}
  native={norm(x['value']) for x in g['visible'] if ':native:' in x['source']}
  ocr={norm(x['value']) for x in g['visible'] if ':ocr:' in x['source']}
  if not g['known']: g['route']='unmapped'
  elif len(a)>1 and g['field']!='keywords': g['route']='embedded_conflict'
  elif not a: g['route']='visible_only'
  elif not b: g['route']='embedded_only'
  elif a==b: g['route']='agree'
  elif a&b: g['route']='partial_agreement'
  else: g['route']='different'
  g['native_vs_ocr']='agree' if native and native==ocr else 'different' if native and ocr else 'one_or_neither'
  g['decision']='review_only'
 return list(groups.values())
def measure(text):
 return {'chars':len(text),'digest':hashlib.sha256(text.encode('utf-8','replace')).hexdigest()}
def similarity(a,b):
 token=lambda t: set(re.findall(r'\w+',norm(t)))
 aa,bb=token(a),token(b)
 return round(len(aa&bb)/len(aa|bb),3) if aa or bb else None
def xmp_rows(xml,notes):
 if not xml:return []
 if len(xml)>4_000_000: notes.append('xmp_size_limit'); return []
 doc=safe_xml(xml); out=[]
 def descend(e, path):
  ns,k=split(e.tag)
  if k=='Description':
   for q,v in e.attrib.items():
    n,l=split(q)
    if l not in ('about','nodeID'):out.append(row(l,v,path,n))
  for ch in e:
   n,l=split(ch.tag)
   if l in ('RDF','Description','xmpmeta'): descend(ch,path+'/'+l); continue
   vals=[]
   if ch.text is not None and ch.text.strip(): vals=[ch.text]
   elif len(ch) and all(split(z.tag)[1] in ('Alt','Seq','Bag') for z in ch):
    vals=[li.text for arr in ch for li in arr if li.text is not None]
   for v in vals: out.append(row(l,v,path,n))
   for q,v in ch.attrib.items():
    sn,sl=split(q)
    if sl!='lang':out.append(row(l+'@'+sl,v,path,sn or n))
   if len(ch) and not vals:descend(ch,path+'/'+l)
 descend(doc,'pdf:XMP')
 return out
def pdf(p,notes,meta_only=False):
 result=dict(metadata=[],visible=[],metrics=[],warnings=notes)
 with p.open('rb') as fh:
  if b'%PDF-' not in fh.read(1024):raise ValueError('PDF signature mismatch')
 with fitz.open(str(p)) as d:
  if not d.is_pdf or d.needs_pass: raise ValueError('not PDF or requires password')
  result['pages']=len(d)
  try:
   with p.open('rb') as fd, warnings.catch_warnings():
    warnings.simplefilter('ignore')
    reader=PdfReader(fd,strict=False)
    for k,v in (reader.metadata or {}).items():
     if isinstance(v,(NameObject,TextStringObject,NumberObject,FloatObject,BooleanObject)):
      result['metadata'].append(row(k.lstrip('/'),v,'pdf:Info',_type=type(v).__name__))
     elif isinstance(v,ByteStringObject):result['metadata'].append(row(k.lstrip('/'),v.hex(),'pdf:Info',_type='hex'))
     else:notes.append('unsupported_PDF_Info_value_type')
  except Exception as e:notes.append('pdf_Info:'+type(e).__name__)
  try:result['metadata']+=xmp_rows(d.get_xml_metadata().encode('utf-8'),notes)
  except Exception as e:notes.append('pdf_XMP:'+type(e).__name__)
  result['metadata'].append(row('pageCount',len(d),'pdf:structure','urn:pdf:structure','integer'))
  if not meta_only:
   for i,pg in enumerate(d,1):
    if i>1000:
     notes.append('pdf_page_limit_1000'); break
    src=f'page:{i}'
    try:
     native=pg.get_text('text',sort=True)
     result['visible']+=fields_from_text(native,'pdf:native:'+src,notes)
    except Exception as e:native='';notes.append(src+':native:'+type(e).__name__)
    try:
     if pg.rect.width*pg.rect.height>2_500_000:
      notes.append(src+':page_too_large_for_ocr'); continue
     ocr=pg.get_textpage_ocr(language='eng',dpi=140,full=True,tessdata=TESS).extractText()
     result['visible']+=fields_from_text(ocr,'pdf:ocr:'+src,notes)
    except Exception as e:
     ocr='';notes.append(src+':ocr:'+type(e).__name__)
    result['metrics'].append(dict(unit=src,native=measure(native),ocr=measure(ocr),similarity=similarity(native,ocr)))
 return result
def word(p):
 out=dict(metadata=[],visible=[],metrics=[],warnings=[])
 notes=out['warnings']
 with zipfile.ZipFile(p) as z:
  names=z.namelist(); counts=collections.Counter(names)
  if len(names)>10000 or any(counts[f]>1 for f in names): raise ValueError('untrusted Word member list')
  def get(name,cap):
   item=z.getinfo(name)
   if item.file_size>cap or item.flag_bits&1: raise ValueError('oversize or encrypted package member')
   with z.open(item) as fd: b=fd.read(cap+1)
   if len(b)>cap:raise ValueError('package member cap exceeded')
   return b
  types=safe_xml(get('[Content_Types].xml',1024*1024))
  mts=[x.get('ContentType','') for x in types if x.get('PartName')=='/word/document.xml']
  if len(mts)!=1 or not ('wordprocessingml' in mts[0] or 'ms-word' in mts[0]):raise ValueError('not a Word package')
  for name in ('docProps/core.xml','docProps/app.xml','docProps/custom.xml'):
   if name not in names:continue
   try:
    root=safe_xml(get(name,4_000_000))
    for child in root:
     ns,k=split(child.tag)
     if name.endswith('custom.xml'):
      for v in child:
       if v.text is not None: out['metadata'].append(row(child.get('name',k),v.text,'word:'+name,'urn:word:custom',split(v.tag)[1]))
     elif not len(child) and child.text is not None:
      out['metadata'].append(row(k,child.text,'word:'+name,ns))
     else:
      for n,v in enumerate(child.iter()):
       if v.text is not None and v.text.strip():out['metadata'].append(row(k+'/'+split(v.tag)[1],v.text,f'word:{name}:item:{n}',ns))
   except Exception as e:notes.append(name+':'+type(e).__name__)
  for name in names:
   if re.fullmatch(r'word/(document|header\d+|footer\d+|footnotes|endnotes|comments)\.xml',name):
    try:
     r=safe_xml(get(name,16_000_000))
     lines=[]
     for e in r.iter():
      ns,k=split(e.tag)
      if ns not in NS_WORD:continue
      if k=='p':
       lines.append(''.join(v.text or '' for v in e.iter() if split(v.tag)[0] in NS_WORD and split(v.tag)[1]=='t'))
      if k in ('ins','del','moveFrom','moveTo','comment'):
       for attr,v in e.attrib.items():
        if split(attr)[1] in ('author','date','id','initials'):
         out['metadata'].append(row(k+'@'+split(attr)[1],v,'word:'+name,'urn:word:revision-evidence'))
     body='\n'.join(lines)
     out['visible']+=fields_from_text(body,'word:native:'+name,notes)
     out['metrics'].append(dict(unit=name,native=measure(body)))
    except Exception as e:notes.append(name+':'+type(e).__name__)
   elif name.startswith('word/media/') and not name.endswith('/'):
    if not re.search(r'\.(png|jpe?g|tiff?|bmp|gif)$',name,re.I):
     notes.append('unsupported_word_image:'+pathlib.PurePosixPath(name).suffix);continue
    try:
     from PIL import Image
     import io
     with Image.open(io.BytesIO(get(name,20_000_000))) as im:
      if im.width*im.height>20_000_000:raise ValueError('image dimension cap')
      if getattr(im,'n_frames',1)>1:notes.append(name+':first_frame_only')
      buf=io.BytesIO();im.convert('RGB').save(buf,format='PNG');pix=fitz.Pixmap(buf.getvalue())
     if pix.width<50 or pix.height<20:notes.append(name+':image_below_ocr_size');continue
     with fitz.open('pdf',pix.pdfocr_tobytes(language='eng',tessdata=TESS)) as raster:
      ocr=raster[0].get_text()
     out['visible']+=fields_from_text(ocr,'word:ocr:'+name,notes)
     out['metrics'].append(dict(unit=name,ocr=measure(ocr)))
    except Exception as e:notes.append(name+':ocr:'+type(e).__name__)
 return out

def one(record):
 root=pathlib.Path(record['root']).resolve(strict=True)
 p=(root/record['relative_path']).resolve(strict=True)
 if not p.is_relative_to(root) or not p.is_file():raise ValueError('source containment')
 s=p.stat()
 if s.st_size!=record['bytes'] or s.st_size>350_000_000:raise ValueError('source size changed or beyond pass cap')
 r=pdf(p,[]) if p.suffix.lower()==PDF else word(p)
 after=p.stat()
 if (s.st_size,s.st_mtime_ns)!=(after.st_size,after.st_mtime_ns):raise ValueError('source changed during scan')
 return {k:v for k,v in record.items() if k!='root'}|r|{'comparison':compare(r['metadata'],r['visible']),'status':'partial' if r['warnings'] else 'complete'}
def item_worker(record):
 start=time.perf_counter()
 base={k:v for k,v in record.items() if k!='root'}
 try:
  out=subprocess.run([sys.executable,__file__,'--worker'],input=json.dumps(record),text=True,encoding='utf-8',capture_output=True,timeout=360,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
  line=out.stdout.strip().splitlines()
  r=json.loads(line[-1]) if line else (base|{'status':'failed','reason':'worker_exit_'+str(out.returncode)})
 except subprocess.TimeoutExpired:r=base|{'status':'failed','reason':'worker_timeout_360s'}
 except Exception as e:r=base|{'status':'failed','reason':type(e).__name__}
 r['seconds']=round(time.perf_counter()-start,2)
 return r
def atomic(p,txt):
 tmp=p.with_suffix(p.suffix+'.part');tmp.write_text(txt,encoding='utf-8');tmp.replace(p)
def j(x):return json.dumps(x,ensure_ascii=False)
def main(out,root,indexes,limit=0):
 exts=(PDF,*sorted(WORD)); rows=[]
 for index in indexes:
  with sqlite3.connect(pathlib.Path(index).as_uri()+'?mode=ro',uri=True) as c:
   for fid,source,path,ext,sz,stamp in c.execute(f"select id,source_id,relative_path,lower(extension),bytes,modified_utc from file_index where lower(extension) in ({','.join('?' for _ in exts)})",exts):
    rows.append(dict(file_id=fid,source_id=source,relative_path=path,extension=ext,bytes=sz,baseline_mtime=stamp,root=root))
 if len({norm(x['relative_path']) for x in rows})!=len(rows):raise ValueError('duplicate manifest path')
 rows.sort(key=lambda x:(x['bytes'],x['file_id']))
 if limit:
  grouped=collections.defaultdict(list)
  for r in rows:grouped[r['extension']].append(r)
  rows=[r for rs in grouped.values() for r in rs[:limit]]
 out=pathlib.Path(out);out.mkdir(exist_ok=False)
 counts=collections.Counter(); formats=collections.Counter(); routes=collections.Counter(); units=collections.Counter()
 unknown=collections.defaultdict(collections.Counter); sources=collections.Counter()
 start=time.time()
 def receipt(state):
  return dict(state=state,candidates=len(rows),planned_formats=dict(collections.Counter(r['extension'] for r in rows)),files=dict(counts),formats=dict(formats),routes=dict(routes),units=dict(units),metadata_sources=dict(sources),unknown_keys=len(unknown),elapsed_seconds=round(time.time()-start,1),cloud=False,approval='not_promoted')
 atomic(out/'status.json',j(receipt('running')))
 with (out/'file-comparisons.jsonl').open('x',encoding='utf-8') as dst, (out/'observations.nt').open('x',encoding='utf-8') as nt, concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
  for f in concurrent.futures.as_completed([ex.submit(item_worker,r) for r in rows]):
   r=f.result(); counts[r['status']]+=1; formats[r['extension']+':'+r['status']]+=1
   dst.write(j(r)+'\n'); dst.flush()
   for m in r.get('metrics',[]):
    for ch in ('native','ocr'):
     if ch in m:units[r['extension']+':'+ch+':'+('nonempty' if m[ch]['chars'] else 'empty')]+=1
    if 'similarity' in m:units[r['extension']+':both_passes_compared']+=1
   for g in r.get('comparison',[]):
    routes[g['route']]+=1
    if g['route']=='unmapped':unknown[(r['extension'],g['field'])]['files']+=1
    for side in ('embedded','visible'):
     for n,x in enumerate(g[side]):
      sources[r['extension']+':'+side]+=1
      if g['route']=='unmapped':unknown[(r['extension'],g['field'])][side]+=1
      oid=hashlib.sha256(j([r['file_id'],g['field'],side,n,x]).encode()).hexdigest()
      s='<urn:kedster:spacefinder:document-observation:'+oid+'>'
      for k,v in dict(fileId=r['file_id'],rawKey=x['key'],rawValue=x['value'],evidenceSource=x['source'],namespace=x.get('namespace',''),datatype=x.get('type',''),side=side,reviewRoute=g['route']).items():
       nt.write(s+' <urn:kedster:spacefinder:document:'+k+'> '+json.dumps(v,ensure_ascii=False)+' .\n')
   nt.flush();atomic(out/'status.json',j(receipt('running')))
 atomic(out/'unmapped-review.json',j([dict(format=k[0],field=k[1],**v) for k,v in sorted(unknown.items())]))
 atomic(out/'status.json',j(receipt('complete')))
 print(j(receipt('complete')))
def ebook_evidence(p):
 # A bounded view of the same PDF metadata, native text and OCR used by the document pipeline.
 meta=pdf(p,[],meta_only=True)
 samples=[]
 modes=set()
 with fitz.open(str(p)) as doc:
  if not len(doc): raise ValueError('PDF has no readable pages')
  for i in sorted({0,min(1,len(doc)-1),len(doc)//2}):
   pg=doc[i]
   try: text=pg.get_text('text',sort=True)
   except Exception: text=''
   mode='native'
   if len(text.strip())<40 and pg.rect.width*pg.rect.height<=2_500_000:
    try:
     ocr=pg.get_textpage_ocr(language='eng',dpi=140,full=True,tessdata=TESS).extractText()
     if len(ocr.strip())>len(text.strip()): text,mode=ocr,'ocr'
    except Exception: pass
   if text.strip():
    samples.append(dict(page=i+1,text=text.strip()[:1500],source=mode))
    modes.add(mode)
 if sum(len(x['text']) for x in samples)<40:
  raise ValueError('No usable text after local extraction and OCR')
 fields={}
 for item in meta['metadata']:
  key=item['key'].casefold()
  if key in {'title','author','subject','keywords','language'}:
   fields.setdefault(key,str(item['value'])[:200])
 return dict(page_count=meta['pages'],metadata=fields,samples=samples,extraction='+'.join(sorted(modes)))

if __name__=='__main__':
 if sys.argv[1]=='--ebook-evidence':
  try: print(json.dumps(ebook_evidence(pathlib.Path(json.load(sys.stdin))),ensure_ascii=True))
  except Exception as e: print(json.dumps({'error':str(e) if type(e) is ValueError else 'Local PDF extraction failed: '+type(e).__name__}))
 elif sys.argv[1]=='--worker':
  rd=json.load(sys.stdin)
  try: print(json.dumps(one(rd)))
  except Exception as e: print(json.dumps({k:v for k,v in rd.items() if k!='root'}|{'status':'failed','reason':type(e).__name__+((': '+str(e)) if type(e) is ValueError else '')}))
 else:main(sys.argv[1],sys.argv[2],sys.argv[4:],int(sys.argv[3]))
