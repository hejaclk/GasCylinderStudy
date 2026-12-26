#!/usr/bin/env python3
"""
validate_dataset.py - audit a YOLO object-detection dataset without manual work.

    python validate_dataset.py                      # checks ./dataset
    python validate_dataset.py --report-txt metadata/validation_report.txt --report metadata/validation_report.json
    python validate_dataset.py --demo               # shows the flags on a temporary broken copy

Expected layout (standard YOLO):
    dataset/
      dataset.yaml            (names / nc)
      images/train, images/val
      labels/train, labels/val   (one .txt per image, same name; empty file = negative image)

ERRORS   (dataset is not usable, exit code 1)
    - image without label file / label file without image
    - corrupt or unreadable image
    - malformed label line (not 5 values, not numeric)
    - class id not defined in dataset.yaml
    - normalized values outside [0, 1], width/height <= 0
    - box extends outside the image
    - same image (identical bytes) in train and val  -> data leakage
WARNINGS (usable, but should be reviewed)
    - extremely tiny box (shorter side < --min-box-px pixels at original resolution)
    - duplicate box coordinates (identical line twice) or near-duplicate (IoU >= --dup-iou)
    - very large box (covers >= 95% of the image)
    - EXIF orientation tag other than 1: browsers and OpenCV rotate such a picture, plain pixel readers
      do not, so boxes drawn in one tool can end up rotated or shifted in another

SUMMARY REPORT
    total images, total boxes, positive vs. negative images, train/val split breakdown,
    plus one count per issue type ("POTENTIAL ISSUES"), then the detailed lists.

--demo copies the dataset to a temporary folder, plants one tiny box, one duplicate box, one
corrupt image and one image with an EXIF rotation tag, and validates that copy. The real dataset
is never modified.

Only the Python standard library and Pillow are needed.
"""

import argparse
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

from PIL import Image

SPLITS = ("train", "val")
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}
EDGE_TOLERANCE = 1e-6  # floating point slack for the "inside the image" check

# Every issue has a category; the report counts them. The first three are the ones the brief names.
ISSUE_TYPES = [
    ("tiny_box", "warning", "Extremely tiny boxes"),
    ("duplicate_box", "warning", "Duplicate box coordinates"),
    ("corrupt_image", "error", "Corrupt image files"),
    ("near_duplicate_box", "warning", "Near-duplicate boxes"),
    ("huge_box", "warning", "Boxes covering >= 95% of the image"),
    ("missing_label", "error", "Images without a label file"),
    ("orphan_label", "error", "Label files without an image"),
    ("bad_format", "error", "Malformed label lines"),
    ("unknown_class", "error", "Undefined class IDs"),
    ("out_of_range", "error", "Values outside [0, 1]"),
    ("non_positive_size", "error", "Width or height <= 0"),
    ("outside_image", "error", "Boxes extending outside the image"),
    ("leakage", "error", "Same image in train and val"),
    ("duplicate_image", "warning", "Identical image twice"),
    ("config", "warning", "dataset.yaml problems"),
    ("exif_rotation", "warning", "Images with EXIF rotation tag"),
]
SEVERITY = {key: severity for key, severity, _ in ISSUE_TYPES}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def read_class_names(yaml_path: Path) -> dict:
    """Minimal reader for the 'names:' block of dataset.yaml (no PyYAML needed).
    Supports  'names:\\n  0: gas_cylinder'  and  "names: ['gas_cylinder']"."""
    if not yaml_path.exists():
        return {}
    names, in_names = {}, False
    for raw in yaml_path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if line.startswith("names:"):
            rest = line[len("names:"):].strip()
            if rest.startswith("["):  # inline list
                items = [s.strip().strip("'\"") for s in rest.strip("[]").split(",") if s.strip()]
                return {i: n for i, n in enumerate(items)}
            in_names = True
            continue
        if in_names:
            if not raw.startswith((" ", "\t")):
                break  # next top-level key
            key, _, value = line.strip().partition(":")
            if key.strip().isdigit():
                names[int(key)] = value.strip().strip("'\"")
    return names


