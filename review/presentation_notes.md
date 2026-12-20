# Presentation Notes

Points collected during the project, to be used in the slides and Q&A.

---

## Edge case: class ID shift in the Label Studio YOLO export

**Slide section:** Edge cases / Lessons learned

### What happened
- Before labeling all 30 images, one image (IMG_001) was labeled and exported as a test.
- The exported `classes.txt` contained 10 classes instead of 1:
  `End view, HQ, LQ, Lying, Occlusion, Tilted, Truncation, Unknown, Upright, gas_cylinder`
- The label file used class `9` for `gas_cylinder`:
  `9 0.7436 0.7070 0.3759 0.3341`
- Expected: one class, `0 = gas_cylinder` (as in `dataset.yaml`).

### Root cause
- Label Studio 1.13's YOLO exporter collects every option name in the labeling interface,
  including the per-box attributes (Object Quality, Pose), sorts them alphabetically and
  treats them as classes. `gas_cylinder` ended up last → ID 9.
- YOLO labels can only store `class x_center y_center width height`; attributes have no place there.

### Options considered
| Option | Why not chosen |
|---|---|
| Remove attributes from the interface | Loses Object Quality / Pose information |
| Rename the label (e.g. `0_gas_cylinder`) | Hack; class name no longer matches guideline and `dataset.yaml` |
| Upgrade Label Studio | Needs Python 3.10+; fix not verified |
| **Post-export conversion script** | **Chosen**: no information lost, verifiable |

### Fix
- A small conversion step between export and training data:
  - maps classes **by name** (`gas_cylinder` → 0), not by position,
  - stops with an error if an unexpected class appears,
  - writes `classes.txt` with only `gas_cylinder`,
  - places labels into `labels/train` / `labels/val` next to their images,
  - creates empty label files for the 5 negative images.
- Attributes stay available in the Label Studio JSON export for analysis.
- `validate_dataset.py` additionally fails on any class ID other than 0.

### Talking point
> "I tested the full pipeline with a single image before labeling everything. The test showed
> that Label Studio treated per-box attributes as classes and shifted `gas_cylinder` to ID 9.
> Instead of hacking the tool, I added a conversion step that maps classes by name and fails
> loudly on anything unexpected, and the validation script checks class IDs as well."

### Lesson learned
- Test the end-to-end export with one sample before bulk annotation.
- Never trust class IDs by position; map by name and validate.

---

## Validation: flags, thresholds and the demo

- Brief's example flags (tiny box, duplicate box coordinates, corrupt image) are implemented;
  `python validate_dataset.py --demo` shows them on a temporary copy (real dataset untouched,
  verified with checksums of every file before and after).
- Planned extra flags, chosen because they fit THIS dataset: double-drawn box (IoU ≥ 0.6 or ≥ 85 %
  containment), positive without boxes / negative with boxes (cross-check with Excel), EXIF rotation.
- Not added, on purpose: extreme aspect ratio (lying cylinders are ~5:1), near-duplicate images
  (already in prepare_dataset.py), low resolution (smallest image 640×480), too many boxes (max 8).
- Threshold evidence: in the real labels, 32 box pairs touch; max IoU 0.19 (img_012), max
  containment 0.40 (img_014). So 0.6 / 0.85 flag double-drawn boxes without hitting real neighbours.
- Corrupt images are a pipeline problem, not an annotator mistake (download, copy, export, resize,
  zip). Every file-moving step checks files; validation runs again on the final submission package.
- Talking point: "Zero errors could also mean the script finds nothing, so I built a demo mode that
  plants issues in a temporary copy and shows they are all flagged."
- Own lesson: the first demo version hard-linked label files and wrote planted errors into two real
  label files; caught by a checksum/line-count check, restored from the Label Studio export, fixed
  (only images are linked, changed files are replaced, not edited).

---

## Process idea: require an image-level Positive/Negative answer before submit

- Risk: an annotator can press Submit on a positive image without drawing anything; that looks
  exactly like a true negative (empty label file).
- Prevention (tool): a required image-level choice "Positive / Negative" in Label Studio blocks
  submit until answered (as in Delivery Hero's internal labeling tool, where a task could not be
  skipped without a label).
- Detection (script): cross-check the annotator's answer, the box count and the Excel sample type;
  any disagreement is flagged.
- Talking point: "Prevention in the tool, detection in the script: an empty label file must be a
  decision, not an accident."

---

## Edge case: IMG_020 – excavated cylinders in a landfill

**Slide section:** Edge cases encountered
**Image:** `img_020.jpg` (train) – PICRYL, "compressed gas cylinders, operable unit 1 landfill area"
**Labels:** 8 boxes, all kept as `gas_cylinder`

