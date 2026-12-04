"""Regression coverage for Windows checkout conversion and package version parsing."""
from io import BytesIO
import os
import re
from tarfile import open as open_tar
import unittest
from unittest.mock import patch

from build import APP, desktop_version, git, tracked_files


class DesktopBuildTests(unittest.TestCase):
    def test_windows_archive_reproduces_old_failure_and_packages_canonical_bytes(self):
        init = f"{APP}/desktop_companion/__init__.py"
        packaged = "app/desktop_companion/__init__.py"
        commit = git("rev-parse", "HEAD").decode().strip()
        expected = dict(tracked_files(commit))
        windows = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.autocrlf", "GIT_CONFIG_VALUE_0": "true"}
        with patch.dict(os.environ, windows):
            raw = git("archive", commit, init)
            with open_tar(fileobj=BytesIO(raw)) as source:
                old_archive_member = source.extractfile(init).read()
            self.assertIn(b"\r\n", old_archive_member)
            self.assertIsNone(re.search(rb'^APP_VERSION = "([0-9.]+)"$', old_archive_member, re.M))
            self.assertEqual(desktop_version(old_archive_member), desktop_version(expected[packaged]))
            self.assertEqual(dict(tracked_files(commit)), expected)

    def test_version_accepts_text_layout_without_importing_the_module(self):
        for source in (b'APP_VERSION = "11.6.2"\n', b"APP_VERSION='11.6.2'\r\n",
                       b"APP_VERSION = '11.6.2'", b'raise RuntimeError()\nAPP_VERSION = "11.6.2"\n'):
            with self.subTest(source=source):
                self.assertEqual(desktop_version(source), "11.6.2")

    def test_missing_dynamic_malformed_and_duplicate_versions_stop_packaging(self):
        for source in (b"", b'APP_VERSION = helper()\n', b'APP_VERSION = "11..2"\n',
                       b'APP_VERSION = "1.2.3"\nAPP_VERSION = "4.5.6"\n'):
            with self.subTest(source=source), self.assertRaisesRegex(ValueError, "literal APP_VERSION"):
                desktop_version(source)