def iou(a, b) -> float:
    """IoU of two boxes given as (x_center, y_center, w, h), normalized."""
    ax1, ay1, ax2, ay2 = a[0] - a[2] / 2, a[1] - a[3] / 2, a[0] + a[2] / 2, a[1] + a[3] / 2
    bx1, by1, bx2, by2 = b[0] - b[2] / 2, b[1] - b[3] / 2, b[0] + b[2] / 2, b[1] + b[3] / 2
    inter = max(0.0, min(ax2, bx2) - max(ax1, bx1)) * max(0.0, min(ay2, by2) - max(ay1, by1))
    union = a[2] * a[3] + b[2] * b[3] - inter
    return inter / union if union > 0 else 0.0


EXIF_ORIENTATION_TAG = 274  # 1 = normal; 2-8 = the viewer must rotate/flip the picture before showing it


def check_image(path: Path):
    """Return (width, height, error, exif_orientation). Opens and fully decodes the image."""
    try:
        with Image.open(path) as im:
            im.verify()
        with Image.open(path) as im:
            im.load()
            orientation = im.getexif().get(EXIF_ORIENTATION_TAG, 1)
            return im.width, im.height, "", orientation
    except Exception as exc:  # any decoding problem means a corrupt image
        return 0, 0, f"{type(exc).__name__}: {exc}", 1


def size_bucket(w_px: float, h_px: float) -> str:
    """COCO convention: small < 32^2, medium < 96^2, large otherwise (pixel area)."""
    area = w_px * h_px
    return "small" if area < 32 ** 2 else "medium" if area < 96 ** 2 else "large"


