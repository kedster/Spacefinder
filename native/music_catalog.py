"""Opt-in public music lookup. Only approved search strings and catalog IDs travel out."""
from contextlib import closing
from datetime import date
import json
import os
from pathlib import Path
import re
import unicodedata
from urllib.parse import urlencode
from urllib.request import build_opener, HTTPRedirectHandler, Request

import av_enrichment
import media_models
from windows_disk import io_path


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def fetch(url, limit, stop):
    if stop.is_set():
        raise InterruptedError
    request = Request(url, headers={"User-Agent": "SpaceFinder/1.0 (https://github.com/kedster/Spacefinder)"})
    with build_opener(NoRedirect).open(request, timeout=9) as response:
        data = response.read(limit+1)
    if len(data) > limit or stop.is_set():
        raise ValueError
    return data


def key(text):
    return " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKD", text).casefold()))


def primary(text):
    return re.split(r"\s+[\[(]?(?:feat(?:uring)?|ft)\.?\s+", text, 1, flags=re.I)[0].strip()


def valid(text):
    return (len(text) <= 160 and text.isprintable() and not re.search(
        r"[/\\@:<>|]|\.{2}|[a-zA-Z0-9_-]{40,}", text))


def approved(query):
    artist, title, video_id = query
    return bool(key(artist) and valid(artist) and valid(title) and (key(title) or "," in artist)
                and (not video_id or (key(title) and re.fullmatch(r"[-_a-zA-Z0-9]{11}", video_id))))


def hint(row, fields):
    """Local suggestion only. A person approves or edits the public query before use."""
    artist, title = fields.get("artist", ""), fields.get("title", "")
    if not artist and not title:
        stem = Path(row.name).stem
        pair = re.split(r"\s+[-–—]\s+", stem, 1)
        if len(pair) == 1 and stem.count("-") == 1:
            pair = stem.split("-")
        if len(pair) == 2:
            artist, title = pair
        elif stem.count(",") >= 2:
            artist = stem
    return artist.strip(), title.strip(), ""


def envelope(raw, stop):
    """5 ms mono energy buckets, bounded even for misleading duration headers."""
    import miniaudio
    values = []
    with closing(miniaudio.stream_memory(raw, nchannels=1, sample_rate=8000, frames_to_read=8000)) as stream:
        for block in stream:
            if stop.is_set() or len(values) >= 180000:
                break
            values.extend(sum(map(abs, block[i:i+40])) for i in range(0, len(block)-39, 40))
    return values


def similarity(song, clip):
    """Align 10 ms windows at both 5 ms phases to tolerate encoder delay."""
    def windows(data, offset):
        return [a+b for a, b in zip(data[offset::2], data[offset+1::2])]
    preview = windows(clip, 0)
    score = agreement(windows(song, 0), preview)
    if score < .80:
        score = max(score, agreement(windows(song, 1), preview))
    return score


def agreement(song, clip):
    """Find the best offset by comparing the direction of energy changes at two scales."""
    if len(clip) < 2000 or len(song) < len(clip) - 200:
        return 0
    # Skip preview fades. Ignore silence and low-contrast transitions.
    clip = clip[100:-100]
    def bits(values, lag):
        return int("".join("1" if b > a else "0" for a, b in zip(values, values[lag:])), 2)
    scores = []
    for lag in (3, 17):
        mask = int("".join("1" if abs(a-b)*10 > max(a, b, 800) else "0"
                           for a, b in zip(clip, clip[lag:])), 2)
        count = mask.bit_count()
        if count < len(clip)//4:
            return 0
        reference = bits(clip, lag)
        local = bits(song, lag)
        scores.append([1 - (((local >> i) ^ reference) & mask).bit_count()/count
                       for i in range(len(song)-len(clip)+1)])
    return max(map(min, *scores))


def local_audio(row, protected, stop):
    if row.size > 48*1024*1024 or row.extension not in ("mp3", "flac", "ogg", "wav"):
        return []
    before = media_models._source(row, protected)
    with open(io_path(row.path), "rb") as stream:
        if not os.path.samestat(before, os.fstat(stream.fileno())):
            raise ValueError
        raw = stream.read(row.size + 1)
    if len(raw) != row.size:
        raise ValueError
    return envelope(raw, stop)


