"""Offline checks for the split and the detector's per-image scorecard."""

from pathlib import Path
import tempfile
import unittest

from train_model import DATA, audit_predictions, match_boxes, stage


class TrainingTests(unittest.TestCase):
    def test_isolated_split(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config, splits = stage(root)
            self.assertTrue(config.is_file())
            self.assertEqual(set(splits["test"]), {p.name for p in (DATA / "images/val").glob("*.jpg")})
            self.assertEqual(len(set().union(*splits.values())), 30)
            for name, count, boxes in (("train", 20, 57), ("val", 4, 3), ("test", 6, 13)):
                self.assertEqual(len(splits[name]), count)
                self.assertEqual(sum(splits[name].values()), boxes)
            # No predictions means all held-out objects are missed.
            self.assertEqual(audit_predictions(root, root)["fn"], 13)

    def test_one_match_per_box(self):
        box = [0.5, 0.5, 0.3, 0.3]
        other = [0.1, 0.1, 0.1, 0.1]
        scores = match_boxes([box, other], [(0.4, box), (0.9, box)])
        self.assertEqual(scores["detections"][0]["confidence"], 0.9)
        self.assertEqual(scores["missed"], [1])
        self.assertEqual((scores["tp"], scores["fp"], scores["fn"]), (1, 1, 1))
        self.assertEqual(match_boxes([], [(0.6, box)])["fp"], 1)
