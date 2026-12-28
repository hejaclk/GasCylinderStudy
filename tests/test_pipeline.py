"""Offline regression tests for the supplied case study."""

import csv
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from validate_dataset import validate

ROOT = Path(__file__).resolve().parents[1]


class PipelineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)

    def cli(self, script, *args, expected=0):
        result = subprocess.run(
            [sys.executable, script, *args], cwd=self.work,
            text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        self.assertEqual(result.returncode, expected, result.stdout)

    def check_report(self):
        actual = json.loads((self.work / "report.json").read_text())
        reference = json.loads((ROOT / "metadata/validation_report.json").read_text())
        for report in (actual, reference):
            report.pop("dataset")
        self.assertEqual(actual, reference)

    def test_supplied_dataset(self):
        self.cli(ROOT / "validate_dataset.py", "--report", "report.json")
        self.check_report()

    def test_demo_detects_planted_faults(self):
        self.cli(ROOT / "validate_dataset.py", "--demo", "--report", "demo.json", expected=1)
        counts = json.loads((self.work / "demo.json").read_text())["issue_counts"]
        for issue in ("tiny_box", "duplicate_box", "corrupt_image", "exif_rotation"):
            self.assertEqual(counts[issue], 1, issue)

    def test_invalid_labels(self):
        dataset = self.work / "dataset"
        shutil.copytree(ROOT / "dataset", dataset)
        labels = dataset / "labels/train"
        (labels / "img_001.txt").unlink()
        (labels / "orphan.txt").touch()
        (labels / "img_002.txt").write_text("0 1.1 0.5 0.2 0.2\n0 0.5 0.5 0 0.2\n")
        report = validate(dataset, min_box_px=20, dup_iou=0.9)
        self.assertTrue(report["errors"])
        for issue in ("missing_label", "orphan_label", "out_of_range", "non_positive_size"):
            self.assertEqual(report["issue_counts"][issue], 1, issue)

    def test_rebuild_from_local_exports(self):
        for script in ROOT.glob("*.py"):
            shutil.copy(script, self.work)
        metadata = self.work / "metadata"
        metadata.mkdir()
        shutil.copy(ROOT / "metadata/Wasteer_Data_Collection.xlsx", metadata)
        shutil.copytree(ROOT / "raw_images", self.work / "raw_images")
        self.cli("extract_urls.py")
        self.cli("prepare_dataset.py", "--no-download")
        summary = json.loads((metadata / "run_summary.json").read_text())
        self.assertEqual(summary["existing_verified"], 30)
        self.assertEqual(summary["failed_or_missing"], 0)
        self.cli("import_labels.py", ROOT / "export_data/YOLO/latest.zip")
        for split, expected in (("train", 24), ("val", 6)):
            folder = Path("dataset/labels") / split
            labels = sorted((ROOT / folder).glob("*.txt"))
            self.assertEqual(len(labels), expected)
            for label in labels:
                rebuilt = self.work / folder / label.name
                self.assertEqual(rebuilt.read_text().split(), label.read_text().split(), label.name)
        self.cli("validate_dataset.py", "--report", "report.json")
        self.check_report()
        self.cli("analyze_attributes.py", ROOT / "export_data/JSON/latest.json")
        self.cli("make_variant.py")
        for name in ("box_attributes.csv", "image_level_check.csv"):
            self.assertEqual((metadata / name).read_text(), (ROOT / "metadata" / name).read_text(), name)

        # Running make_variant.py --only replaces the working report with a single row.
        with (metadata / "variants_report.csv").open(newline="") as handle:
            variants = list(csv.DictReader(handle))
        expected = {
            "baseline": (24, 60), "only_hq": (14, 16), "random_same_size": (14, 31),
            "no_truncation": (18, 29), "no_negatives": (20, 60), "upright_only": (13, 24),
        }
        self.assertCountEqual([row["variant"] for row in variants], expected.keys())
        for row in variants:
            self.assertEqual((int(row["train_images"]), int(row["train_boxes"])), expected[row["variant"]])
            self.assertEqual((row["val_images"], row["val_boxes"]), ("6", "13"))
            self.assertEqual((row["validation"], row["warnings"]), ("PASSED", "0"))
