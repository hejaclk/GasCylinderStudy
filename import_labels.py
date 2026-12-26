#!/usr/bin/env python3
"""
import_labels.py - bring a Label Studio YOLO export into the dataset.

    python import_labels.py ~/Downloads/project-2-at-....zip

Why this step exists:
    Label Studio 1.13 treats the per-box attributes (Object Quality, Pose) as extra
    "classes" in its YOLO export, so gas_cylinder may have a nonzero class ID.
    This script maps classes BY NAME, never by position, and stops on anything unexpected.

What it does:
    1. reads classes.txt from the export and finds 'gas_cylinder'
    2. checks every label line (5 numbers, expected class, values inside [0, 1])
    3. checks positives have boxes and negatives have none (from metadata/manifest.csv)
    4. writes the labels with class 0 next to their image:
       dataset/labels/train/<name>.txt or dataset/labels/val/<name>.txt
    5. writes dataset/classes.txt with the single class

Nothing is written if any check fails. Existing label files are only replaced with --overwrite.
"""

import argparse
import csv
import hashlib
import re
import sys
import tempfile
import zipfile
from pathlib import Path

CLASS_NAME = "gas_cylinder"
NEW_CLASS_ID = 0
ROOT = Path(__file__).resolve().parent
SPLITS = ("train", "val")


def original_name(filename: str) -> str:
    """Strip the upload ID that Label Studio adds to project image names."""
    return re.sub(r"^[0-9a-fA-F]{8}-(?=img_\d+\.jpg$)", "", filename)


def sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def open_export(source: Path, workdir: Path) -> Path:
    """Accept a .zip or an already extracted folder; return the folder."""
    if source.is_dir():
        return source
    if source.suffix.lower() != ".zip":
        sys.exit(f"Not a zip file or folder: {source}")
    with zipfile.ZipFile(source) as archive:
        for member in archive.namelist():  # refuse paths that would escape the temp folder
            if member.startswith("/") or ".." in Path(member).parts:
                sys.exit(f"Unsafe path inside zip: {member}")
        archive.extractall(workdir)
    return workdir


def load_sample_types() -> dict:
    manifest = ROOT / "metadata" / "manifest.csv"
    if not manifest.exists():
        sys.exit("metadata/manifest.csv not found - run prepare_dataset.py first.")
    with open(manifest, newline="", encoding="utf-8") as handle:
        return {row["filename"]: row["sample_type"] for row in csv.DictReader(handle)}


def dataset_images() -> dict:
    """{filename: split} for every image in dataset/images/train and /val."""
    found = {}
    for split in SPLITS:
        for path in (ROOT / "dataset" / "images" / split).iterdir():
            if path.is_file() and not path.name.startswith("."):
                found[path.name] = split
    return found


