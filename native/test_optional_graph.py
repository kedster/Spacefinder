"""Exercise optional attributes against synthetic registered catalogs only."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

import index_graph as graph
import spacefinder_graph as reader
from test_catalog_delivery import fixture
from vortex_publisher import Incomplete


class OptionalGraphTests(unittest.TestCase):
    def test_sparse_properties_are_typed_and_scoped_per_catalog(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            src, target = base / "fixture.db", base / "export.sqlite"
            fixture(src)
            with closing(sqlite3.connect(src)) as db, db:
                for field, raw in [("rating", "0"), ("favorite", "false"), ("other", "99")]:
                    db.execute("INSERT INTO inventory_attributes VALUES(?,?,?)", (bytes(16), field, raw))
            extra = dict(rating="integer", favorite="boolean")
            graph.build(target, {"one": src, "two": src}, None, "a"*32, {"one": extra})
            with closing(sqlite3.connect(target)) as db:
                records = db.execute("SELECT catalog,rating FROM records WHERE rating IS NOT NULL").fetchall()
                self.assertEqual(records, [("one", 0)])
                self.assertEqual(db.execute("SELECT count(*) FROM attributes").fetchone()[0], 2)
                self.assertEqual(db.execute("SELECT object FROM rdf WHERE predicate=?",
                                            (graph.NS+"favorite",)).fetchall(), [(0,)])
            origin = dict(snapshot_id="a"*32, graph_digest="b"*64, source_id="spacefinder",
                          applied_revision="c"*64)
            fields = dict(graph.TYPES, **extra, record="text")
            result = reader.lookup(target, origin, fields, "favorite")
            self.assertEqual(len(result), 1)
            self.assertIs(result[0]["typed_value"]["value"], False)
            row = json.loads(reader.lookup(target, origin, fields, "@files")[0]["typed_value"]["value"])
            self.assertEqual(row["rating"], 0)
            self.assertNotIn("other", row)

    def test_conflicting_fields_cannot_widen_the_schema(self):
        for fields in ({"a": {"event_id": "text"}}, {"a": {"name": "boolean"}},
                       {"a": {"rating": "text"}, "b": {"rating": "integer"}}):
            with self.assertRaises(Incomplete):
                graph.attribute_types(fields)
