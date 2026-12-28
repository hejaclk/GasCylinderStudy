"""Fine-tune a local YOLO11n detector and evaluate the selected checkpoint."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import random
import shutil
import tempfile

from validate_dataset import iou, validate

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "dataset"
OUT = ROOT / "training"
BASE = OUT / "yolo11n.pt"
SEED = 42
SIZE = 512
os.environ["YOLO_CONFIG_DIR"] = str(ROOT / ".yolo")
os.environ["MPLCONFIGDIR"] = str(ROOT / ".yolo/mpl")
os.environ["YOLO_OFFLINE"] = "true"
os.environ["YOLO_AUTOINSTALL"] = "false"
os.environ.setdefault("OMP_NUM_THREADS", "4")


def stage(folder):
    """Split only the training pool. Keep the six existing validation images for testing."""
    rng = random.Random(SEED)
    pool = sorted((DATA / "labels/train").glob("*.txt"))
    pos = [p for p in pool if p.read_text().strip()]
    neg = [p for p in pool if not p.read_text().strip()]
    dev = sorted(rng.sample(pos, 3) + rng.sample(neg, 1))
    splits = {"train": sorted(set(pool) - set(dev)), "val": dev,
              "test": sorted((DATA / "labels/val").glob("*.txt"))}
    manifest = {}
    seen = set()
    for split, labels in splits.items():
        manifest[split] = {}
        for label in labels:
            image = DATA / "images" / label.parent.name / (label.stem + ".jpg")
            digest = hashlib.sha256(image.read_bytes()).hexdigest()
            if digest in seen:
                raise ValueError(f"Duplicate image in experiment: {image.name}")
            seen.add(digest)
            manifest[split][image.name] = len(label.read_text().strip().splitlines())
            for kind, src in (("images", image), ("labels", label)):
                dest = folder / kind / split
                dest.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dest / src.name)
    config = folder / "data.yaml"
    config.write_text("train: images/train\nval: images/val\ntest: images/test\nnames: [gas_cylinder]\n")
    return config, manifest


def match_boxes(truth, predictions):
    """Match predictions in descending confidence order, at most once per label."""
    remaining = set(range(len(truth)))
    matches = []
    for score, box in sorted(predictions, reverse=True):
        overlap, index = max(((iou(box, truth[i]), i) for i in remaining), default=(0, None))
        if overlap >= 0.5:
            remaining.remove(index)
        else:
            index = None
        matches.append({"confidence": score, "xywh": box, "label": index})
    return {"detections": matches, "missed": sorted(remaining),
            "tp": len(truth) - len(remaining), "fp": len(matches) - len(truth) + len(remaining),
            "fn": len(remaining)}


def audit_predictions(output, folder):
    """Report one fixed operating point separately from the benchmark confidence sweep."""
    per_image = {}
    for image in sorted((folder / "images/test").glob("*.jpg")):
        label = folder / "labels/test" / image.with_suffix(".txt").name
        truth = [[float(v) for v in line.split()[1:]] for line in label.read_text().splitlines() if line.strip()]
        predictions = []
        files = list((output / "labels").glob(f"*{image.stem}.txt"))
        if files:
            for line in files[0].read_text().splitlines():
                cls, *box, score = map(float, line.split())
                if score >= 0.25:
                    predictions.append((score, box))
        per_image[image.name] = match_boxes(truth, predictions)
    totals = {k: sum(row[k] for row in per_image.values()) for k in ("tp", "fp", "fn")}
    return {"confidence": 0.25, "match_iou": 0.5, "nms_iou": 0.7, **totals, "images": per_image}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evaluate", type=Path, help="evaluate an existing local checkpoint without training")
    args = parser.parse_args()
    report = validate(DATA, 20, 0.9)
    if report["errors"]:
        raise SystemExit(report["errors"])
    from ultralytics import YOLO
    with tempfile.TemporaryDirectory() as tmp:
        config, manifest = stage(Path(tmp))
        print(json.dumps(manifest, indent=2))
        common = dict(data=str(config), imgsz=SIZE, batch=4, device="cpu", workers=0,
                      plots=False, project=str(OUT / "runs"), verbose=False)
        if args.evaluate:
            weights = args.evaluate.resolve(strict=True)
        else:
            if not BASE.exists() or hashlib.sha256(BASE.read_bytes()).hexdigest() != (
                    "0ebbc80d4a7680d14987a577cd21342b65ecfd94632bd9a8da63ae6417644ee1"):
                raise SystemExit("Download the YOLO11n weights described in README.md.")
            model = YOLO(str(BASE))
            model.train(**common, name="fit", epochs=40, patience=0, seed=SEED, deterministic=True,
                        optimizer="AdamW", lr0=0.001, amp=False, cache="ram", close_mosaic=8)
            weights = model.trainer.best
        model = YOLO(str(weights))
        metrics = model.val(**common, name="evaluation", split="test", save_txt=True, save_conf=True, iou=0.7)
        output = Path(metrics.save_dir)
        result = {"splits": manifest, "metrics": {k: float(v) for k, v in metrics.results_dict.items()}}
        result["checkpoint_sha256"] = hashlib.sha256(weights.read_bytes()).hexdigest()
        result["audit"] = audit_predictions(output, Path(tmp))
        (output / "metrics.json").write_text(json.dumps(result, indent=2) + "\n")
        print(weights, output, result["metrics"])


if __name__ == "__main__":
    main()