def artwork(fields, url, source, stop):
    if fields.get("cover"):
        return
    image = {}
    try:
        av_enrichment._cover(image, fetch(url, 4*1024*1024, stop), source)
    except Exception:
        pass
    if image.get("cover"):
        fields.update(image)
    else:
        fields["catalog_note"] = "Artwork unavailable or invalid. Retry the lookup."


def video(fields, artist, title, video_id, stop):
    """Check an artist video supplied by the reviewer. Never download video or execute HTML."""
    if not re.fullmatch(r"[-_a-zA-Z0-9]{11}", video_id) or not title:
        raise ValueError
    url = "https://www.youtube.com/watch?v=" + video_id
    page = fetch(url, 3_000_000, stop).decode("utf-8")
    decoder = json.JSONDecoder()
    details, _ = decoder.raw_decode(page.split('"videoDetails":', 1)[1].lstrip())
    metadata, _ = decoder.raw_decode(page.split('"playerMicroformatRenderer":', 1)[1].lstrip())
    name = key(details["title"]).removeprefix(key(artist) + " ").removesuffix(" recording")
    if (details["videoId"] != video_id or key(details["author"]) != key(artist)
            or name != key(title) or abs(int(details["lengthSeconds"])-fields.get("duration", 0)) > 2):
        fields["catalog_note"] = "Video artist, title, version or duration did not match."
        return
    published = date.fromisoformat(metadata["publishDate"][:10])
    fields.setdefault("date", str(published))
    fields.setdefault("artist", details["author"])
    fields.setdefault("title", title)
    fields["catalog_source"] = url
    fields["catalog_note"] = "Artist upload matched by title, version and duration. No album or track inferred."
    artwork(fields, "https://i.ytimg.com/vi/" + video_id + "/hqdefault.jpg", "Artist video thumbnail", stop)


def api(path, stop):
    data = json.loads(fetch("https://api.deezer.com/" + path, 1_000_000, stop))
    if "error" in data:
        raise ValueError
    return data


def candidates(artist, title, fields, stop):
    singer = primary(artist)
    song = primary(title)
    queries = [(singer + " " + song).strip()]
    if song:
        queries.append(f'artist:"{singer}" track:"{song}"')
    for query in queries:
        results = api("search?" + urlencode({"limit": 30, "q": query}), stop)["data"]
        found = compatible(results, singer, song, title, fields)
        if found:
            return found
    return []


def compatible(results, singer, song, title, fields):
    found = {}
    for item in results:
        if title and key(primary(item["title"])) != key(song):
            continue
        if key(primary(item["artist"]["name"])) not in (key(singer), key(singer.split(",")[0])):
            continue
        album = item["album"]["title"]
        if fields.get("album") and key(album) != key(fields["album"]):
            continue
        if item.get("title_version") and key(item["title_version"]) not in key(title):
            continue
        found.setdefault((item["title"], album), item)
    return list(found.values())


def clean(value):
    if isinstance(value, str) and 0 < len(value) <= 300 and value.isprintable():
        return value


