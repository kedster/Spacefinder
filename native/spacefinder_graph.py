"""Owner-side query adapter. Only the signed SpaceFinder derivative is opened."""
from contextlib import closing
import json
import re
import sqlite3


PROFILE = "spacefinder-index-v3"
VIDEOS = ("mkv mp4 m4v avi mov mpg mpeg wmv webm vob m2ts flv divx ogv 3gp asf rmvb").split()


def graph_path(root, head):
    digest = head["receipt"]["graph_digest"]
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("invalid digest")
    path = root / "inbox" / ("spacefinder-" + digest + ".sqlite")
    stat = path.stat()
    if (path.resolve(strict=True) != path or stat.st_size != head["bytes"]
            or str(stat.st_mtime_ns) != head["modifiedNs"]):
        raise ValueError("stale graph")
    return path


def condition(term, fields):
    if term in ("@all", "*", "record"):
        return "1", [], "record"
    if term in ("@files", "@folders"):
        return "kind=?", [term[1:-1]], "record"
    if term == "@system":
        return "system_file=1", [], "record"
    if term in ("@videos", "@logs"):
        ext = VIDEOS if term == "@videos" else ["log"]
        values = ext + ["."+e for e in ext]
        sql = "extension COLLATE NOCASE IN (" + ",".join("?" for _ in values) + ")"
        if term == "@videos":
            sql = "(" + sql + " OR category='Videos')"
        return sql, values, "record"
    if term in fields and re.fullmatch("[a-z_]+", term):
        return ("parent_iri" if term == "parent" else term) + " IS NOT NULL", [], term
    # The term is data, including quotes, wildcards and path separators.
    columns = ["name", "path", "extension", "category", "catalog", "kind", "identity",
               "modified", "accessed", "scanned", "parent_iri"]
    if re.fullmatch(r"[0-9.+-]+", term):
        columns.extend(key for key, kind in fields.items() if kind in ("integer", "decimal", "boolean"))
    tests = [f"instr(lower({key}),?1)" for key in columns]
    if term in ("true", "false"):
        tests.append("(system_file=1 OR empty=1)" if term == "true" else "(system_file=0 OR empty=0)")
    return "(" + " OR ".join(tests) + ")", [term], "record"


def value(row, field, kind):
    item = row["parent_iri" if field == "parent" else field]
    if item is None:
        return None
    if kind == "boolean":
        return bool(item)
    if kind == "text":
        return str(item)
    return item


def lookup(path, source, fields, term, offset=0, evidence_id=None, keyset=True):
    snapshot = source["snapshot_id"]
    if evidence_id is not None:
        match = re.fullmatch(r"sf\.([a-f0-9]{32})\.([1-9][0-9]*)\.([a-z_]+)", evidence_id)
        if not match or match[1] != snapshot or match[3] not in fields:
            return []
        where, args, field = "id=?", [int(match[2])], match[3]
    else:
        where, args, field = condition(term, fields)
    # Keyset continuation avoids repeatedly scanning all preceding matches.
    # The extra row only determines whether the current page is terminal.
    sql = f"SELECT * FROM records WHERE {where} AND id>? ORDER BY id LIMIT 51 OFFSET ?"
    args.extend((offset, 0) if keyset else (0, offset))
    cards = []
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.row_factory = sqlite3.Row
        for row in db.execute(sql, args):
            if field == "record":
                item = {k: value(row, k, t) for k, t in fields.items() if k != "record"}
                data = json.dumps({k: v for k, v in item.items() if v is not None},
                                  ensure_ascii=False, separators=(",", ":"))
            else:
                data = value(row, field, fields[field])
                if data is None:
                    continue
            cards.append(dict(source_id=source["source_id"], snapshot_id=snapshot,
                              graph_digest=source["graph_digest"], source_revision=source["applied_revision"],
                              evidence_id=f"sf.{snapshot}.{row['id']}.{field}", field_id=field,
                              typed_value=dict(type=fields[field], value=data), origin="observed"))
    return cards


def page(hits, extra, offset, selected):
    direct = selected == "spacefinder"
    if offset < 0 or (not direct and offset > len(hits) and not extra):
        raise ValueError("invalid cursor")
    candidates = hits[offset:] + extra
    result, size = [], 0
    for card in candidates:
        size += len(json.dumps(card, ensure_ascii=False).encode("utf8"))
        if len(result) >= 50 or size > 300000:
            break
        result.append(card)
    cursor = None
    if len(result) < len(candidates):
        if not result:
            raise ValueError("oversized record")
        cursor = result[-1]["evidence_id"].split(".")[2] if direct else str(offset+len(result))
    return result, cursor
