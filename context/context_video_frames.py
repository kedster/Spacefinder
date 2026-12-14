"""Explicit local CPU-only MP4 frame OCR to a new, isolated SpaceFinder catalog."""
from __future__ import annotations
import argparse, hashlib, json, os, re, stat, subprocess, tempfile, threading, time
from decimal import Decimal, InvalidOperation
from pathlib import Path

from context_catalog import Catalog, Observation
from context_sources import absolute_path, file_revision

MAX_VIDEO_BYTES=512*(1<<20)
MAX_SECONDS=Decimal(900)
MAX_SAMPLES=12
MP4_INPUT=["-protocol_whitelist","file","-format_whitelist","mov","-f","mov","-enable_drefs","0","-use_absolute_path","0"]
PTS=re.compile(rb"^\[Parsed_showinfo_\d+ @ [0-9A-Fa-fx]+\]\s+n:\s*\d+\s+pts:\s*-?\d+\s+pts_time:(-?[0-9.]+)\s",re.M)


def offsets(values,duration):
    if not values or len(values)>MAX_SAMPLES:
        raise ValueError("specify between one and twelve sample offsets")
    result=[]
    for x in values:
        if not isinstance(x,str) or not re.fullmatch(r"\d{1,3}(?:\.\d{1,6})?",x):
            raise ValueError("sample offsets need plain nonnegative seconds")
        q=Decimal(x)
        if not Decimal(0)<=q<duration:
            raise ValueError("sample offset is outside clip duration")
        result.append(q)
    if len(set(result))!=len(result):
        raise ValueError("sample offsets must be distinct")
    return sorted(result)


def frame_pts(b):
    found=PTS.findall(b)
    if len(found)!=1:
        raise ValueError("expected exactly one source-frame presentation timestamp")
    return Decimal(found[0].decode("ascii"))


def validate_pts(pts,wanted,previous):
    if pts+Decimal("0.002")<wanted or (previous is not None and pts<=previous):
        raise ValueError("extractor did not provide a new decoded frame at or after this offset")


def sha(path):
    h=hashlib.sha256()
    with path.open("rb") as f:
        for b in iter(lambda:f.read(2<<20),b""):h.update(b)
    return h.hexdigest()


def run_cap(args, timeout, cap):
    parts=[bytearray(),bytearray()]
    overflow=threading.Event()
    with subprocess.Popen(args,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                          shell=False,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0)) as p:
        def consume(pipe, target,limit):
            for b in iter(lambda:pipe.read(8192),b""):
                if len(target)+len(b)>limit:
                    overflow.set()
                    try:p.kill()
                    except OSError:pass
                    return
                target.extend(b)
        qty=[threading.Thread(target=consume,args=(pipe,parts[i],limit),daemon=True)
             for i,(pipe,limit) in enumerate(((p.stdout,cap),(p.stderr,256<<10)))]
        for t in qty:t.start()
        try:status=p.wait(timeout=timeout)
        except subprocess.TimeoutExpired as e:
            p.kill();p.wait()
            for t in qty:t.join(1)
            raise ValueError("local media worker exceeded time budget") from e
        for t in qty:t.join(2)
        if status or overflow.is_set() or any(t.is_alive() for t in qty):
            raise ValueError("local media worker failed or exceeded output budget")
    return [bytes(v) for v in parts]


def inspect(path,ffprobe):
    b,_=run_cap([str(ffprobe),"-v","error",*MP4_INPUT,"-probesize","4194304","-analyzeduration","3000000",
       "-show_entries","format=duration:stream=codec_type,width,height,start_time:stream_disposition=attached_pic",
       "-of","json","-i",str(path)],12,128<<10)
    j=json.loads(b)
    try:
        duration=Decimal(j["format"]["duration"])
        vids=[(i,v) for i,v in enumerate(x for x in j["streams"] if x.get("codec_type")=="video")
              if not v.get("disposition",{}).get("attached_pic")]
        index,v=vids[0]
        if not duration.is_finite() or not 0<duration<=MAX_SECONDS:
            raise ValueError("clip duration exceeds staged sampling scope")
        if Decimal(str(v.get("start_time","0")))!=0:
            raise ValueError("this pilot needs a zero-origin video track; normalize a separate copy if authorized")
        if not (1<=v["width"]<=3840 and 1<=v["height"]<=2160):
            raise ValueError("video dimensions exceed the staging cap")
        return duration,index
    except (KeyError,IndexError,InvalidOperation,TypeError) as ex:
        raise ValueError("could not verify bounded MP4 duration and video track") from ex


def frame(path,ffmpeg,index,wanted):
    o,e=run_cap([str(ffmpeg),"-hide_banner","-nostdin","-v","info","-filter_threads","1","-threads","1",
        "-copyts","-ss",str(wanted),*MP4_INPUT,"-i",str(path),"-map",f"0:v:{index}",
        "-an","-sn","-dn","-frames:v","1","-vf",r"select=eq(n\,0),scale=w=min(1280\,iw):h=-2,showinfo",
        "-threads","1","-c:v","png","-f","image2pipe","pipe:1"],20,8<<20)
    if not o.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("expected one bounded PNG output")
    return o,frame_pts(e)


