# Wasteer gas cylinder dataset

The repository includes 30 labeled images in YOLO format. You only need to run the preparation and import scripts if you want to rebuild it.

## Set up Python 3.12

Run these commands from the project root on macOS or Linux. The project uses Python 3.12 and was tested with 3.12.16. The old `.venv` contains Python 3.9. Use `.venv312` for this project.

```bash
python3.12 -m venv .venv312
source .venv312/bin/activate
python -m pip install -r requirements.txt
```

If you use uv, you can set up the environment with these commands instead. uv reads the Python version from `.python-version`.

```bash
uv venv .venv312
source .venv312/bin/activate
uv pip install -r requirements.txt
```

In a new terminal, run `source .venv312/bin/activate` again. Check that `python --version` shows Python 3.12.x.

## Prepare the dataset

```bash
python prepare_dataset.py
```

The script reads the workbook, downloads missing originals into `raw_images/` and checks each file before creating the split. Use `--no-download` for an offline check. The workbook stays unchanged.

### Download challenges

| Challenge | How the script handles it | What could improve |
|---|---|---|
| Wikimedia limits original downloads (HTTP 429). | The script honors `Retry-After`, continues with other sources and retries deferred files in up to three rounds within a shared wait budget. It never requests thumbnails. | Save the cooldown time between runs so restarting respects the remaining wait. |
| Unsplash can redirect to a browser check (HTTP 307). | The script follows photo redirects and reports a blocked request. If `UNSPLASH_ACCESS_KEY` is set, it uses the [Unsplash download API](https://unsplash.com/documentation#track-a-photo-download) for the same photo ID. | Verify the API with an authorized key and check that each file matches the recorded original. |
| PICRYL and Pixabay denied automated access (HTTP 403). | The script lists the original page and required filename for manual download. It rejects previews. | Automate only if the provider offers authorized access to the exact original. |

**Quality check.** The `Data_Collection` sheet in `metadata/Wasteer_Data_Collection.xlsx` holds each source URL, the original pixel dimensions (`Original Width` and `Original Height`) and two checksums. `Original SHA256` identifies the original download. `Dataset SHA256` identifies the file used for annotation. Every new download must match the recorded bytes and pass Pillow decoding. Wikimedia files must also match the provider’s SHA-1. Even a re-encoded image with the same dimensions fails the checksum check.

The labeled dataset contains 15 Wikimedia files that differ from the original manifest. The script recognizes these specific existing files by their separate `Dataset SHA256` checksums and reports them as `dataset_copy`. It never downloads them as substitutes. Keep the labeled copies when reproducing the Label Studio export, which checks image identity.

## Folder structure 
```text
GasCylinderStudy/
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
├── raw_images/                           <- downloaded images and manual originals
└── dataset/
    ├── dataset.yaml                      <- YOLO config (class 0 = gas_cylinder)
    ├── images/{train,val}/               <- filled only when everything is OK
    └── labels/{train,val}/               <- YOLO labels, empty files for negatives
```

---

## What the script does

| Step | What happens |
|---|---|
| **A** | Reads sheet `Data_Collection` (or the older name `Eliminated_Data Collection`). Finds the real URL in each *Source page URL* cell (embedded hyperlink, `=HYPERLINK()` formula or plain URL) and writes `image_urls.csv`. Aborts if the sheet does not contain exactly 30 records (25 positive / 5 negative), if IDs or filenames repeat, or if the required Regulator_Pada_Tabung_Gas_LPG page (formerly IMG_039) is missing. |
| **B** | Downloads each missing image to `raw_images/` using the **exact filename from Excel**. Existing files stay in place unless you explicitly request an upgrade. |
| **C** | Anything that failed goes to `manual_downloads.csv` with the reason. The script never stops because of one failed image. |
| **D** | Pillow opens and fully decodes every image: detects corrupt files, records real format and width/height, flags images with a side < 100 px or a wrong extension (e.g. PNG saved as `.jpg`). Nothing is deleted. |
| **E** | SHA-256 finds exact duplicates; dHash (64-bit, distance ≤ 10) finds near-duplicates. Both are reported, with a `cross_split_leakage` column. |
| **F** | If all 30 images are valid, creates a reproducible 80/20 split (seed 42): 20+4 train, 5+1 val. Sample Category is balanced (e.g. High/Mixed/Low quality appear in val proportionally). Duplicate clusters are never split across train and val. |
| **G** | Writes `dataset/dataset.yaml`. Label folders are not touched, no boxes are invented. |

### If a download fails

1. Look for **INCOMPLETE** in the terminal. The script prints each failed ID, filename, reason and source URL. It saves the details in `metadata/manual_downloads.csv` and exits with code 1 if it cannot create the split.
2. For a rate limit, wait until the cooldown expires. For a blocked request, open the listed source page and save the original under the exact filename in `raw_images/`. If a checksum differs, review the source version before replacing anything.
3. Run `python prepare_dataset.py` again. The script reuses verified files and checks manual downloads against the same references.

### Why is the split sometimes "NOT created"?

The summary line `Train / val split` tells the reason: images missing/invalid, exact duplicates, or near-duplicates not yet reviewed. This is intentional – the split is never created from an incomplete dataset. If `dataset/images/` already contains files that do not match the new plan (for example you replaced an image after the split), the script refuses to continue instead of deleting anything; clear `dataset/images/train` and `val` yourself and run again.

---

## Options

| Option | Meaning |
|---|---|
| `--seed 42` | seed of the split (same seed + same images = same split) |
| `--accept-near-duplicates` | confirm that you reviewed `near_duplicates.csv` |
| `--no-download` | do not contact any website, only validate / split what is in `raw_images/` |
| `--upgrade-originals` | Try to replace recognized Wikimedia dataset copies with verified originals. Keep the existing file if the download fails or either dimension would shrink. |
| `--max-wait 1800` | Total seconds for long cooldowns across retry rounds. Use 0 to skip retries. Normal request spacing still applies. |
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

# After annotation (Label Studio)

| Script | Purpose |
|---|---|
| `import_labels.py` | Brings the Label Studio YOLO export into `dataset/labels/{train,val}` |
| `validate_dataset.py` | **Main deliverable**: audits the finished YOLO dataset |
| `analyze_attributes.py` | Reads Object Quality / Pose from the Label Studio JSON export |

## 1. Import the labels

```bash
python import_labels.py export_data/YOLO/latest.zip  # first import into empty label folders
python import_labels.py export_data/YOLO/latest.zip --overwrite  # replace existing labels
```

The supplied YOLO export includes attribute names as classes, so `gas_cylinder` has ID 11.
The importer strips the upload prefix from filenames and preserves coordinate precision. The script maps the class **by name** to 0, checks every line,
checks positives have boxes and negatives have none, and writes **nothing** if any check fails.

## 2. Validate the dataset

Run `python validate_dataset.py` to print the report. To save it as text and JSON, run the following command.

```bash
python validate_dataset.py --report-txt metadata/validation_report.txt --report metadata/validation_report.json
```

The supplied dataset passes with 0 errors and 0 warnings.

| Split | Images | Positive | Negative | Boxes |
|---|---:|---:|---:|---:|
| Train | 24 | 20 | 4 | 59 |
| Validation | 6 | 5 | 1 | 12 |
| Total | 30 | 25 | 5 | 71 |

### Try the validator on a copy with known errors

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

The demo deliberately returns exit code 1. The test suite checks for that exit code and all four planted issues.

## 3. Attribute analysis

```bash
python analyze_attributes.py export_data/JSON/latest.json
```

Use the JSON and YOLO exports from the same annotation session. The older `metadata/labelstudio_export.json` contains 72 boxes. The current labels and `export_data/JSON/latest.json` contain 71.

The script uses the manifest to recover the train or validation split for uploaded images. It maps High Quality to HQ and Low Quality to LQ. All 30 image-level answers agree with the workbook. Two HQ boxes touch the border (`img_002.jpg` and `img_020.jpg`), and another box in `img_020.jpg` has a rotation of 359.6°. Review these in Label Studio. The YOLO validator checks axis-aligned coordinates and cannot see the quality or rotation fields.

The script writes `metadata/box_attributes.csv` and prints the Object Quality / LQ cause / Pose distribution,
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

Needs `metadata/box_attributes.csv` (`python analyze_attributes.py export_data/JSON/latest.json`).
Report: `metadata/variants_report.csv`. The original dataset is never modified (checked with checksums).

| Variant | Train images (pos/neg) | Boxes (HQ/LQ) | Question it answers |
|---|---|---|---|
| baseline | 24 (20/4) | 59 (36/23) | reference |
| only_hq | 14 (10/4) | 16 (16/0) | does clean-only beat everything? |
| random_same_size | 14 (10/4) | 31 (21/10) | control: is a difference quality or just less data? |
| no_truncation | 18 (14/4) | 29 (24/5) | do cut-off cylinders help or hurt? |
| no_negatives | 20 (20/0) | 59 (36/23) | do hard negatives reduce false alarms? |
| upright_only | 13 (9/4) | 23 (13/10) | does an upright-only model miss lying / end-view cylinders? |

Rules: selection is per **image**, never per box (dropping single boxes would turn real cylinders into
unlabeled background); the validation split is identical in every variant (6 images, 12 boxes); the script
stops if the attribute CSV and the YOLO label files disagree about the number of boxes; it only rebuilds
folders it created itself (marker file); `random_same_size` is seeded (42) and reproducible.
`dataset_variants/` is a working folder: do **not** put it into the submission (hard links would be
stored as full copies and exceed the size limit).

## Running automated tests

```bash
python -m unittest discover -s tests -v
```

The tests run offline. The pipeline tests require the supplied images and labels in their original folders. To test just the downloader with simulated responses, even with empty image folders, run `python -m unittest discover -s tests -p test_downloads.py -v`.

The pipeline tests check the supplied dataset, verify that the validator catches planted faults and invalid labels, and rebuild the dataset from the workbook, local images and Label Studio exports in a temporary directory. The rebuild compares the labels and reports with the checked-in files and validates all six variants.
