"""Private Windows observations for the registered SpaceFinder publisher.

The collector emits an allowlist of structured properties. Event messages,
arguments, executable paths, user names and document contents are never read.
"""
import json
import os
import re
import sqlite3
import subprocess
import tempfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import vortex_publisher as vp

CHANNELS = ("System", "Application", "Processes")
HOURS = 24
FIELDS = dict(observed_at="timestamp", event_time="timestamp", event_id="integer",
              record_id="integer", provider="text", severity="text", process_id="integer",
              started="timestamp", process_key="text", channel="text", state="text",
              retention_hours="integer", last_success="timestamp", gap="text")
TYPES = dict(FIELDS, name="text", catalog="text", kind="text", identity="text")
LEVELS = ("LogAlways", "Critical", "Error", "Warning", "Information", "Verbose")

# Read a rolling window on each refresh. Overlap is intentional. A reset log
# can reuse record numbers and an inaccessible channel must never mean empty.
COLLECT = r"""
$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
$output=@{}
foreach($channel in @('System','Application')){
  $reader=$null
  try {
    $query=[System.Diagnostics.Eventing.Reader.EventLogQuery]::new(
      $channel,[System.Diagnostics.Eventing.Reader.PathType]::LogName,
      '*[System[TimeCreated[timediff(@SystemTime) <= 86400000]]]')
    $reader=[System.Diagnostics.Eventing.Reader.EventLogReader]::new($query)
    $rows=[System.Collections.Generic.List[object]]::new()
    while($null -ne ($e=$reader.ReadEvent())){
      try {
        $rows.Add(@{record_id=$e.RecordId;event_id=$e.Id;provider=$e.ProviderName;
          level=[int]$e.Level;event_time=$e.TimeCreated.ToUniversalTime().ToString('o')})
      } finally { $e.Dispose() }
    }
    $output[$channel]=$rows.ToArray()
  } catch { $output[$channel]=$null }
  finally { if($null -ne $reader){$reader.Dispose()} }
}
try {
  $output.Processes=@(foreach($p in Get-Process){
    $started=$null
    try { $started=$p.StartTime.ToUniversalTime().ToString('o') } catch {}
    @{name=$p.ProcessName;process_id=$p.Id;started=$started}
  })
} catch { $output.Processes=$null }
ConvertTo-Json -InputObject $output -Depth 4 -Compress
"""


def collect():
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result = subprocess.run([shell, "-NoProfile", "-NoLogo", "-NonInteractive", "-Command", COLLECT],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            creationflags=subprocess.CREATE_NO_WINDOW, check=True, timeout=110)
    return json.loads(result.stdout)


def instant(value):
    # .NET round-trip timestamps contain seven fractional digits. Python
    # 3.10 accepts only three or six. Keep microseconds until UTC conversion.
    value = re.sub(r"(\.\d{6})\d(?=Z$|[+-]\d\d:\d\d$)", r"\1", value)
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        raise ValueError("missing offset")
    return vp.utc(moment.astimezone(timezone.utc))


def label(value):
    if not isinstance(value, str) or not re.fullmatch(r"[^\\/:<>\x00-\x1f]{1,256}", value):
        raise ValueError("invalid label")
    return value


def number(value):
    if type(value) is not int or not 0 <= value <= 2**53-1:
        raise ValueError("invalid number")
    return value


def observation(channel, row, observed):
    if row.get("private") or row.get("encrypted"):
        raise ValueError("excluded")
    item = dict(catalog="windows", channel=channel, observed_at=observed)
    if channel == "Processes":
        pid = number(row["process_id"])
        item.update(kind="process", name=label(row["name"]), process_id=pid)
        if row.get("started"):
            item["started"] = instant(row["started"])
            item["process_key"] = vp.digest([pid, item["started"]])
        key = [channel, pid, item.get("started"), observed]
    else:
        level = number(row["level"])
        # Event source identifiers can have slash-separated namespaces. Keep
        # the segments, while still excluding rooted paths and URI schemes.
        provider = row["provider"]
        if (not isinstance(provider, str) or len(provider) > 256
                or any(s in (".", "..") or not label(s) for s in provider.split("/"))):
            raise ValueError("invalid provider")
        item.update(kind="alert" if level in (1, 2, 3) else "event", name=provider, provider=provider,
                    event_time=instant(row["event_time"]), event_id=number(row["event_id"]),
                    record_id=number(row["record_id"]),
                    severity=LEVELS[level] if level < len(LEVELS) else str(level))
        key = [channel, item["record_id"], item["event_time"], provider, item["event_id"]]
    item["identity"] = vp.digest(key)
    return item


