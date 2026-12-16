"""A refresh worker must not inherit cleanup of a previous Tk interpreter."""
import gc
import tempfile
import tkinter as tk
import unittest
import weakref
from pathlib import Path

from context_sources_gui import SourcesWindow


class SourceLifecycleTests(unittest.TestCase):
    def test_reopen_collects_closed_interpreter_before_worker_start(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "catalog.sqlite"
            enabled = gc.isenabled()
            gc.disable()
            try:
                root = tk.Tk()
                root.withdraw()
                SourcesWindow(root, path)
                root.update()
                old = weakref.ref(root)
                root.destroy()
                del root
                root = tk.Tk()
                try:
                    root.withdraw()
                    SourcesWindow(root, path)
                    root.update()
                    self.assertIsNone(old())
                finally:
                    root.destroy()
            finally:
                if enabled:
                    gc.enable()
                gc.collect()
