#!/usr/bin/env python3
"""
analyze_attributes.py - read the per-box attributes from the Label Studio JSON export.

    python analyze_attributes.py export_data/JSON/latest.json

YOLO labels only store class + box, so Object Quality / LQ cause / Pose live in the
Label Studio JSON export. This script:
    - writes metadata/box_attributes.csv (one row per box)
    - prints the attribute distribution (for the presentation)
    - checks consistency with the guideline:
        * every box has Object Quality and Pose
        * LQ has at least one cause, HQ has none
        * Truncation selected  <->  box touches the image border
        * no rotated boxes (guideline: axis-aligned)
"""

import csv
import json
import sys
from collections import Counter
from pathlib import Path

from import_labels import original_name

ROOT = Path(__file__).resolve().parent
QUALITY_NAMES = {"High Quality": "HQ", "Low Quality": "LQ"}
BORDER = 0.5  # percent; Label Studio stores box coordinates in percent of the image
IMAGE_LEVEL_CHOICE = "sample_type"  # name of the required Positive/Negative question (labelstudio/labeling_config.xml)


def split_and_name(image_url: str):
    """'/data/local-files/?d=train/img_001.jpg' -> ('train', 'img_001.jpg')"""
    path = image_url.split("?d=", 1)[-1]
    parts = path.split("/")
    return (parts[-2] if len(parts) > 1 else ""), parts[-1]


def main():
    if len(sys.argv) != 2:
        sys.exit("usage: python analyze_attributes.py <label-studio-export.json>")
    # load the Label Studio JSON export
    tasks = json.loads(Path(sys.argv[1]).expanduser().read_text(encoding="utf-8"))
    rows, issues, image_rows = [], [], []
    manifest = load_manifest()

    # go through every labeled image
    for task in tasks:
        split, image = split_and_name(task["data"].get("image", ""))
        image = original_name(image)
        record = manifest.get(image, {})
        split = record.get("split") or split
        annotations = [a for a in task.get("annotations", []) if not a.get("was_cancelled")]
        if not annotations:
            issues.append(f"{image}: no submitted annotation")
            continue
        if len(annotations) > 1:
            issues.append(f"{image}: {len(annotations)} annotations, using the latest")
        # use the latest annotation
        result = sorted(annotations, key=lambda a: a.get("updated_at", ""))[-1]["result"]

        # collect the image-level answer and each box with its attributes
        regions, answer = {}, ""
        for item in result:
            if item["type"] == "choices" and item["from_name"] == IMAGE_LEVEL_CHOICE:
                answer = item["value"]["choices"][0]  # image-level Positive / Negative
                continue
            region = regions.setdefault(item["id"], {"choices": {}})
            if item["type"] == "rectanglelabels":
                region["box"] = item["value"]
            elif item["type"] == "choices":
                region["choices"][item["from_name"]] = item["value"]["choices"]

        # count the boxes for the image-level check
        n_boxes = sum(1 for r in regions.values() if "box" in r)
        image_rows.append({"image": image, "split": split, "annotator_answer": answer or "(not answered)",
                           "boxes": n_boxes, "excel_sample_type": record.get("sample_type", "(unknown)")})

        # check each box and its attributes
        for region_id, region in regions.items():
            box = region.get("box")
            if box is None:
                issues.append(f"{image}: attributes without a box (region {region_id})")
                continue
            quality = [QUALITY_NAMES.get(q, q) for q in region["choices"].get("quality", [])]
            causes = region["choices"].get("lq_cause", [])
            pose = region["choices"].get("pose", [])
            x, y, w, h = box["x"], box["y"], box["width"], box["height"]
            touches = x <= BORDER or y <= BORDER or x + w >= 100 - BORDER or y + h >= 100 - BORDER
            where = f"{image} box {region_id}"

            # consistency checks between the attributes
            if not quality:
                issues.append(f"{where}: Object Quality missing")
            if not pose:
                issues.append(f"{where}: Pose missing")
            if quality == ["LQ"] and not causes:
                issues.append(f"{where}: LQ without a cause")
            if quality == ["HQ"] and causes:
                issues.append(f"{where}: HQ but cause {causes} selected")
            if "Truncation" in causes and not touches:
                issues.append(f"{where}: Truncation selected but box does not touch the border")
            if touches and quality == ["HQ"]:
                issues.append(f"{where}: box touches the border but is HQ (check truncation)")
            if abs(box.get("rotation", 0)) > 0.01:
                issues.append(f"{where}: rotated box ({box['rotation']:.1f} deg)")

            # one CSV row per box (percent converted to 0-1)
            rows.append({
                "image": image, "split": split, "region_id": region_id,
                "x_center": round((x + w / 2) / 100, 6), "y_center": round((y + h / 2) / 100, 6),
                "width": round(w / 100, 6), "height": round(h / 100, 6),
                "object_quality": "|".join(quality), "lq_cause": "|".join(causes),
                "pose": "|".join(pose), "touches_border": touches,
            })

    # save the per-box attributes as a CSV
    out = ROOT / "metadata" / "box_attributes.csv"
    with open(out, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, lineterminator="\n", fieldnames=list(rows[0].keys()) if rows else ["image"])
        writer.writeheader()
        writer.writerows(rows)

    # print counts for Object Quality, Pose and LQ causes
    print(f"Boxes: {len(rows)} in {len({r['image'] for r in rows})} images  ->  {out.relative_to(ROOT)}")
    for title, key in (("Object Quality", "object_quality"), ("Pose", "pose")):
        counts = Counter(r[key] or "(missing)" for r in rows)
        print(f"\n{title}:")
        for value, n in counts.most_common():
            print(f"  {value:<12} {n:>3}  ({n / len(rows):.0%})")
    causes = Counter(c for r in rows for c in r["lq_cause"].split("|") if c)
    lq = sum(r["object_quality"] == "LQ" for r in rows)
    print(f"\nLQ causes (of {lq} LQ boxes; a box can have both):")
    for value, n in causes.most_common():
        print(f"  {value:<12} {n:>3}")
    print(f"\nBy split: " + ", ".join(f"{s}: {sum(r['split'] == s for r in rows)} boxes" for s in ("train", "val")))

    print(f"\nConsistency issues (boxes): {len(issues)}")
    for issue in issues:
        print(f"  - {issue}")

    # image-level check: answer vs boxes vs Excel
    image_issues = check_image_level(image_rows)
    image_out = ROOT / "metadata" / "image_level_check.csv"
    with open(image_out, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, lineterminator="\n", fieldnames=["image", "split", "annotator_answer", "boxes",
                                                    "excel_sample_type", "status"])
        writer.writeheader()
        writer.writerows(image_rows)
    print(f"\nImage-level check (annotator answer vs. boxes vs. Excel)  ->  {image_out.relative_to(ROOT)}")
    for status, n in Counter(r["status"] for r in image_rows).most_common():
        print(f"  {status:<44} {n:>3}")
    print(f"Image-level issues: {len(image_issues)}")
    for issue in image_issues:
        print(f"  - {issue}")