def match(row, fields, query, protected, stop):
    artist, title, video_id = query
    if not approved(query):
        fields["catalog_note"] = "Enter a public artist and song title or a list of credited artists."
        return
    if video_id:
        video(fields, artist, title, video_id, stop)
        return
    hits = candidates(artist, title, fields, stop)
    reversed_tags = False
    if (not hits and title and key(artist) == key(fields.get("artist", ""))
            and key(title) == key(fields.get("title", ""))):
        # An exact reversed credit is a search hint only. Require the same audio proof.
        hits = candidates(title, artist, fields, stop)
        if hits:
            reversed_tags = True
            artist, title = title, artist
    if not hits:
        fields["catalog_note"] = "No matching release. Check the artist and version or supply an artist video ID."
        return
    # Prefer the artist's original album over later anthologies. This identifies a
    # reference release for the recording, never the edition the file came from.
    options = []
    failed = False
    for item in hits[:5]:
        if stop.is_set():
            return
        try:
            track = api("track/" + str(int(item["id"])), stop)
            if (track["id"] != item["id"] or track["album"]["id"] != item["album"]["id"]
                    or key(track["title"]) != key(item["title"])
                    or key(track["artist"]["name"]) != key(item["artist"]["name"])):
                continue
            album = api("album/" + str(int(track["album"]["id"])), stop)
        except (OSError, ValueError, KeyError, TypeError):
            failed = True
            continue
        if (album["id"] != track["album"]["id"] or not clean(album["title"])
                or key(album["title"]) != key(item["album"]["title"])):
            continue
        if fields.get("track") and str(fields["track"]).split("/")[0] != str(track["track_position"]):
            continue
        kind = album["record_type"]
        rank = (key(album["artist"]["name"]) != key(primary(artist).split(",")[0]),
                kind not in ("album", "ep"), kind == "compile", album["release_date"])
        options.append((rank, track, album))
    if not options:
        fields["catalog_note"] = ("Catalog temporarily unavailable. Retry." if failed else
                                  "No compatible edition for existing fields.")
        return
    local = local_audio(row, protected, stop)
    if not local:
        fields["catalog_note"] = "Audio comparison needs a supported local track up to 48 MiB."
        return
    best = 0
    compared = set()
    for _, track, album in sorted(options, key=lambda item: item[0]):
        if stop.is_set():
            return
        preview = track.get("preview", "")
        if not re.fullmatch(r"https://cdnt-preview\.dzcdn\.net/[\x21-\x7e]+", preview):
            continue
        if preview in compared:
            continue
        compared.add(preview)
        try:
            score = similarity(local, envelope(fetch(preview, 1_500_000, stop), stop))
        except Exception:
            continue
        best = max(best, score)
        if score < .80:
            continue
        fields["catalog_source"] = "https://www.deezer.com/track/" + str(int(track["id"]))
        fields["catalog_note"] = (f"Local preview agreement {score:.1%}. Reference release for the recording. "
                                  "Original file edition unknown.")
        if reversed_tags:
            fields["embedded_artist"], fields["embedded_title"] = fields["artist"], fields["title"]
            fields["artist"], fields["title"] = track["artist"]["name"], track["title"]
            fields["catalog_note"] += " Corrected reversed artist and title in the index."
        fields.setdefault("artist", clean(track["artist"]["name"]) or artist)
        fields.setdefault("title", clean(track["title"]) or title)
        fields.setdefault("album", album["title"])
        if isinstance(track["track_position"], int) and track["track_position"] > 0:
            fields.setdefault("track", str(track["track_position"]))
        try:
            fields.setdefault("date", str(date.fromisoformat(album["release_date"])))
        except (TypeError, ValueError):
            pass
        genres = [g["name"] for g in album.get("genres", {}).get("data", []) if clean(g.get("name"))]
        if genres:
            fields.setdefault("genre", genres[0])
        url = album.get("cover_medium", "")
        if re.fullmatch(r"https://cdn-images\.dzcdn\.net/images/cover/[a-f0-9]{32}/250x250-[\d-]+\.jpg", url):
            artwork(fields, url, "Deezer reference release", stop)
        return
    fields["catalog_note"] = (f"No verified audio match. Best preview agreement {best:.1%}." if best else
                              "No usable preview available for this release. Retry or check the version.")


def lookup(row, fields, query, protected, stop):
    """Run one approved job. Never store a failed candidate as a verified fact."""
    result = fields.copy()
    result.pop("catalog_note", None)
    try:
        initial = media_models._source(row, protected)
        match(row, result, query, protected, stop)
        final = media_models._source(row, protected)
        if not os.path.samestat(initial, final) or initial.st_mtime_ns != final.st_mtime_ns:
            raise ValueError
    except ImportError:
        fields["catalog_note"] = "Install the optional miniaudio reader and retry."
        return
    except Exception:
        fields["catalog_note"] = "Could not verify the catalog or local file. Retry after checking availability."
        return
    if not stop.is_set():
        if result.get("catalog_source") and str(result.get("description_source", "")).startswith("Summary of "):
            result.pop("description", None)
        fields.update(result)