def main():
    # command-line options
    parser = argparse.ArgumentParser(description="Import a Label Studio YOLO export into dataset/labels.")
    parser.add_argument("export", help="Label Studio YOLO export (.zip or extracted folder)")
    parser.add_argument("--overwrite", action="store_true", help="replace existing label files")
    args = parser.parse_args()

    # work in a temporary folder that is deleted afterwards
    with tempfile.TemporaryDirectory() as tmp:
        export = open_export(Path(args.export).expanduser(), Path(tmp))
        classes_file = export / "classes.txt"
        if not classes_file.exists():
            sys.exit("classes.txt not found in the export - is this a YOLO export?")
        class_names = [line.strip() for line in classes_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        if CLASS_NAME not in class_names:
            sys.exit(f"'{CLASS_NAME}' not in export classes: {class_names}")
        # find gas_cylinder by name, not by position
        old_id = class_names.index(CLASS_NAME)
        print(f"Export classes: {len(class_names)}  ->  '{CLASS_NAME}' is id {old_id}, will become {NEW_CLASS_ID}")

        # what the source sheet says about each image
        sample_types = load_sample_types()
        images = dataset_images()
        problems, planned = [], {}
        label_dir = export / "labels"

        # check every exported label file
        for label_path in sorted(label_dir.glob("*.txt")):
            exported_name = label_path.stem + ".jpg"
            image_name = original_name(exported_name)
            if image_name in planned:
                problems.append(f"Multiple label files for {image_name}")
                continue
            if image_name not in images:
                problems.append(f"{label_path.name}: no image '{image_name}' in dataset/images")
                continue
            exported_image = export / "images" / exported_name
            if exported_image.exists() and sha256(exported_image) != sha256(
                    ROOT / "dataset" / "images" / images[image_name] / image_name):
                problems.append(f"{image_name}: exported image differs from the dataset image")

            lines = []
            # validate each line and rewrite the class as 0
            for number, raw in enumerate(label_path.read_text(encoding="utf-8").splitlines(), start=1):
                if not raw.strip():
                    continue
                parts = raw.split()
                where = f"{label_path.name} line {number}"
                if len(parts) != 5:
                    problems.append(f"{where}: expected 5 values, got {len(parts)}")
                    continue
                try:
                    cls = int(parts[0])
                    x, y, w, h = (float(v) for v in parts[1:])
                except ValueError:
                    problems.append(f"{where}: not numeric: {raw!r}")
                    continue
                if cls != old_id:
                    name = class_names[cls] if 0 <= cls < len(class_names) else "?"
                    problems.append(f"{where}: unexpected class {cls} ('{name}')")
                    continue
                if not all(0.0 <= v <= 1.0 for v in (x, y, w, h)) or w <= 0 or h <= 0:
                    problems.append(f"{where}: coordinates outside [0, 1] or zero size: {raw!r}")
                    continue
                lines.append(" ".join([str(NEW_CLASS_ID), *parts[1:]]))

            # positives need boxes, negatives must have none
            sample_type = sample_types.get(image_name, "")
            if sample_type == "Positive" and not lines:
                problems.append(f"{image_name}: positive image without any box")
            if sample_type == "Negative" and lines:
                problems.append(f"{image_name}: negative image has {len(lines)} box(es)")
            planned[image_name] = lines

        # images missing from the export: only negatives may be empty
        for image_name, split in images.items():  # images the export did not mention
            if image_name in planned:
                continue
            if sample_types.get(image_name) == "Negative":
                planned[image_name] = []  # negative: empty label file is correct
            else:
                problems.append(f"{image_name}: no label in the export (submit it in Label Studio)")

        # where each label file will be written
        destination = {name: ROOT / "dataset" / "labels" / images[name] / (Path(name).stem + ".txt")
                       for name in planned}
        if not args.overwrite:
            existing = [str(p.relative_to(ROOT)) for p in destination.values() if p.exists()]
            if existing:
                problems.append(f"{len(existing)} label file(s) already exist (use --overwrite): {existing[:3]}")

        # on any problem, write nothing and stop
        if problems:
            print("\nNOTHING WRITTEN - fix these first:")
            for problem in problems:
                print(f"  - {problem}")
            sys.exit(1)

        for name, lines in planned.items():
            # write one label file per image (empty for negatives)
            path = destination[name]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        (ROOT / "dataset" / "classes.txt").write_text(CLASS_NAME + "\n", encoding="utf-8")

    # print a short summary
    summary = {split: {"files": 0, "boxes": 0, "empty": 0} for split in SPLITS}
    for name, lines in planned.items():
        s = summary[images[name]]
        s["files"] += 1
        s["boxes"] += len(lines)
        s["empty"] += 0 if lines else 1
    print("\nLabels written:")
    for split in SPLITS:
        s = summary[split]
        print(f"  {split:<5}: {s['files']} files, {s['boxes']} boxes, {s['empty']} empty (negatives)")
    print(f"  dataset/classes.txt -> {CLASS_NAME}")


if __name__ == "__main__":
    main()