# ---------------------------------------------------------------------------
# validation
# ---------------------------------------------------------------------------
def validate(dataset: Path, min_box_px: float, dup_iou: float):
    issues = []  # (category, message); severity comes from ISSUE_TYPES

    def flag(category, message):
        issues.append((category, message))

    # read the class names so label class IDs can be checked
    class_names = read_class_names(dataset / "dataset.yaml")
    if not class_names:
        flag("config", "dataset.yaml missing or without 'names' - class ids are not checked")

    # counters for the summary report
    stats = {s: {"images": 0, "positive": 0, "negative": 0, "boxes": 0} for s in SPLITS}
    boxes_per_class = Counter()
    sizes = Counter()
    boxes_per_image = []
    touching_border = 0
    hashes = defaultdict(list)

    for split in SPLITS:
        # list the images and label files of this split
        img_dir, lbl_dir = dataset / "images" / split, dataset / "labels" / split
        if not img_dir.is_dir():
            flag("missing_label", f"missing folder {img_dir}")
            continue
        images = {p.stem: p for p in sorted(img_dir.iterdir())
                  if p.suffix.lower() in IMAGE_EXTENSIONS and not p.name.startswith(".")}
        labels = {p.stem: p for p in sorted(lbl_dir.glob("*.txt"))} if lbl_dir.is_dir() else {}

        # 1) image <-> label pairs (set difference in both directions)
        for stem in sorted(set(labels) - set(images)):
            flag("orphan_label", f"[{split}] label without image: {labels[stem].name}")
        for stem in sorted(set(images) - set(labels)):
            flag("missing_label", f"[{split}] image without label file: {images[stem].name}")

        # check every image of the split
        for stem, img_path in images.items():
            stats[split]["images"] += 1
            # fingerprint the image to find duplicates and leakage later
            with img_path.open("rb") as handle:
                digest = hashlib.file_digest(handle, "sha256").hexdigest()
            hashes[digest].append(f"{split}/{img_path.name}")

            # 2) image integrity: open AND fully decode
            width, height, err, orientation = check_image(img_path)
            if err:
                flag("corrupt_image", f"[{split}] corrupt image {img_path.name}: {err}")
            elif orientation in range(2, 9):  # 1 = normal; 0 / other values are not rotations and are ignored by viewers
                flag("exif_rotation", f"[{split}] {img_path.name} has EXIF orientation {orientation}: "
                                      f"viewers rotate it, so boxes may be misplaced")

            # no label file: already reported above
            if stem not in labels:
                continue

            # 3) every label line
            boxes = []
            for number, raw in enumerate(labels[stem].read_text(encoding="utf-8").splitlines(), start=1):
                if not raw.strip():
                    continue
                where = f"[{split}] {labels[stem].name}:{number}"
                parts = raw.split()
                if len(parts) != 5:
                    flag("bad_format", f"{where} expected 5 values, got {len(parts)}: {raw!r}")
                    continue
                try:
                    cls = int(parts[0])
                    x, y, w, h = (float(v) for v in parts[1:])
                except ValueError:
                    flag("bad_format", f"{where} non-numeric value: {raw!r}")
                    continue
                if class_names and cls not in class_names:
                    flag("unknown_class", f"{where} class id {cls} not defined in dataset.yaml {class_names}")
                if not all(0.0 <= v <= 1.0 for v in (x, y, w, h)):
                    flag("out_of_range", f"{where} value outside [0, 1]: {raw!r}")
                    continue
                if w <= 0 or h <= 0:
                    flag("non_positive_size", f"{where} width/height must be positive: {raw!r}")
                    continue
                if (x - w / 2 < -EDGE_TOLERANCE or x + w / 2 > 1 + EDGE_TOLERANCE
                        or y - h / 2 < -EDGE_TOLERANCE or y + h / 2 > 1 + EDGE_TOLERANCE):
                    flag("outside_image", f"{where} box extends outside the image: {raw!r}")
                    continue

                # 4) checks that need the real image size (normalized -> pixels)
                if width and height:
                    w_px, h_px = w * width, h * height
                    if min(w_px, h_px) < min_box_px:
                        flag("tiny_box", f"{where} extremely tiny box {w_px:.0f}x{h_px:.0f}px "
                                         f"(< {min_box_px:.0f}px)")
                    sizes[size_bucket(w_px, h_px)] += 1
                if w * h >= 0.95:
                    flag("huge_box", f"{where} box covers {w * h:.0%} of the image")
                if x - w / 2 <= 0.001 or x + w / 2 >= 0.999 or y - h / 2 <= 0.001 or y + h / 2 >= 0.999:
                    touching_border += 1
                boxes.append((cls, (x, y, w, h), number))

            # 5) duplicates inside one image
            for i in range(len(boxes)):
                for j in range(i + 1, len(boxes)):
                    (ci, bi, ni), (cj, bj, nj) = boxes[i], boxes[j]
                    if ci != cj:
                        continue
                    if bi == bj:
                        flag("duplicate_box", f"[{split}] {labels[stem].name} lines {ni}&{nj}: "
                                              f"duplicate box coordinates")
                        continue
                    overlap = iou(bi, bj)
                    if overlap >= dup_iou:
                        flag("near_duplicate_box", f"[{split}] {labels[stem].name} lines {ni}&{nj}: "
                                                   f"near-duplicate (IoU {overlap:.2f})")

            stats[split]["boxes"] += len(boxes)
            stats[split]["positive" if boxes else "negative"] += 1
            boxes_per_class.update(cls for cls, _, _ in boxes)
            if boxes:
                boxes_per_image.append(len(boxes))

    # 6) leakage: identical image bytes in both splits
    for places in hashes.values():
        if len({p.split("/")[0] for p in places}) > 1:
            flag("leakage", f"same image in train and val (leakage): {places}")
        elif len(places) > 1:
            flag("duplicate_image", f"identical image appears twice: {places}")

    # collect everything into one summary for the report and the JSON file
    counts = Counter(category for category, _ in issues)
    return {
        "dataset": str(dataset),
        "classes": {str(k): v for k, v in class_names.items()},
        "total_images": sum(s["images"] for s in stats.values()),
        "total_boxes": sum(s["boxes"] for s in stats.values()),
        "positive_images": sum(s["positive"] for s in stats.values()),
        "negative_images": sum(s["negative"] for s in stats.values()),
        "splits": stats,
        "boxes_per_class": {class_names.get(k, str(k)): v for k, v in sorted(boxes_per_class.items())},
        "boxes_per_positive_image": {
            "min": min(boxes_per_image, default=0),
            "max": max(boxes_per_image, default=0),
            "mean": round(sum(boxes_per_image) / len(boxes_per_image), 2) if boxes_per_image else 0,
        },
        "box_sizes_coco": {k: sizes.get(k, 0) for k in ("small", "medium", "large")},
        "boxes_touching_image_border": touching_border,
        "settings": {"min_box_px": min_box_px, "dup_iou": dup_iou},
        "issue_counts": {key: counts.get(key, 0) for key, _, _ in ISSUE_TYPES},
        "errors": [m for c, m in issues if SEVERITY[c] == "error"],
        "warnings": [m for c, m in issues if SEVERITY[c] == "warning"],
    }


