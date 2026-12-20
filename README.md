# Wasteer Gas Cylinder Dataset – Preparation Automation

`prepare_dataset.py` prepares the 30-image gas cylinder dataset (YOLO format) with **one command**:

```bash
cd <project folder>
source .venv/bin/activate      # needed once per terminal window, otherwise "python: command not found"
python prepare_dataset.py
```

Without activating: `.venv/bin/python prepare_dataset.py`.

Python 3.9, libraries: `openpyxl`, `requests`, `Pillow` (see `requirements.txt`).
The Excel file is only read, **never modified**.

---

## Folder structure (created automatically if missing)

```text
Wasteer_Project/
├── prepare_dataset.py
├── metadata/
│   ├── Wasteer_Data_Collection.xlsx      <- source (input)
│   ├── image_urls.csv                    <- extracted URLs
│   ├── download_report.csv               <- result per image
│   ├── manual_downloads.csv              <- images YOU must download
│   ├── exact_duplicates.csv
│   ├── near_duplicates.csv
│   ├── manifest.csv                      <- one row per image, all info
│   └── run_summary.json
├── raw_images/                           <- original downloads (never modified)
└── dataset/
    ├── dataset.yaml                      <- YOLO config (class 0 = gas_cylinder)
    ├── images/{train,val}/               <- filled only when everything is OK
    └── labels/{train,val}/               <- stays EMPTY until Label Studio annotation
```

---

## What the script does

| Step | What happens |
|---|---|
| **A** | Reads sheet `Data_Collection` (or the older name `Eliminated_Data Collection`). Finds the real URL in each *Source page URL* cell (embedded hyperlink, `=HYPERLINK()` formula or plain URL) and writes `image_urls.csv`. Aborts if the sheet does not contain exactly 30 records (25 positive / 5 negative), if IDs or filenames repeat, or if the required Regulator_Pada_Tabung_Gas_LPG page (formerly IMG_039) is missing. |
| **B** | Downloads each missing image to `raw_images/` using the **exact filename from Excel**. Existing files are never overwritten or re-downloaded. |
| **C** | Anything that failed goes to `manual_downloads.csv` with the reason. The script never stops because of one failed image. |
| **D** | Pillow opens and fully decodes every image: detects corrupt files, records real format and width/height, flags images with a side < 100 px or a wrong extension (e.g. PNG saved as `.jpg`). Nothing is deleted. |
| **E** | SHA-256 finds exact duplicates; dHash (64-bit, distance ≤ 10) finds near-duplicates. Both are reported, with a `cross_split_leakage` column. |
| **F** | If all 30 images are valid, creates a reproducible 80/20 split (seed 42): 20+4 train, 5+1 val. Sample Category is balanced (e.g. High/Mixed/Low quality appear in val proportionally). Duplicate clusters are never split across train and val. |
| **G** | Writes `dataset/dataset.yaml`. Label folders are not touched, no boxes are invented. |

### How downloading works

| Site | Method |
|---|---|
| Wikimedia Commons | 1) Official API returns the **original file URL**; downloaded bytes are checked against the SHA-1 Wikimedia publishes. 2) Wikimedia rate-limits original downloads per IP (HTTP 429, `Retry-After: 600`) and asks scripts to use **standard thumbnail sizes** instead. So when the original is rate limited, the script uses the **largest standard thumbnail** (3840 / 1920 / 1280 / 960 px wide). It is accepted only if good enough: long side ≥ 1280 px, or ≥ 85 % of the original. This is never silent: `quality_tier` in `download_report.csv` / `manifest.csv` says `original` or `wikimedia_thumbnail`, with the original and downloaded size. 3) If neither is acceptable (small original), the script waits **once** for the limit to expire (`--max-wait`, default 900 s) and downloads the original. |
| Unsplash | Official `/photos/<id>/download` endpoint, which redirects to the full-size file. |
| Pixabay, PICRYL | **Manual only** (see below). |

Safety rules: a response must have an `image/*` content type and must open in Pillow, otherwise it is rejected (HTML pages are never saved as images). The file is saved under its final name only after it passed these checks. No lower-resolution preview is ever substituted.

### Errors and rate limits

- Temporary errors (timeout, network error, HTTP 429/500/502/503/504): up to **3 retries**, waiting for the `Retry-After` header, otherwise 5 s → 10 s → 20 s.
- If a site asks for a long wait (Wikimedia sends 600 s), the first pass does **not idle**: it falls back to the thumbnail (Wikimedia) or defers the image. Deferred images are retried after one bounded wait (`--max-wait`). Anything still failing is listed in `manual_downloads.csv`. You can always run the command again – existing images are reused and only missing ones are tried.
- Permanent errors (403, 404): no retry.
- The script waits 2 s between Wikimedia requests and 1 s between others.

