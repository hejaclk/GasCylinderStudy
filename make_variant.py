#!/usr/bin/env python3
"""
make_variant.py - build dataset variants from the per-box attributes (Object Quality, LQ cause, Pose).

    python make_variant.py                 # builds all 6 variants into ./dataset_variants
    python make_variant.py --only only_hq  # one variant

Needs metadata/box_attributes.csv (run `python analyze_attributes.py <label-studio-export.json>` first).

Design rules (why the script looks the way it does)
  1. IMAGE level, never box level. A kept image keeps ALL its boxes. Dropping single boxes while keeping the
     image would turn real cylinders into unlabeled background, and the model would learn "no cylinder here".
  2. The validation split is the SAME in every variant (all val images). Only the training set changes, so
     variants are compared on identical data.
  3. Hard negatives stay in every variant except `no_negatives`, which exists to measure them.
  4. The original dataset is never modified. Images are hard-linked (no extra disk space, read-only use),
     labels are copied. Each variant folder gets a marker file; only folders with the marker are rebuilt.
  5. Every variant is checked with validate_dataset.py before it is reported.

Variants (each answers one question)
  baseline           all training images                                 reference
  only_hq            positives whose boxes are ALL HQ                    does clean-only beat everything?
  random_same_size   random positives, same image count as only_hq       is a difference quality or just less data?
  no_truncation      positives without any truncated box                 do cut-off cylinders help or hurt?
  no_negatives       all positives, no negative images                   do hard negatives reduce false alarms?
  upright_only       positives whose boxes are ALL upright               does an upright-only model miss lying / end-view?
"""
from __future__ import annotations

import argparse
import csv
import os
import random
import shutil
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from validate_dataset import validate  # noqa: E402  (same folder)

MARKER = ".variant_marker"
VARIANTS = ["baseline", "only_hq", "random_same_size", "no_truncation", "no_negatives", "upright_only"]
DESCRIPTION = {
    "baseline": "all training images (reference)",
    "only_hq": "positives whose boxes are all HQ, plus hard negatives",
    "random_same_size": "random positives, same count as only_hq (control), plus hard negatives",
    "no_truncation": "positives without any truncated box, plus hard negatives",
    "no_negatives": "all positives, no negative images",
    "upright_only": "positives whose boxes are all upright, plus hard negatives",
}