# ---------------------------------------------------------------------------
# report
# ---------------------------------------------------------------------------
def format_report(s: dict, show_all: bool, banner: str = "") -> str:
    out = []
    # the report is built as a list of text lines
    line = "=" * 72
    out += [line, f"DATASET VALIDATION REPORT  -  {s['dataset']}", line]
    if banner:
        out += [banner, line]

    # --- summary ---------------------------------------------------------
    classes = ", ".join(f"{k} = {v}" for k, v in s["classes"].items()) or "not defined"
    out += [
        "SUMMARY",
        f"  Classes                  : {classes}",
        f"  Total images             : {s['total_images']}",
        f"  Total bounding boxes     : {s['total_boxes']}",
        f"  Positive images          : {s['positive_images']}   (at least one box)",
        f"  Negative images          : {s['negative_images']}   (empty label file)",
        "",
        "  TRAIN / VAL SPLIT",
        f"  {'split':<7}{'images':>8}{'share':>8}{'positive':>10}{'negative':>10}{'boxes':>8}",
    ]
    total = s["total_images"] or 1
    for split in SPLITS:
        st = s["splits"][split]
        out.append(f"  {split:<7}{st['images']:>8}{st['images'] / total:>8.0%}"
                   f"{st['positive']:>10}{st['negative']:>10}{st['boxes']:>8}")
    out.append(f"  {'total':<7}{s['total_images']:>8}{1 if s['total_images'] else 0:>8.0%}"
               f"{s['positive_images']:>10}{s['negative_images']:>10}{s['total_boxes']:>8}")
    b, z = s["boxes_per_positive_image"], s["box_sizes_coco"]
    out += [
        "",
        f"  Boxes per positive image : min {b['min']}, max {b['max']}, mean {b['mean']}",
        f"  Box sizes (COCO)         : small {z['small']}, medium {z['medium']}, large {z['large']}",
        f"  Boxes touching border    : {s['boxes_touching_image_border']}   (likely truncated objects)",
        line,
    ]

    # --- one count per issue type ------------------------------------------
    cfg, counts = s["settings"], s["issue_counts"]
    labels = {key: text for key, _, text in ISSUE_TYPES}
    labels["tiny_box"] += f" (< {cfg['min_box_px']:.0f} px)"
    labels["near_duplicate_box"] += f" (IoU >= {cfg['dup_iou']})"
    out.append("POTENTIAL ISSUES (flags)")
    for i, (key, severity, _) in enumerate(ISSUE_TYPES):
        if i == 3:
            out.append("  other checks:")
        marker = "  <-- " + severity.upper() if counts[key] else ""
        out.append(f"  {labels[key]:<46}: {counts[key]}{marker}")
    out.append(line)

    # --- details -------------------------------------------------------------
    for title, items in (("ERRORS", s["errors"]), ("WARNINGS", s["warnings"])):
        out.append(f"{title}: {len(items)}")
        for item in (items if show_all else items[:20]):
            out.append(f"  - {item}")
        if not show_all and len(items) > 20:
            out.append(f"  ... {len(items) - 20} more (use --all)")
    out.append(line)
    out.append("RESULT: " + ("FAILED - fix the errors above (exit code 1)" if s["errors"] else
                             "PASSED" + (" with warnings - please review" if s["warnings"] else "")))
    return "\n".join(out)


