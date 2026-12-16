import os
import unittest
from unittest.mock import patch

import windows_disk


@unittest.skipUnless(windows_disk.WINDOWS, "Windows Shell")
class ShellPropertiesTests(unittest.TestCase):
    def test_properties_uses_shell_dialog_for_files_and_folders(self):
        with patch.object(windows_disk, "object_properties", return_value=True) as show, \
                patch.object(windows_disk, "execute") as execute:
            for path in ("folder name", "file name.txt"):
                windows_disk.shell_action(path, "properties")
                show.assert_called_with(None, windows_disk.SHOP_FILEPATH, os.path.abspath(path), None)
            execute.assert_not_called()

    def test_dialog_failure_is_reported(self):
        with patch.object(windows_disk, "object_properties", return_value=False):
            with self.assertRaisesRegex(OSError, "Properties"):
                windows_disk.shell_action("fixture.txt", "properties")
