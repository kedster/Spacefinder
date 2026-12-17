"""Private review artwork. Generated covers stay provisional until replaced."""
import hashlib
import io
import json
from pathlib import Path
import time

import av_enrichment
import media_library as lib

GENERATED = "Generated locally"
MANUAL = "Chosen by you"


def generate(fields):
    """Draw a deterministic record sleeve locally, without uploading any data."""
    from PIL import Image, ImageDraw, ImageFont
    seed = "|".join(str(fields.get(k, "")) for k in ("artist", "album", "title", "genre", "duration"))
    data = hashlib.sha256(seed.encode("utf-8")).digest()
    palettes = (("#162038", "#fc8656", "#ffeabb"), ("#10343c", "#31c8a3", "#f4e9c4"),
                ("#321f4e", "#e25996", "#ffd98b"), ("#202241", "#728cff", "#d5fdf8"))
    ink, accent, paper = palettes[data[0] % len(palettes)]
    img = Image.new("RGB", (512, 512), ink)
    draw = ImageDraw.Draw(img)
    draw.rectangle((20, 20, 491, 491), outline=paper, width=2)
    cx, cy = 219 + data[1] % 75, 202
    for i in range(160, 34, -6):
        draw.ellipse((cx-i, cy-i, cx+i, cy+i), outline=accent, width=2)
    draw.ellipse((cx-56, cy-56, cx+56, cy+56), fill=paper)
    draw.ellipse((cx-7, cy-7, cx+7, cy+7), fill=ink)
    for i, n in enumerate(data):
        x = 48+i*13
        draw.rectangle((x, 360-n%85, x+8, 375), fill=ink)
        draw.rectangle((x, 368-n%85, x+5, 375), fill=accent if i%3 else paper)
    for y, key, size, color in [(388, "title", 35, paper), (435, "artist", 24, accent)]:
        title = str(fields.get(key) or ("Untitled" if key == "title" else ""))
        try:
            font = ImageFont.truetype("arialbd.ttf", size)
        except OSError:
            font = ImageFont.load_default(size=size)
        while title and draw.textlength(title, font=font) > 420:
            title = title[:-1]
        draw.text((48, y), title, font=font, fill=color)
    out = io.BytesIO()
    img.resize((256, 256), Image.Resampling.LANCZOS).save(out, "JPEG", quality=88)
    return out.getvalue()


def fallback(fields):
    if not fields.get("cover"):
        try:
            fields.update(cover=generate(fields), cover_source=GENERATED)
        except (ImportError, OSError, ValueError, TypeError):
            fields["catalog_note"] = "Local artwork needs a working Pillow reader."


def schedule(db, row, query, repeat, fields):
    key = lib.normalized(row.path)
    if not repeat or (fields.get("cover") and fields.get("cover_source") != GENERATED):
        db.execute("DELETE FROM art_checks WHERE path=?", (key,))
    elif query:
        db.execute("INSERT OR REPLACE INTO art_checks VALUES(?,?,?,?,?)",
                   (key, row.size, row.modified, json.dumps(query), time.time()+86400))


def due(db, row):
    saved = db.execute("SELECT query FROM art_checks WHERE path=? AND size=? AND modified=? AND due<=?",
                       (lib.normalized(row.path), row.size, row.modified, time.time())).fetchone()
    return tuple(json.loads(saved[0])) if saved else None


def change(index, row, action, path, cancel, progress):
    """Save a thumbnail only. Leave original song, original image and manual tags intact."""
    from enrichment import record
    key = lib.normalized(row.path)
    if lib.excluded(row.path) or row.system or row.category != "Audio":
        raise lib.ReviewError("Select an eligible music file.")
    with lib.library(index) as db, db:
        if action == "stop":
            db.execute("DELETE FROM art_checks WHERE path=?", (key,))
            return "Stopped future artwork lookups for this file."
        old = lib.enrichment(db, row)
        if not old or old["route"] != "Music":
            raise lib.ReviewError("Enrich the song first.")
        fields = old["fields"]
        if action == "upload":
            from media_move import _path
            from scan_core import skip_link
            image = Path(_path(path))
            if (any(skip_link(p.lstat()) for p in (*reversed(image.parents), image))
                    or not image.is_file() or image.stat().st_size > 4*1024*1024):
                raise lib.ReviewError("Use a regular PNG or JPEG up to 4 MiB.")
            result = {}
            with image.open("rb") as reader:
                av_enrichment._cover(result, reader.read(4*1024*1024+1), MANUAL)
            if not result.get("cover"):
                raise lib.ReviewError("Use a valid PNG or JPEG up to 4 MiB and 8 megapixels.")
            fields.update(result)
        elif action == "generate" and not old["cover"]:
            fallback(fields)
            if not fields.get("cover"):
                raise lib.ReviewError("Local generation needs the Pillow reader.")
        else:
            raise lib.ReviewError("This song already has artwork. Choose an image to replace it.")
        if cancel.is_set():
            return "Artwork update canceled."
        if action == "upload":
            schedule(db, row, None, False, fields)
        db.execute("INSERT OR REPLACE INTO enriched VALUES(?,?,?,?,?,?,?,?,?,?)",
                   record(row, "Music", old["lap"], fields))
        return "Artwork updated in SpaceFinder. Original files unchanged."