---

## Typical workflow

1. `python prepare_dataset.py`
2. Open `metadata/manual_downloads.csv`. For each row:
   - if the reason is **HTTP 429**: wait the time mentioned (≈10 min) and just run the script again; or download manually,
   - if the reason is **Pixabay / PICRYL**: open `source_url` in your browser, download the **original/largest** size, and save it as `raw_images/<filename>` – exact name, same capitalisation (e.g. `IMG_062.jpg`, but `img_035.jpg`).
3. `python prepare_dataset.py` again. Manual files are validated exactly like automatic ones.
4. If the summary says `Wikimedia thumbnails in use: N`, run `python prepare_dataset.py --upgrade-originals` (once, let it wait) to get the full-resolution originals. Repeat until the summary shows `Failed / missing images : 0`. Then the split is created.
5. If `near_duplicates.csv` lists pairs: **look at them yourself**. If you accept them, run  
   `python prepare_dataset.py --accept-near-duplicates`  
   (duplicate pairs are then kept in the same split). Exact duplicates always block the split – replace one image of each group.
6. Annotate the images in `dataset/images/{train,val}` with Label Studio and export YOLO labels into `dataset/labels/{train,val}`.

### Why is the split sometimes "NOT created"?

The summary line `Train / val split` tells the reason: images missing/invalid, exact duplicates, or near-duplicates not yet reviewed. This is intentional – the split is never created from an incomplete dataset. If `dataset/images/` already contains files that do not match the new plan (for example you replaced an image after the split), the script refuses to continue instead of deleting anything; clear `dataset/images/train` and `val` yourself and run again.

---

## Options

| Option | Meaning |
|---|---|
| `--seed 42` | seed of the split (same seed + same images = same split) |
| `--accept-near-duplicates` | confirm that you reviewed `near_duplicates.csv` |
| `--no-download` | do not contact any website, only validate / split what is in `raw_images/` |
| `--upgrade-originals` | replace Wikimedia **thumbnails** from earlier runs by the full-resolution **originals**. Waits for Wikimedia's rate limit (10 min pauses, total 10–30 min). A thumbnail is replaced only after the original was downloaded and verified (SHA-1 + Pillow); on failure the thumbnail is kept. |
| `--max-wait 900` | seconds the script may wait once for a rate limit to expire to get an original file (0 = never wait) |
| `--contact you@example.com` | optional contact added to the User-Agent (Wikimedia recommends it for scripts; never stored) |
| `--near-threshold 10` | dHash distance (0–64) up to which images count as near-duplicates |

---

## Reports

| File | Content |
|---|---|
| `image_urls.csv` | ID, filename, real source URL, where the URL was found, provider, author, license, type, category |
| `download_report.csv` | status per image (`downloaded`, `already_present`, `failed`, `invalid_existing`, `name_mismatch`), `quality_tier`, original and downloaded size, resolved image URL, attempts, bytes, error. *Describes the latest run only*, so after a rerun previously downloaded images show `already_present`. |
| `manual_downloads.csv` | image ID, filename, source URL, error reason, what to do |
| `exact_duplicates.csv` / `near_duplicates.csv` | duplicate groups / pairs with train/val placement and leakage flag |
| `manifest.csv` | everything per image: status, format, size, hashes, duplicates, split |
| `run_summary.json` | counts and settings of the run |

---

## Notes for explaining the design (interview)

- **Idempotent**: a rerun never overwrites or re-downloads valid images, so it can be repeated safely.
- **Exact-case filenames**: macOS ignores filename case, so the script compares names exactly. A file `img_062.jpg` where Excel says `IMG_062.jpg` is reported (not silently accepted, not overwritten).
- **No leakage**: duplicates are clustered (union-find) and a cluster always lands in one split.
- **Reproducible split**: seeded random search over many assignments, keeping the one with exact class counts and the most balanced Sample Category mix.
- **Honest failure handling**: lower-resolution fallbacks are limited to Wikimedia's official standard thumbnails, only when good enough, and always labelled; no bot-protection bypass, no guessing.
- `extract_urls.py` is an early stub (it only lists sheet names); `prepare_dataset.py` replaces it.

---

# After annotation (Label Studio)