# --------------------------------------------------------------------------
def load_dataset(dataset: Path, attributes_csv: Path):
    """Return {split: {image_name: {'boxes': [attribute dicts]}}} using label files as ground truth."""
    if not attributes_csv.exists():
        sys.exit(f"{attributes_csv} not found. Run: python analyze_attributes.py <label-studio-export.json>")
    # group the box attributes by image
    attributes = defaultdict(list)
    with open(attributes_csv, newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            attributes[row["image"]].append(row)

    data = {}
    for split in ("train", "val"):
        data[split] = {}
        for image in sorted((dataset / "images" / split).glob("*.jpg")):
            label = dataset / "labels" / split / (image.stem + ".txt")
            if not label.exists():
                sys.exit(f"label file missing for {image.name}: run validate_dataset.py first")
            n_label_boxes = sum(1 for line in label.read_text().splitlines() if line.strip())
            boxes = attributes.get(image.name, [])
            if len(boxes) != n_label_boxes:  # attributes and YOLO labels must describe the same boxes
                sys.exit(f"{image.name}: {n_label_boxes} boxes in the label file but {len(boxes)} in "
                         f"{attributes_csv.name} - re-export from Label Studio and re-run the scripts")
            data[split][image.name] = {"boxes": boxes}
    return data


def causes(box) -> set:
    return {c for c in box["lq_cause"].split("|") if c}


def select(name: str, train: dict, seed: int) -> list:
    positives = {n: v for n, v in train.items() if v["boxes"]}
    negatives = [n for n, v in train.items() if not v["boxes"]]
    only_hq = [n for n, v in positives.items() if all(b["object_quality"] == "HQ" for b in v["boxes"])]
    if name == "baseline":
        return sorted(positives) + negatives
    if name == "only_hq":
        return sorted(only_hq) + negatives
    if name == "random_same_size":
        rng = random.Random(seed)
        return sorted(rng.sample(sorted(positives), len(only_hq))) + negatives
    if name == "no_truncation":
        keep = [n for n, v in positives.items() if not any("Truncation" in causes(b) for b in v["boxes"])]
        return sorted(keep) + negatives
    if name == "no_negatives":
        return sorted(positives)
    if name == "upright_only":
        keep = [n for n, v in positives.items() if all(b["pose"] == "Upright" for b in v["boxes"])]
        return sorted(keep) + negatives
    raise ValueError(name)


def link_or_copy(src: Path, dst: Path):
    try:
        os.link(src, dst)  # images are only ever read
    except OSError:
        shutil.copy2(src, dst)


def build(name: str, dataset: Path, out_dir: Path, data: dict, seed: int):
    target = out_dir / name
    if target.exists():
        if not (target / MARKER).exists() or target.parent != out_dir:
            sys.exit(f"{target} exists and was not created by this script - refusing to touch it")
        shutil.rmtree(target)  # only a folder this script created
    # choose the training images for this variant
    chosen_train = select(name, data["train"], seed)
    plan = {"train": sorted(chosen_train), "val": sorted(data["val"])}  # val is identical in every variant
    for split, images in plan.items():
        (target / "images" / split).mkdir(parents=True)
        (target / "labels" / split).mkdir(parents=True)
        for image in images:
            # link the image (no extra disk space)
            link_or_copy(dataset / "images" / split / image, target / "images" / split / image)
            shutil.copy2(dataset / "labels" / split / (Path(image).stem + ".txt"),
                         target / "labels" / split / (Path(image).stem + ".txt"))
    (target / "dataset.yaml").write_text(
        f"# variant '{name}': {DESCRIPTION[name]}\ntrain: images/train\nval: images/val\nnc: 1\nnames:\n  0: gas_cylinder\n",
        encoding="utf-8")
    # marker: this folder was created by this script
    (target / MARKER).write_text(f"{name}\nseed={seed}\n", encoding="utf-8")
    return target, plan


def describe(plan: dict, data: dict) -> dict:
    train = [data["train"][n] for n in plan["train"]]
    boxes = [b for v in train for b in v["boxes"]]
    return {
        "train_images": len(plan["train"]),
        "train_positive": sum(1 for v in train if v["boxes"]),
        "train_negative": sum(1 for v in train if not v["boxes"]),
        "train_boxes": len(boxes),
        "hq_boxes": sum(b["object_quality"] == "HQ" for b in boxes),
        "lq_boxes": sum(b["object_quality"] == "LQ" for b in boxes),
        "pose": dict(Counter(b["pose"] for b in boxes)),
        "val_images": len(plan["val"]),
        "val_boxes": sum(len(data["val"][n]["boxes"]) for n in plan["val"]),
    }


def main():
    parser = argparse.ArgumentParser(description="Build dataset variants from the per-box attributes.")
    parser.add_argument("--dataset", default=str(ROOT / "dataset"))
    parser.add_argument("--attributes", default=str(ROOT / "metadata" / "box_attributes.csv"))
    parser.add_argument("--out", default=str(ROOT / "dataset_variants"))
    parser.add_argument("--only", choices=VARIANTS, help="build a single variant")
    parser.add_argument("--seed", type=int, default=42, help="seed of the random control (default 42)")
    args = parser.parse_args()

    dataset, out_dir = Path(args.dataset).resolve(), Path(args.out).resolve()
    data = load_dataset(dataset, Path(args.attributes))
    out_dir.mkdir(parents=True, exist_ok=True)

    rows = []
    for name in ([args.only] if args.only else VARIANTS):
        target, plan = build(name, dataset, out_dir, data, args.seed)
        info = describe(plan, data)
        report = validate(target, 20, 0.9)  # same checks as validate_dataset.py
        info.update(variant=name, validation="PASSED" if not report["errors"] else f"FAILED ({len(report['errors'])} errors)",
                    warnings=len(report["warnings"]), description=DESCRIPTION[name])
        rows.append(info)

    print(f"{'variant':<18}{'train img':>10}{'pos/neg':>9}{'boxes':>7}{'HQ/LQ':>8}{'val img/box':>13}  validation")
    for r in rows:
        pos_neg = f"{r['train_positive']}/{r['train_negative']}"
        hq_lq = f"{r['hq_boxes']}/{r['lq_boxes']}"
        val = f"{r['val_images']}/{r['val_boxes']}"
        extra = "" if r["warnings"] == 0 else f" ({r['warnings']} warnings)"
        print(f"{r['variant']:<18}{r['train_images']:>10}{pos_neg:>9}{r['train_boxes']:>7}{hq_lq:>8}{val:>13}  "
              f"{r['validation']}{extra}")
    print("\nPose of the training boxes:")
    for r in rows:
        print(f"  {r['variant']:<18}{r['pose']}")

    # save the summary table as a CSV
    report_path = ROOT / "metadata" / "variants_report.csv"
    fields = ["variant", "train_images", "train_positive", "train_negative", "train_boxes", "hq_boxes",
              "lq_boxes", "val_images", "val_boxes", "validation", "warnings", "description"]
    with open(report_path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    print(f"\nReport: {report_path.relative_to(ROOT)}   Variants: {out_dir.relative_to(ROOT)}/")
    if any(r["validation"] != "PASSED" for r in rows):
        sys.exit(1)


if __name__ == "__main__":
    main()