### Why it is an edge case
- Several cylinder-shaped objects are half-buried, rusty and covered with soil.
- Some show typical cylinder features (neck / valve stub, domed end) → clearly gas cylinders.
- Others show open, hollow ends with no visible valve or dome → could also be read as
  pipes or cut cylinder shells (guideline: "do not annotate unidentifiable cylinder fragments").

### Decision
- All 8 objects were annotated as `gas_cylinder`, because the source explicitly describes
  them as compressed gas cylinders excavated from a landfill, and in the real Wasteer use case
  damaged / cut / dirty cylinders are exactly the hazard to detect.
- Most boxes: Object Quality = LQ (Occlusion: buried in soil; Truncation where cut by the frame),
  Pose = Lying or End view.

### Risk and trade-off
- If some objects are actually pipes, the model may learn to fire on open-ended pipes
  (false positives on scrap metal).
- Counter-balance: hard negatives in the dataset include stacked pipes (IMG_026) and an
  oil drum / scrap metal (IMG_028).

### Talking point
> "IMG_020 is my most ambiguous image. The source calls them compressed gas cylinders, but some
> objects have no visible valve or dome. I kept them because damaged cylinders in waste are the
> real hazard, logged the image as an edge case, and balanced it with pipe and drum hard
> negatives. With more time I would ask a domain expert or the source owner to confirm."

---

## Final re-annotation with the required Positive/Negative question (2026-12-20)

- Label Studio interface gained a REQUIRED image-level question (`sample_type`: Positive / Negative)
  before the boxes; config saved in `labelstudio/labeling_config.xml`.
- All 30 tasks were answered again; existing boxes and attributes were kept.
- Check (`analyze_attributes.py` -> `metadata/image_level_check.csv`): annotator answer vs. number of
  boxes vs. Excel sample type -> 30/30 consistent, 0 issues.
- YOLO export now lists 12 "classes" (attributes + Positive/Negative + gas_cylinder), gas_cylinder = 11.
  `import_labels.py` maps by name, so labels are still written as class 0. Good example for the slide
  "never trust class IDs by position" (it was 9 before, 11 now).
- Safety proof: new YOLO export compared to the previous one box by box -> 30/30 files identical,
  72 boxes in both; validate_dataset.py PASSED (0 errors, 0 warnings).

---

## EXIF rotation flag (added to validate_dataset.py)

- Why: browsers and OpenCV apply the EXIF orientation tag, plain pixel readers do not. A photo taken with a
  phone can look upright in the annotation tool but be stored rotated, so boxes shift in training.
- Rule: warn for orientation values 2-8. Value 1 is normal.
- Own correction: my first version flagged `orientation 0` on img_019 and img_022. I measured it: Pillow's
  `exif_transpose` leaves size and pixels unchanged, so 0 is not a rotation. Rule narrowed to 2-8; the real
  dataset gives 0 flags (13 images tag 1, 15 without tag, 2 with the invalid value 0).
- Demo: now plants a 4th issue (orientation tag 6 on a temporary copy); the real dataset stays untouched.
- Talking point: "I tested the flag on real data first; it fired on two images, so I checked what the tag
  value meant instead of trusting the alarm. It was a false positive, and I fixed the rule."

---

## Dataset variants built from the attributes (reviewer idea from Onur, 2026-12-20)

- Idea: a script reads the annotation attributes and builds dataset variants (e.g. only HQ). Implemented as
  `make_variant.py`: 6 variants, each validated with validate_dataset.py; report in `metadata/variants_report.csv`.
- Key design decision: filter by IMAGE, not by box. Filtering boxes would leave 22 real cylinders (in 9 images)
  unlabeled, i.e. silently teach the model they are background. 5 images mix HQ and LQ boxes.
- Validation set is identical in all variants, so models trained on different variants are compared fairly.
- The `random_same_size` control matters most: without it, a worse only_hq model could be blamed on quality
  when it is simply trained on less data. (It matches the IMAGE count, not the box count: 40 vs 25 boxes.)
- Honest limits: 24 training images and 13 validation boxes (10 HQ, 3 LQ) are far too few for meaningful
  differences. The variants are experiment-ready infrastructure, not results. Percent targets such as
  "90 % HQ / 10 % LQ" were NOT implemented: the natural ratio is 69/31 and the LQ groups hold 11 boxes each,
  so a percent request would be approximate at best.
- Dropped candidates: `hard_only` (11 train images, too small), `no_occlusion` (same question as no_truncation),
  Onur's `hq_lq_only_occluded` (differs from only_hq by one image, so `no_truncation` is the meaningful version).
- Talking point: "Each variant answers one question, and the random control tells me whether a difference comes
  from quality or from having less data."

