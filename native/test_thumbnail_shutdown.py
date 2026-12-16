import threading
import unittest
import weakref
from unittest.mock import Mock, patch

from features import Thumbs


class ThumbnailShutdownTests(unittest.TestCase):
    def test_running_render_cannot_keep_the_window_alive(self):
        started = threading.Event()
        release = threading.Event()

        def render(path, size):
            started.set()
            release.wait(5)
            return b"fixture"

        with patch("features.render_thumb", new=render):
            root = Mock()
            root.after.return_value = "pending"
            thumbs = Thumbs(root)
            pool = thumbs.pool
            ref = weakref.ref(thumbs)
            try:
                thumbs.get("fixture.png", 40, Mock())
                self.assertTrue(started.wait(5))
                thumbs.close()
                root.after_cancel.assert_called_once_with("pending")
                self.assertFalse(thumbs.waiting)
                root.reset_mock()
                del thumbs
                self.assertIsNone(ref())
            finally:
                release.set()
                pool.shutdown(wait=True)
