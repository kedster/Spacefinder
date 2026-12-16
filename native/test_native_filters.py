import csv
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from reports import export
from searches import SearchCriteria
from spacefinder import App, Scanner


class NativeTreeTests(unittest.TestCase):
    def setUp(self):
        # Finalize earlier Tk widget cycles here, before thumbnail workers
        # can collect them on a thread that doesn't own the interpreter.
        import gc
        gc.collect()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.root = base / "test-root"
        self.alpha = self.root / "alpha"
        self.beta = self.root / "beta"
        for folder in (self.alpha, self.beta):
            folder.mkdir(parents=True)
        self.index = str(base / "fixture.sqlite")
        (self.alpha / "windows.ISO").write_bytes(b"1234")
        (self.beta / "other.iso").write_bytes(b"1234")
        for number in range(60):
            (self.alpha / f"log-{number:02}.txt").write_bytes(b"log")
        self.scan()
        self.app = App(self.index)
        self.addCleanup(self.close_app)
        self.app.update()

    def close_app(self):
        for pending in self.app.tk.splitlist(self.app.tk.call("after", "info")):
            self.app.after_cancel(pending)
        self.app.close()
        self.app.thumbs.pool.shutdown(wait=True)

    def scan(self):
        scan = Scanner(str(self.root), db_path=self.index, backend="crawl", incremental=True)
        scan.run()
        self.assertIsNone(scan.error)

    def names(self):
        return {row.name for row in self.app._result_rows.values()}

    def test_saved_scope_survives_rebuild_and_limits_export(self):
        a = self.app
        for name in ("large.iso", "large.jpg", "new.jpg", "other.zip"):
            file = self.alpha / name
            with file.open("wb") as out:
                out.truncate(2 << 20)
            if name != "new.jpg":
                os.utime(file, (1000000000, 1000000000))
        self.scan()
        a.load_index()
        a.jump(a.db.execute("SELECT id FROM dirs WHERE name='alpha'").fetchone()[0])
        a.min_size.set("> 1 MB")
        a.min_age.set("> 30 days")
        a.iso_btn.invoke()
        a.type_buttons["Pictures"].invoke()
        expected = {"large.iso", "large.jpg"}
        self.assertEqual(self.names(), expected)
        with patch("desktop_tools.simpledialog.askstring", return_value="Scoped"):
            a.save_current_search()
        a.restore_search(SearchCriteria(query="other.iso"))
        a.min_age.set("Any age")
        a.min_size.set("Any size")
        self.assertEqual(self.names(), {"other.iso"})
        rebuild = Scanner(str(self.root), db_path=self.index, backend="crawl", incremental=False)
        rebuild.run()
        self.assertIsNone(rebuild.error)
        a.load_index()
        saved = a.search_store.saved()[0][1]
        a.restore_search(saved)
        self.assertEqual(self.names(), expected)
        self.assertEqual(set(a.selected_types()), {"Pictures", "ISO"})
        self.assertEqual(a.stack[-1][1], "alpha")
        target = Path(self.index).with_suffix(".csv")
        export(a.db, str(target), **a.search_args())
        with target.open(encoding="utf-8-sig", newline="") as data:
            self.assertEqual({row["name"] for row in csv.DictReader(data)}, expected)
        a.restore_search(SearchCriteria(query="other.iso"))
        replacement = Scanner(str(self.beta), db_path=self.index, backend="crawl", incremental=False)
        replacement.run()
        self.assertIsNone(replacement.error)
        a.load_index()
        with patch("spacefinder.messagebox.showwarning") as warning:
            a.restore_search(saved)
            warning.assert_called_once()
        self.assertEqual(self.names(), {"other.iso"})

    def test_multi_target_save_rejects_changed_roots(self):
        a = self.app
        for roots in ([str(self.alpha), str(self.beta)], [str(self.root)]):
            scan = Scanner(roots, db_path=self.index, backend="crawl", incremental=False)
            scan.run()
            self.assertIsNone(scan.error)
            a.load_index()
            if len(roots) > 1:
                a.iso_btn.invoke()
                criteria = SearchCriteria.from_json(a.search_criteria().to_json())
                a.restore_search(criteria)
                self.assertEqual(self.names(), {"windows.ISO", "other.iso"})
        with patch("spacefinder.messagebox.showwarning") as warning:
            a.restore_search(criteria)
            warning.assert_called_once()

    def test_iso_scope_and_add_then_remove_on_rescan(self):
        selected = self.app.db.execute("SELECT id FROM dirs WHERE name='alpha'").fetchone()[0]
        self.app.jump(selected)
        self.assertIn("other.iso", self.names())  # Stock search remains global.
        self.app.iso_btn.invoke()
        self.assertEqual(self.names(), {"windows.ISO"})
        self.assertEqual(self.app.search_args()["scope"], selected)
        self.app.up()
        self.assertEqual(self.names(), {"windows.ISO", "other.iso"})
        self.app.jump(selected)
        self.app.cat.set("Pictures")
        self.app.run_search()
        self.assertEqual(self.names(), set())
        self.app.cat.set("All")
        self.app.run_search()
        (self.alpha / "new.iso").write_bytes(b"567890")
        self.scan()
        self.app.load_index(focus_path=str(self.alpha))
        self.assertEqual(self.names(), {"windows.ISO", "new.iso"})
        (self.alpha / "windows.ISO").unlink()
        self.scan()
        self.app.load_index(focus_path=str(self.alpha))
        self.assertEqual(self.names(), {"new.iso"})
        self.app.iso_btn.invoke()
        self.app.q.set("log-13")
        self.app.run_search()
        self.assertEqual(self.names(), {"log-13.txt"})

    def test_shared_type_buttons_are_off_then_filter_union_in_folder(self):
        (self.alpha / "portrait.png").write_bytes(b"synthetic image fixture")
        (self.beta / "outside.png").write_bytes(b"synthetic image fixture")
        (self.alpha / "archive.zip").write_bytes(b"synthetic zip fixture")
        self.scan()
        self.app.load_index(focus_path=str(self.alpha))
        a = self.app
        self.assertFalse(any(state.get() for state in a.cat_vars.values()))
        self.assertIs(a.iso_btn.master, a.type_buttons["Pictures"].master)
        a.iso_btn.invoke()
        self.assertEqual(self.names(), {"windows.ISO"})
        self.assertEqual(a.search_args()["scope"], a.stack[-1][0])
        a.type_buttons["Pictures"].invoke()
        self.assertEqual(self.names(), {"windows.ISO", "portrait.png"})
        self.assertTrue(a.cat_vars["ISO"].get())
        self.assertTrue(a.cat_vars["Pictures"].get())
        a.type_buttons["Pictures"].invoke()
        self.assertEqual(self.names(), {"windows.ISO"})
        a.iso_btn.invoke()
        self.assertIn("portrait.png", self.names())
        self.assertIn("archive.zip", self.names())
        self.assertNotIn("outside.png", self.names())
        self.assertFalse(any(state.get() for state in a.cat_vars.values()))
        a.type_buttons["Archives"].invoke()
        self.assertEqual(self.names(), {"archive.zip"})
        a.color_mode.set("Age")
        a.on_filter_change()
        self.assertTrue(a.type_buttons["Archives"].winfo_ismapped())
        self.assertTrue(a.cat_vars["Archives"].get())
        a.iso_btn.invoke()
        self.assertEqual(self.names(), {"archive.zip", "windows.ISO"})
        a.geometry("520x760")
        a.update()
        self.assertTrue(a.iso_btn.winfo_ismapped())
        self.assertGreater(a.tree.winfo_height(), 100)

    def test_top_filter_controls_reflow_and_results_keep_scroll_and_selection(self):
        a = self.app
        a.geometry("1300x860")
        a.update()
        wide = a.filter_bar.winfo_height()
        a.geometry("520x760")
        a.update()
        self.assertGreater(a.filter_bar.winfo_height(), wide)
        self.assertEqual(a.iso_btn.winfo_ismapped(), 1)
        self.assertGreater(a.tree.winfo_height(), 100)
        self.assertGreater(a.tree.winfo_width(), 220)
        a.tabs.select(a.tabs.tabs()[1])
        a.update()
        selected_folder = a.ftree.get_children()[0]
        a.ftree.selection_set(selected_folder)
        a.geometry("660x760")
        a.update()
        self.assertEqual(a.ftree.selection(), (selected_folder,))
        a.tabs.select(a.results_tab)
        a.update()
        a.tree.yview_moveto(0.5)
        pick = a.tree.get_children()[33]
        selected = a._result_rows[pick].path
        a.tree.selection_set(pick)
        before = a.tree.yview()[0]
        a.search()
        self.assertEqual([a._result_rows[i].path for i in a.tree.selection()], [selected])
        self.assertAlmostEqual(a.tree.yview()[0], before, places=1)


if __name__ == "__main__":
    unittest.main()