def initialize(db):
    db.executescript("""
        PRAGMA trusted_schema=OFF;
        CREATE TABLE items(id INTEGER PRIMARY KEY, identity TEXT UNIQUE, channel TEXT,
                           kind TEXT, observed TEXT, stamp TEXT, payload TEXT, terms TEXT);
        CREATE INDEX by_kind ON items(kind,observed);
        CREATE INDEX by_stamp ON items(stamp);
        CREATE TABLE predicates(field TEXT PRIMARY KEY, datatype TEXT);
        CREATE TABLE coverage(channel TEXT PRIMARY KEY, state TEXT, last_success TEXT,
                              bookmark TEXT, latest TEXT, gap TEXT);
    """)
    # Views containing json_each require trusted_schema on older SQLite. Only
    # the signed derivative is opened, and the query adapter reads base tables.
    db.executemany("INSERT INTO predicates VALUES (?,?)", [
        (key, "http://www.w3.org/2001/XMLSchema#" +
         {"text": "string", "timestamp": "dateTime"}.get(kind, kind)) for key, kind in TYPES.items()])
    db.execute("""CREATE VIEW rdf AS SELECT 'urn:spacefinder:windows:'||i.identity AS subject,
        'urn:spacefinder:'||p.field AS predicate,j.value AS object,p.datatype,i.id AS node_id
        FROM items i, json_each(i.payload) j JOIN predicates p ON j.key=p.field""")


def insert(db, item):
    terms = "\n".join(str(v).casefold() for v in item.values())
    db.execute("""INSERT INTO items(identity,channel,kind,observed,stamp,payload,terms)
        VALUES(?,?,?,?,?,?,?) ON CONFLICT(identity) DO NOTHING""",
        (item["identity"], item["channel"], item["kind"], item["observed_at"],
         item.get("event_time", item["observed_at"]), vp.encode(item).decode(), terms))


def update(db, channels, now):
    observed = vp.utc(now)
    cutoff = vp.utc(now-timedelta(hours=HOURS))
    db.execute("DELETE FROM items WHERE stamp < ? OR kind='coverage'", (cutoff,))
    receipts = {}
    for channel in CHANNELS:
        prior = db.execute("SELECT last_success,bookmark,latest FROM coverage WHERE channel=?",
                           (channel,)).fetchone()
        success, bookmark, latest = prior or (None, None, None)
        rows = channels.get(channel)
        gap = None
        if not isinstance(rows, list) or (channel == "Processes" and not rows):
            gap = "unavailable"
        else:
            seen = set()
            newest = None
            for row in rows:
                try:
                    item = observation(channel, row, observed)
                except (KeyError, ValueError, TypeError, AttributeError):
                    gap = "skipped_entry"
                    continue
                if item.get("event_time", observed) < cutoff:
                    continue
                seen.add(item["identity"])
                if channel != "Processes":
                    newest = max(newest or ("", ""), (item["event_time"], item["identity"]))
                insert(db, item)
            if bookmark and latest >= cutoff and bookmark not in seen:
                gap = "log_rotated"
            if newest:
                latest, bookmark = newest
            if not gap:
                success = observed
        state = ("unavailable" if not success else "stale") if gap == "unavailable" else (
            "partial" if gap else "ready")
        db.execute("INSERT OR REPLACE INTO coverage VALUES(?,?,?,?,?,?)",
                   (channel, state, success, bookmark, latest, gap))
        status = dict(channel=channel, observed_at=observed, state=state, retention_hours=HOURS)
        if success:
            status["last_success"] = success
        if gap:
            status["gap"] = gap
        insert(db, dict(status, catalog="windows", kind="coverage", identity=vp.digest(["coverage", channel]),
                        name=channel))
        receipts[channel] = status
    return receipts


def publish(inbox, prior, checksum, collector=collect):
    try:
        channels = collector()
        if not isinstance(channels, dict):
            channels = {}
    except (subprocess.SubprocessError, OSError, ValueError):
        channels = {}
    with tempfile.TemporaryDirectory(dir=inbox) as tmp:
        path = Path(tmp) / "observations.sqlite"
        with closing(sqlite3.connect(path)) as db, db:
            if prior:
                if not re.fullmatch("[a-f0-9]{64}", prior["digest"]):
                    raise ValueError("invalid previous digest")
                previous = inbox / ("windows-" + prior["digest"] + ".sqlite")
                if previous.resolve(strict=True) != previous or checksum(previous) != prior["digest"]:
                    raise ValueError("previous observation checkpoint changed")
                with closing(sqlite3.connect(previous.as_uri()+"?mode=ro&immutable=1", uri=True)) as src:
                    src.backup(db)
            else:
                initialize(db)
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA secure_delete=ON")
            coverage = update(db, channels, datetime.now(timezone.utc))
            counts = dict(db.execute("SELECT kind,count(*) FROM items GROUP BY kind"))
            db.commit()
            if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise ValueError("invalid observation database")
        digest = checksum(path)
        target = inbox / ("windows-" + digest + ".sqlite")
        os.replace(path, target)
    return dict(digest=digest, bytes=target.stat().st_size, modifiedNs=str(target.stat().st_mtime_ns),
                count=sum(counts.values()), counts=counts, coverage=coverage, fields=FIELDS)