| Script | Purpose |
|---|---|
| `import_labels.py` | Brings the Label Studio YOLO export into `dataset/labels/{train,val}` |
| `validate_dataset.py` | **Main deliverable**: audits the finished YOLO dataset |
| `analyze_attributes.py` | Reads Object Quality / Pose from the Label Studio JSON export |

## 1. Import the labels

```bash
python import_labels.py ~/Downloads/project-2-at-....zip            # first time
python import_labels.py ~/Downloads/project-2-at-....zip --overwrite  # after corrections
```

Label Studio 1.13 treats the per-box attributes as extra classes in its YOLO export
(`gas_cylinder` became class 9). The script maps the class **by name** to 0, checks every line,
checks positives have boxes and negatives have none, and writes **nothing** if any check fails.

## 2. Validate the dataset

```bash
python validate_dataset.py --report-txt metadata/validation_report.txt --report metadata/validation_report.json
```

```bash
python validate_dataset.py --demo --report-txt metadata/validation_report_demo.txt
```

`--demo` validates a temporary copy with one extremely tiny box, one duplicate box, one corrupt
image and one image with an EXIF rotation tag planted, so the flags are visible in the report. Images are hard-linked, every other file is
copied, and planted changes replace files instead of editing them: the real dataset is never modified
(verified with checksums of every file before and after).

The report has three parts: **SUMMARY** (total images, total boxes, positive vs. negative images,
train/val table with share, positives, negatives and boxes per split), **POTENTIAL ISSUES** (one count
per issue type; the three named in the brief first), and the detailed **ERRORS / WARNINGS** lists.
Example outputs: `metadata/validation_report.txt` (real dataset) and `metadata/validation_report_demo.txt`.

Errors (exit code 1): image/label pairs missing, corrupt images, malformed lines, unknown class id,
values outside [0, 1], non-positive width/height, boxes outside the image, same image in train and val.
Warnings: tiny boxes (`--min-box-px`, default 20), identical or near-identical boxes (`--dup-iou`, default 0.9),
boxes covering ≥ 95 % of the image.
Summary: total images, total boxes, positive vs. negative images, train/val breakdown,
boxes per image, COCO size buckets, boxes touching the border.

Tested on a deliberately broken copy of the dataset (13 injected faults): all were reported.

## 3. Attribute analysis

```bash
python analyze_attributes.py metadata/labelstudio_export.json
```

Writes `metadata/box_attributes.csv` and prints the Object Quality / LQ cause / Pose distribution,
plus consistency checks (LQ needs a cause, Truncation ↔ box touches the border, no rotated boxes).

**EXIF rotation flag:** a JPEG can carry an orientation tag (2–8) telling viewers to rotate or flip it. Browsers
(Label Studio) and OpenCV apply it, plain pixel readers do not, so boxes can end up rotated or shifted in one tool
but not another. The validator warns about such images. Tag 1 (normal) and the invalid value 0 are ignored.
In this dataset: 13 images tag 1, 15 without tag, 2 with the invalid value 0 (no rotation) -> 0 flags.

---

# Dataset variants from the attributes

```bash
python make_variant.py            # builds all 6 variants into dataset_variants/ and validates each
python make_variant.py --only only_hq
```

Needs `metadata/box_attributes.csv` (`python analyze_attributes.py metadata/labelstudio_export.json`).
Report: `metadata/variants_report.csv`. The original dataset is never modified (checked with checksums).

| Variant | Train images (pos/neg) | Boxes (HQ/LQ) | Question it answers |
|---|---|---|---|
| baseline | 24 (20/4) | 59 (40/19) | reference |
| only_hq | 17 (13/4) | 25 (25/0) | does clean-only beat everything? |
| random_same_size | 17 (13/4) | 40 (31/9) | control: is a difference quality or just less data? |
| no_truncation | 18 (14/4) | 29 (27/2) | do cut-off cylinders help or hurt? |
| no_negatives | 20 (20/0) | 59 (40/19) | do hard negatives reduce false alarms? |
| upright_only | 13 (9/4) | 20 (16/4) | does an upright-only model miss lying / end-view cylinders? |

Rules: selection is per **image**, never per box (dropping single boxes would turn real cylinders into
unlabeled background); the validation split is identical in every variant (6 images, 13 boxes); the script
stops if the attribute CSV and the YOLO label files disagree about the number of boxes; it only rebuilds
folders it created itself (marker file); `random_same_size` is seeded (42) and reproducible.
`dataset_variants/` is a working folder: do **not** put it into the submission (hard links would be
stored as full copies and exceed the size limit).