# ---------------------------------------------------------------------------
# demo: a temporary copy with planted issues
# ---------------------------------------------------------------------------
def build_demo_copy(dataset: Path, target: Path) -> list:
    """Copy the dataset and plant one tiny box, one duplicate box, one corrupt image and one EXIF rotation.
    Images are hard-linked (no extra disk space), every other file is a real copy, and every
    planted change REPLACES the file instead of editing it, so the original is never touched."""
    shutil.copytree(dataset, target, copy_function=_copy_demo_file)
    positives = sorted(p for p in (target / "labels" / "train").glob("*.txt") if p.read_text().strip())
    if len(positives) < 3:
        sys.exit("--demo needs at least 3 positive train images")
    planted = []

    # fault 1: a tiny box
    tiny = positives[0]
    _replace(tiny, tiny.read_text(encoding="utf-8") + "0 0.500000 0.500000 0.003000 0.003000\n")
    planted.append(f"tiny box             -> appended to labels/train/{tiny.name}")

    # fault 2: a duplicate box
    dup = positives[1]
    text = dup.read_text(encoding="utf-8")
    _replace(dup, text + text.splitlines()[0] + "\n")
    planted.append(f"duplicate box        -> first line repeated in labels/train/{dup.name}")

    # fault 3: a corrupt image (file cut short)
    corrupt = target / "images" / "train" / (positives[2].stem + ".jpg")
    _replace(corrupt, corrupt.read_bytes()[:2000])
    planted.append(f"corrupt image        -> images/train/{corrupt.name} cut to 2000 bytes")

    # fault 4: an image with an EXIF rotation tag
    rotated = target / "images" / "train" / (positives[3].stem + ".jpg") if len(positives) > 3 else None
    if rotated is not None:
        with Image.open(rotated) as im:
            exif = im.getexif()
            exif[EXIF_ORIENTATION_TAG] = 6  # "rotate 90 degrees clockwise when displaying"
            buffer = io.BytesIO()
            im.convert("RGB").save(buffer, "JPEG", quality=90, exif=exif)
        _replace(rotated, buffer.getvalue())
        planted.append(f"EXIF rotation       -> images/train/{rotated.name} saved with orientation tag 6")
    return planted


def _copy_demo_file(src, dst):
    """Hard-link images only (read-only use); copy everything else."""
    if Path(src).suffix.lower() in IMAGE_EXTENSIONS:
        try:
            os.link(src, dst)
            return dst
        except OSError:
            pass
    shutil.copy2(src, dst)
    return dst


def _replace(path: Path, content):
    """Write new content as a NEW file: unlink first, so a hard link to the original is never written through."""
    path.unlink()
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")


# ---------------------------------------------------------------------------
def main():
    # command-line options
    parser = argparse.ArgumentParser(description="Validate a YOLO object-detection dataset.")
    parser.add_argument("--dataset", default=str(Path(__file__).resolve().parent / "dataset"),
                        help="dataset folder (default: ./dataset next to this script)")
    parser.add_argument("--min-box-px", type=float, default=20,
                        help="flag a box whose shorter side is below this many pixels (default 20)")
    parser.add_argument("--dup-iou", type=float, default=0.9,
                        help="flag two boxes of the same class overlapping at least this much (default 0.9)")
    parser.add_argument("--report", help="also write the report as JSON to this file")
    parser.add_argument("--report-txt", help="also write the printed report to this text file")
    parser.add_argument("--all", action="store_true", help="print every error/warning, not only the first 20")
    parser.add_argument("--demo", action="store_true",
                        help="validate a temporary copy with one tiny box, one duplicate box and one "
                             "corrupt image planted (the real dataset is not modified)")
    args = parser.parse_args()

    # stop early if the dataset folder does not exist
    dataset = Path(args.dataset).expanduser().resolve()
    if not dataset.is_dir():
        sys.exit(f"Dataset folder not found: {dataset}")

    # demo mode: validate a temporary copy with planted faults
    if args.demo:
        with tempfile.TemporaryDirectory() as tmp:
            demo = Path(tmp) / "dataset_demo"
            planted = build_demo_copy(dataset, demo)
            summary = validate(demo, args.min_box_px, args.dup_iou)
            banner = "DEMO MODE - temporary copy, real dataset untouched. Planted issues:\n" + \
                     "\n".join(f"  * {p}" for p in planted)
            text = format_report(summary, args.all, banner)
    else:
        # normal mode: validate the real dataset
        summary = validate(dataset, args.min_box_px, args.dup_iou)
        text = format_report(summary, args.all)

    # print the report, then write the optional report files
    print(text)
    if args.report_txt:
        Path(args.report_txt).write_text(text + "\n", encoding="utf-8")
        print(f"Text report written to {args.report_txt}")
    if args.report:
        Path(args.report).write_text(json.dumps(summary, indent=2), encoding="utf-8")
        print(f"JSON report written to {args.report}")
    # exit code 1 when there are errors, so a CI job can stop
    sys.exit(1 if summary["errors"] else 0)


if __name__ == "__main__":
    main()