def ocr(b,tessdata):
    import pymupdf
    pix=pymupdf.Pixmap(b)
    if not (1<=pix.width<=1280 and 1<=pix.height<=2160):
        raise ValueError("sampled image size exceeds OCR scope")
    with pymupdf.open("pdf",pix.pdfocr_tobytes(language="eng",tessdata=str(tessdata))) as raster:
        text=raster[0].get_text().strip()
    if len(text)>16000:raise ValueError("OCR text exceeds per-frame evidence limit")
    return text


def stage(source,out,ffmpeg,ffprobe,tessdata,requested):
    p=absolute_path(source); parent=absolute_path(Path(out).parent); out=parent/Path(out).name
    ffmpeg=absolute_path(ffmpeg);ffprobe=absolute_path(ffprobe);tessdata=absolute_path(tessdata)
    if ffmpeg.name.lower() not in ("ffmpeg","ffmpeg.exe") or ffprobe.name.lower() not in ("ffprobe","ffprobe.exe"):
        raise ValueError("supply explicitly trusted local ffmpeg and ffprobe executables")
    if out.exists() or not (tessdata/"eng.traineddata").is_file():
        raise ValueError("require a new destination directory and a local English OCR pack")
    st=p.lstat()
    if p.suffix.lower()!=".mp4" or not stat.S_ISREG(st.st_mode) or not 0<st.st_size<=MAX_VIDEO_BYTES:
        raise ValueError("pilot expects one regular nonempty MP4 up to 512 MiB")
    with p.open("rb") as f:
        if f.read(16)[4:8] not in (b"ftyp",b"moov",b"mdat",b"wide",b"free",b"skip"):
            raise ValueError("source signature does not match MP4")
    start=time.perf_counter()
    digest=sha(p)
    duration,index=inspect(p,ffprobe)
    sample=offsets(requested,duration)
    with tempfile.TemporaryDirectory(dir=parent,prefix=".video-context-") as tmp:
        t=Path(tmp)/"stage";t.mkdir()
        result=[]; previous=None
        rows=[Observation("Source URI",p.as_uri(),"video:source","uri"),
              Observation("Source SHA-256",digest,"video:source"),
              Observation("Video duration seconds",str(duration),"video:source","decimal"),
              Observation("Frame OCR engine","PyMuPDF embedded Tesseract (eng)","video:source")]
        for i,wanted in enumerate(sample,1):
            b,pts=frame(p,ffmpeg,index,wanted)
            validate_pts(pts,wanted,previous)
            previous=pts
            text=ocr(b,tessdata)
            img=f"frame-{i:03d}.png"
            (t/img).write_bytes(b)
            row=dict(frame=i,requested_seconds=str(wanted),presentation_seconds=str(pts),
                     sha256=hashlib.sha256(b).hexdigest(),artifact=img,ocr_text=text,
                     ocr_result="text" if text else "no text")
            result.append(row)
            provenance=f"video:frame:{i:03d}"
            for key,value,kind in [("Frame requested seconds",wanted,"decimal"),
                  ("Frame PTS seconds",pts,"decimal"),("Frame SHA-256",row["sha256"],"text"),
                  ("Frame artifact",img,"text"),("Frame OCR result",row["ocr_result"],"text")]:
                rows.append(Observation(key,str(value),provenance,kind))
            if text:rows.append(Observation("Frame OCR text",text,provenance))
        if file_revision(p.lstat())!=file_revision(st):
            raise ValueError("video changed while staging; nothing published")
        c=Catalog(t/"video-context.sqlite")
        try:
            c.ingest("source:isolated-video-ocr",p.name,digest,rows)
            c.export_rdf(t/"video-context.nt")
        finally:c.close()
        receipt=dict(state="staged",source=p.as_uri(),source_sha256=digest,duration_seconds=str(duration),
                     samples=result,observations=len(rows),elapsed_seconds=round(time.perf_counter()-start,2),
                     projections={"scope":"isolated; no live deployment","inference":"local English OCR only; not a VLM or audio"},
                     engine={"ffmpeg":ffmpeg.name,"ffprobe":ffprobe.name,"ocr_language":"eng"})
        (t/"video-receipt.json").write_text(json.dumps(receipt,ensure_ascii=False,indent=2),encoding="utf8")
        # This is a new destination, not a replacement of a live or pre-existing index.
        t.rename(out)
        return receipt


def main(argv=None):
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("video",type=Path);ap.add_argument("out",type=Path)
    for name in ("ffmpeg","ffprobe","tessdata"):ap.add_argument("--"+name,type=Path,required=True)
    ap.add_argument("--at",action="append",required=True,help="requested frame time in seconds")
    p=ap.parse_args(argv)
    r=stage(p.video,p.out,p.ffmpeg,p.ffprobe,p.tessdata,p.at)
    print(json.dumps({"state":r["state"],"sampled":len(r["samples"]),
                      "with_text":sum(x["ocr_result"]=="text" for x in r["samples"]),
                      "elapsed_seconds":r["elapsed_seconds"]}))
    return 0

if __name__=="__main__":raise SystemExit(main())
