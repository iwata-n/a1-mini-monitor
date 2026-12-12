from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from a1_mini_monitor import anomalies, capture
from a1_mini_monitor.private_files import append_check, read_photo, save_bytes, save_json


class PrivateFilesTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = self.root / "monitor"
        self.output.mkdir()
        self.name = "20260101-000000-123456.jpg"

    def test_new_files_are_private(self):
        path = self.output / self.name
        save_bytes(path, b"demo")
        save_json(self.output / "printer.json", {"enabled": False})
        append_check(self.output / "checks.jsonl", "{}")
        self.assertEqual(read_photo(self.output, path), b"demo")
        for entry in self.output.iterdir():
            self.assertEqual(entry.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(FileNotFoundError):
            read_photo(self.output, path, limit=2)

    def test_failed_replacement_keeps_original_and_cleans_staging_file(self):
        path = self.output / self.name
        save_bytes(path, b"before")
        with patch("a1_mini_monitor.private_files.os.replace", side_effect=OSError), self.assertRaises(OSError):
            save_bytes(path, b"after")
        self.assertEqual(path.read_bytes(), b"before")
        self.assertEqual(list(self.output.iterdir()), [path])

    def test_linked_archive_is_never_followed(self):
        other = self.root / "other"
        other.mkdir()
        (self.output / "anomalies").symlink_to(other, target_is_directory=True)
        photo = other / self.name
        photo.write_bytes(b"other")
        self.assertEqual(anomalies.evidence(self.output), {})
        with self.assertRaises(OSError):
            read_photo(self.output, self.output / "anomalies" / self.name)
        record = dict(event="inspection", verdict="suspect", photo=self.name)
        save_bytes(self.output / self.name, b"inside")
        anomalies.archive_photos(self.output, record, b"external")
        self.assertEqual(photo.read_bytes(), b"other")
        self.assertEqual(record["photo"], self.name)
        self.assertEqual((self.output / record["android_photo"]).read_bytes(), b"external")

    def test_symbolic_links_never_expose_or_overwrite_other_files(self):
        other = self.root / "other"
        other.write_bytes(b"private")
        path = self.output / self.name
        path.symlink_to(other)
        with self.assertRaises(OSError):
            read_photo(self.output, path)
        with self.assertRaises(OSError):
            append_check(path, "content")
        save_bytes(path, b"new")
        self.assertEqual(path.read_bytes(), b"new")
        self.assertEqual(other.read_bytes(), b"private")

    def test_image_dimensions_checked_before_decoding(self):
        with patch.object(capture.Image, "open") as decoder:
            image = decoder.return_value
            image.width = image.height = 10000
            with self.assertRaises(ValueError):
                capture.sharpness(b"synthetic", capture.DEFAULT_ROI)
            image.close.assert_called_once()
            image.load.assert_not_called()
