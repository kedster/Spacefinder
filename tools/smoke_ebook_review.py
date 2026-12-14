"""Opt-in synthetic proof; uses local Ollama and hidden Tk, never private files."""
import hashlib,json,os,sqlite3,tempfile,tkinter as tk
from pathlib import Path
from contextlib import closing
from unittest.mock import patch
import pymupdf as fitz
from ebook_review import show_review,ReviewStore
from review_analysis import pdf_toolkit_settings
from ebook_classify import classify,evidence,compare_file
with tempfile.TemporaryDirectory(prefix="sf-ebook-probe-") as temp:
 d=Path(temp)
 def make(name, texts):
  p=d/name
  with fitz.open() as doc:
   for text in texts:
    page=doc.new_page()
    if text: page.insert_text((45,65),text)
   doc.save(p)
  return p
 book=make("Synthetic Book.pdf",["The Cedar Observatory\nBy Sam Example\nContents\nChapter One: The telescope\nChapter Two: Learning the constellations","Chapter One: The telescope\nThis book introduces readers to astronomical observing.\nThe opening lesson covers a telescope's basic components.","Chapter Two: Learning the constellations\nWe practice recognizing star patterns and comparing maps."])
 invoice=make("Synthetic Invoice.pdf",["INVOICE #42\nBILL TO: Example Company\nQuantity 4. Unit cost 12 dollars.\nTOTAL DUE: 48 dollars.\nPayment terms: net 30 days."])
 blank=make("Blank.pdf",[""]); corrupt=d/"Broken.pdf"; corrupt.write_bytes(b"not a PDF")
 pic=d/"Synthetic diagram.png"
 with fitz.open() as doc:
  page=doc.new_page(width=340,height=200);page.draw_rect((10,10,140,130),color=(0,0,1));page.insert_text((38,50),"Sample figure");page.get_pixmap().save(pic)
 db=d/"review.sqlite"
 with closing(sqlite3.connect(db)) as c, c:
  c.executescript("""CREATE TABLE candidates(path TEXT PRIMARY KEY,filename TEXT,extension TEXT,bytes INTEGER,modified REAL,decision_route TEXT,status TEXT,reason TEXT);
    CREATE TABLE owner_decisions(path TEXT PRIMARY KEY,decision TEXT,reason TEXT,decided_at TEXT); CREATE TABLE scan_receipt(key TEXT PRIMARY KEY,value TEXT);""")
  c.execute("INSERT INTO scan_receipt VALUES('roots',?)",(json.dumps([str(d)]),))
  for p in [book,invoice,blank,corrupt]:
   s=p.stat();c.execute("INSERT INTO candidates VALUES(?,?,?,?,?,'pdf_review','needs_review','Not classified')",(str(p),p.name,'pdf',s.st_size,s.st_mtime))
 row=lambda p:dict(path=str(p),filename=p.name,bytes=p.stat().st_size,modified=p.stat().st_mtime)
 originals={p:hashlib.sha256(p.read_bytes()).digest() for p in [book,invoice,blank,corrupt,pic]}
 config=pdf_toolkit_settings()
 root=tk.Tk();root.withdraw()
 win,pane=show_review(root,db);win.withdraw();root.update()
 assert pane.classify_button.cget("text").startswith("Let LLM Decide")
 assert pane.compare_button.cget("text").endswith("Compare Models")
 inv=next(k for k,v in pane.rows.items() if v["path"]==str(invoice))
 pane.tree.selection_set(inv);pane.selected()
 with patch("ebook_review.messagebox.askyesno",return_value=True):
  pane.decide_with_model()
 import time
 stop=time.monotonic()+90
 while pane.busy and time.monotonic()<stop:
  root.update();time.sleep(.1)
 assert not pane.busy
 ir=pane.store.db.execute("SELECT status,summary FROM classifier_decisions WHERE path=?",(str(invoice),)).fetchone()
 assert ir is not None and ir[0]=="not_ebook"
 print("Actual Tk entrypoint background invoice:",ir[0],json.loads(ir[1]).get("kind"))
 pane.store.close();root.destroy()
 b=classify(row(book),[d],config)
 print("Synthetic book:",b["status"],b.get("kind"))
 for p in [blank,corrupt]:
  res=classify(row(p),[d],config);assert res["status"]=="read_error";print("Synthetic",p.stem,res["status"])
 for comp in compare_file(None,[d],config,["gemma3:4b"],pic):
  assert comp["status"]=="stop" and comp.get("output")
  print("Synthetic image compare:",comp["status"],"output chars",len(comp.get("output","")),"seconds",comp.get("seconds"))
 assert all(hashlib.sha256(p.read_bytes()).digest()==v for p,v in originals.items())
 print("Original fixture bytes unchanged.")
