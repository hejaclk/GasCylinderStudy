"""Offline checks for original-only downloads and provider failures."""

import csv
import hashlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

import prepare_dataset as prep


def jpeg(size):
    buffer = io.BytesIO()
    Image.new("RGB", size).save(buffer, "JPEG")
    return buffer.getvalue()


class DownloadTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.paths = prep.Paths(Path(temp.name))
        self.paths.create_folders()
        self.record = Mock(filename="img_001.jpg", image_id="IMG_001", provider="wikimedia",
                           source_url="https://commons.wikimedia.org/wiki/File:Example.jpg")
        self.target = self.paths.raw / self.record.filename
        self.original = jpeg((400, 300))
        self.copy = jpeg((200, 150))
        self.record.original_width = 400
        self.record.original_height = 300
        self.record.original_sha256 = hashlib.sha256(self.original).hexdigest()
        self.record.dataset_sha256 = hashlib.sha256(self.copy).hexdigest()
        self.enterContext(patch.dict(os.environ, {"UNSPLASH_ACCESS_KEY": ""}))
        self.enterContext(patch.object(prep, "log"))

    def test_rejects_smaller_file_and_preserves_existing_copy(self):
        self.target.write_bytes(self.copy)
        with patch.dict(prep.RESOLVERS, wikimedia=Mock(return_value=prep.Resolved("https://example.org/a"))):
            with patch.object(prep, "fetch_image_bytes", return_value=(jpeg((100, 75)), 1)):
                row, = prep.step_b_acquire(self.paths, [self.record], True, upgrade_originals=True)
        self.assertEqual(row["status"], "failed")
        self.assertIn("SHA-256", row["error"])
        self.assertEqual(self.target.read_bytes(), self.copy)

    def test_rejects_unrecognized_existing_image(self):
        self.target.write_bytes(jpeg((400, 301)))
        row, = prep.step_b_acquire(self.paths, [self.record], False)
        self.assertEqual(row["status"], "failed")

    def test_repeated_rate_limits_retry_original_without_thumbnail(self):
        info = {"url": "https://upload.wikimedia.org/full.jpg", "sha1": hashlib.sha1(self.original).hexdigest()}
        limited = Mock(status_code=429, headers={"Retry-After": "600"})
        success = Mock(status_code=200, headers={"Content-Type": "image/jpeg"}, content=self.original)
        clock = 0

        def advance(seconds):
            nonlocal clock
            clock += seconds

        with (patch.object(prep, "wikimedia_api", return_value=info),
              patch.object(prep.requests.Session, "get", side_effect=[limited, limited, success]) as get,
              patch.object(prep.time, "monotonic", side_effect=lambda: clock),
              patch.object(prep.time, "sleep", side_effect=advance)):
            row, = prep.step_b_acquire(self.paths, [self.record], True)
        self.assertEqual(clock, 1200)
        self.assertEqual([call.args[0] for call in get.call_args_list], [info["url"]] * 3)
        self.assertEqual(row["status"], "downloaded")
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_unsplash_cannot_redirect_to_challenge(self):
        fetcher = Mock()
        response = Mock(status_code=307, is_redirect=True, headers={"Location": "/.within.website"})
        fetcher.get.return_value = response, 1
        with self.assertRaisesRegex(prep.FetchError, "307"):
            prep.resolve_unsplash(fetcher, "https://unsplash.com/photos/9saBNykkf_0")
        self.assertEqual(fetcher.get.call_count, 1)

    def test_unsplash_api_uses_same_photo(self):
        fetcher = Mock()
        response = Mock()
        response.json.return_value = {"url": "https://images.unsplash.com/photo-example"}
        fetcher.get.return_value = response, 1
        with patch.dict(os.environ, {"UNSPLASH_ACCESS_KEY": "test-key"}):
            result = prep.resolve_unsplash(fetcher, "https://unsplash.com/photos/example-9saBNykkf_0")
        fetcher.get.assert_called_once_with("https://api.unsplash.com/photos/9saBNykkf_0/download",
                                            headers={"Authorization": "Client-ID test-key"}, allow_redirects=False)
        self.assertEqual(result.image_url, "https://images.unsplash.com/photo-example")

    def test_incomplete_run_lists_every_missing_source(self):
        root = Path(prep.__file__).parent
        shutil.copy(root / prep.EXCEL_RELATIVE_PATH, self.paths.excel)
        result = subprocess.run(
            [sys.executable, prep.__file__, "--project-dir", self.paths.root, "--no-download"],
            text=True, capture_output=True,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("INCOMPLETE", result.stdout)
        with (self.paths.metadata / "manual_downloads.csv").open(newline="") as handle:
            failures = list(csv.DictReader(handle))
        self.assertEqual(len(failures), 30)
        for row in failures:
            self.assertIn(row["filename"], result.stdout)
            self.assertIn(row["source_url"], result.stdout)
            self.assertIn(row["error_reason"], result.stdout)
        self.assertFalse(any(self.paths.dataset.rglob("*.jpg")))

    def test_workbook_references(self):
        path = Path(prep.__file__).parent / prep.EXCEL_RELATIVE_PATH
        records, errors = prep.read_records(path)
        self.assertEqual(errors, [])
        self.assertEqual(len(records), 30)
        self.assertEqual(sum(r.original_sha256 != r.dataset_sha256 for r in records), 15)
        self.assertEqual((records[0].original_width, records[0].original_height), (640, 480))

    def test_bad_workbook_references_stop_preparation(self):
        shutil.copy(Path(prep.__file__).parent / prep.EXCEL_RELATIVE_PATH, self.paths.excel)
        workbook = prep.load_workbook(self.paths.excel)
        sheet = workbook.active
        for column in ("Original Width", "Original Height", "Original SHA256", "Dataset SHA256"):
            index = next(cell.column for cell in sheet[1] if cell.value == column)
            cell = sheet.cell(2, index)
            previous = cell.value
            cell.value = None
            with self.subTest(column=column), patch.object(prep, "load_workbook", return_value=workbook):
                with self.assertRaises(SystemExit):
                    prep.step_a_extract_urls(self.paths)
            cell.value = previous
