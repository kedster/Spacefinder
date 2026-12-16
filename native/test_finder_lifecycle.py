import sys
import threading
import tkinter as tk
import unittest
import weakref

from features import FinderWindow


@unittest.skipUnless(sys.platform == "win32", "Windows desktop")
class FinderLifecycleTests(unittest.TestCase):
    def test_close_releases_tk_state_while_worker_is_still_running(self):
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        release = threading.Event()
        finished = threading.Event()

        def worker(progress, cancel):
            release.wait(5)
            finished.set()
            return []

        window = FinderWindow(root, "Test", worker, None)
        message = weakref.ref(window.msg)
        pending = root.tk.call("after", "info")
        try:
            self.assertTrue(pending)
            window._close()
            self.assertTrue(window.cancel.is_set())
            self.assertIsNone(message())
            self.assertFalse(root.tk.call("after", "info"))
        finally:
            release.set()
        self.assertTrue(finished.wait(5))
