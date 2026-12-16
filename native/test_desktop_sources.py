"""Exercise the desktop Sources command in both supported Python layouts."""
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path


NATIVE = Path(__file__).resolve().parent

# Use a fresh interpreter so the archive cannot borrow imports from the checkout.
SMOKE = """
import sys
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, sys.argv[1])
from spacefinder import App

index = Path.cwd() / "fixture.sqlite"
catalog = index.with_name("fixture.context-sources.sqlite")
app = App(str(index))
app.withdraw()
try:
    assert not catalog.exists()
    menu = app.nametowidget(app["menu"])
    sources = app.nametowidget(menu.entrycget("Sources", "menu"))
    with patch("desktop_tools.messagebox.showerror") as error:
        sources.invoke(0)
        error.assert_not_called()
        window = app._context_sources_window
        assert catalog.is_file() and window.catalog_path.samefile(catalog)
        assert window.rows == {}
        folder = Path.cwd() / "sample"
        folder.mkdir()
        window.use(lambda s: s.register("demo", "folder", folder, body=False))
        sources.invoke(0)
        assert app._context_sources_window is window
        window.destroy()
        sources.invoke(0)
        reopened = app._context_sources_window
        assert reopened is not window and reopened.rows["demo"]["state"] == "never"
        (folder / "example.txt").touch()
        reopened.use(lambda s: s.refresh("demo"))
        reopened.load()
        reopened.tree.selection_set("demo")
        reopened.evidence()
        preview = reopened.preview_window
        preview.input.set("example")
        preview.submit.invoke()
        until = time.monotonic() + 5
        while preview.stop and time.monotonic() < until:
            app.update()
            time.sleep(.01)
        assert len(preview.hits) == 1
        preview.save_button.invoke()
        assert preview.tests[0].question == "example"
        preview.rerun_button.invoke()
        until = time.monotonic() + 5
        while preview.stop and time.monotonic() < until:
            app.update()
            time.sleep(.01)
        assert preview.tests[0].previous.count == 1
        preview.destroy()
        assert not list(Path.cwd().glob("*.jsonl"))
finally:
    app.close()
"""


class DesktopSourcesTests(unittest.TestCase):
    def check_app(self, entry, folder):
        subprocess.run([sys.executable, "-I", "-B", "-c", SMOKE, str(entry)],
                       cwd=folder, check=True, timeout=45)

    def test_desktop_sources(self):
        with tempfile.TemporaryDirectory() as folder:
            self.check_app(NATIVE, folder)

    def test_portable_sources(self):
        with tempfile.TemporaryDirectory() as folder:
            subprocess.run([sys.executable, str(NATIVE / "build_portable.py"),
                            "--output-dir", folder], cwd=folder, check=True,
                           stdout=subprocess.PIPE, timeout=45)
            archive = Path(folder) / "Spacefinder.pyz"
            with zipfile.ZipFile(archive) as bundle:
                for name in ("evidence_transfer.py", "transfer_registry.py"):
                    source = NATIVE.parent / "context" / name
                    if source.is_file():
                        self.assertEqual(bundle.read(name), source.read_bytes())
                self.assertFalse(any(name.startswith("test_") for name in bundle.namelist()))
            self.check_app(archive, folder)