def load_manifest() -> dict:
    """Look up the split and sample type by original filename."""
    manifest = ROOT / "metadata" / "manifest.csv"
    if not manifest.exists():
        return {}
    with open(manifest, newline="", encoding="utf-8") as handle:
        return {row["filename"]: row for row in csv.DictReader(handle)}


def check_image_level(image_rows) -> list:
    """An empty label must be a decision: compare the annotator's answer, the box count and the Excel."""
    issues = []
    for r in image_rows:
        answer, boxes, excel = r["annotator_answer"], r["boxes"], r["excel_sample_type"]
        if answer == "(not answered)":
            r["status"] = "not answered"
            issues.append(f"{r['image']}: no Positive/Negative answer ({boxes} boxes)")
        elif answer == "Positive" and boxes == 0:
            r["status"] = "Positive but no boxes (forgotten label?)"
            issues.append(f"{r['image']}: Positive but no boxes - label forgotten?")
        elif answer == "Negative" and boxes > 0:
            r["status"] = "Negative but has boxes"
            issues.append(f"{r['image']}: Negative but {boxes} boxes drawn")
        elif excel in ("Positive", "Negative") and answer != excel:
            r["status"] = "annotator disagrees with Excel"
            issues.append(f"{r['image']}: annotator says {answer}, Excel says {excel} - review")
        else:
            r["status"] = "ok"
    return issues


if __name__ == "__main__":
    main()
