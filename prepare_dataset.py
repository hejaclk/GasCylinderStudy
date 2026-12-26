#!/usr/bin/env python3
"""
prepare_dataset.py - Wasteer gas-cylinder dataset preparation (one command).

    python prepare_dataset.py

Steps (each one is a clearly separated function below):
    A  read the Excel sheet and extract the real source URLs  -> metadata/image_urls.csv
    B  download the images into raw_images/ (exact Excel filenames)
    C  collect everything that failed                         -> metadata/manual_downloads.csv
    D  integrity check with Pillow (opens? format? size?)
    E  duplicate detection (SHA-256 exact, dHash near)
    F  reproducible 80/20 train/val split (only if everything is OK)
    G  dataset/dataset.yaml for YOLO (label folders stay empty)

The script is safe to re-run: valid images that already exist are reused and
never overwritten or re-downloaded. Images you download by hand are validated
the same way as automatic downloads.
"""

import argparse
import csv
import hashlib
import json
import os
import random
import re
import shutil
import sys
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

import requests
from openpyxl import load_workbook
from PIL import Image, ImageOps

# --------------------------------------------------------------------------
# Settings (everything you may want to change is here)
# --------------------------------------------------------------------------
EXCEL_RELATIVE_PATH = "metadata/Wasteer_Data_Collection.xlsx"
SHEET_NAMES = ["Data_Collection", "Eliminated_Data Collection"]  # first one found is used

EXPECTED_TOTAL = 30
EXPECTED_POSITIVE = 25
EXPECTED_NEGATIVE = 5
# Image IDs were renumbered (IMG_001..IMG_030), so the old IMG_039 / IMG_065 rules are checked by source page instead:
MUST_INCLUDE_URL_PARTS = ["Regulator_Pada_Tabung_Gas_LPG_Di_Negara_Indonesia_2"]  # formerly IMG_039, must stay

CLASS_NAME = "gas_cylinder"
VAL_FRACTION = 0.2
DEFAULT_SEED = 42
SPLIT_TRIES = 2000  # random assignments tried; the best balanced one is kept

MIN_SIDE_PIXELS = 100  # smaller width or height -> flagged (not deleted)
NEAR_DUPLICATE_MAX_DISTANCE = 10  # dHash Hamming distance (0-64) for "near duplicate"

MAX_RETRIES = 3  # extra attempts for temporary errors (timeout, 429, 5xx)
BACKOFF_SECONDS = 5  # wait before retry 1; doubles each retry (5, 10, 20)
CONNECT_TIMEOUT = 15
READ_TIMEOUT = 60
WIKIMEDIA_SECONDS_BETWEEN_REQUESTS = 2.0
DEFAULT_SECONDS_BETWEEN_REQUESTS = 1.0
ORIGINAL_MAX_WAIT_SECONDS = 30  # first pass: do not idle when a site asks for a long wait
FINAL_MAX_WAIT_SECONDS = 1800  # total budget for long cooldowns shared by deferred files

RETRYABLE_STATUS = {429, 500, 502, 503, 504}
USER_AGENT = "WasteerDatasetPrep/1.0 (image dataset preparation case study)"  # --contact adds contact info

# file extension -> image formats Pillow may report for it
EXTENSION_FORMATS = {
    ".jpg": {"JPEG", "MPO"},
    ".jpeg": {"JPEG", "MPO"},
    ".png": {"PNG"},
    ".webp": {"WEBP"},
    ".bmp": {"BMP"},
}

HYPERLINK_RE = re.compile(
    r'^=\s*HYPERLINK\(\s*"([^"]*)"\s*(?:[,;]\s*"((?:[^"]|"")*)")?', re.IGNORECASE
)
URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)


# --------------------------------------------------------------------------
# Small data containers
# --------------------------------------------------------------------------
@dataclass
class Record:
    """One row of the final Excel sheet."""

    image_id: str
    filename: str
    source_url: str
    url_origin: str  # embedded_hyperlink | hyperlink_formula | plain_url
    author: str
    license_name: str
    license_url: str
    sample_type: str  # "Positive" | "Negative"
    sample_category: str
    scene: str
    original_width: int
    original_height: int
    original_sha256: str
    dataset_sha256: str
    provider: str  # wikimedia | unsplash | pixabay | picryl | unknown


@dataclass
class Resolved:
    """Result of turning a source *page* URL into an actual image URL."""

    image_url: str
    sha1: str = ""  # only Wikimedia provides this; used to prove file integrity


class FetchError(Exception):
    def __init__(self, reason, attempts=1, status=None, retry_after=None):
        super().__init__(reason)
        self.reason = reason
        self.attempts = attempts
        self.status = status
        self.retry_after = retry_after  # seconds the server asked us to wait (rate limits)


class Paths:
    def __init__(self, root: Path):
        self.root = root
        self.excel = root / EXCEL_RELATIVE_PATH
        self.metadata = root / "metadata"
        self.raw = root / "raw_images"
        self.dataset = root / "dataset"
        self.images = {s: root / "dataset" / "images" / s for s in ("train", "val")}
        self.labels = {s: root / "dataset" / "labels" / s for s in ("train", "val")}

    def create_folders(self):
        for folder in [self.metadata, self.raw, *self.images.values(), *self.labels.values()]:
            folder.mkdir(parents=True, exist_ok=True)


def log(message=""):
    print(message, flush=True)


def now_iso():
    return datetime.now(UTC).isoformat(timespec="seconds")


def write_csv(path: Path, fieldnames, rows):
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, lineterminator="\n", fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def sha256_of(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


# --------------------------------------------------------------------------
# STEP A - read Excel and extract URLs
# --------------------------------------------------------------------------
def normalise(text) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()


def detect_provider(url: str) -> str:
    host = urlparse(url).netloc.lower()
    for provider, domain in [
        ("wikimedia", "wikimedia.org"),
        ("unsplash", "unsplash.com"),
        ("pixabay", "pixabay.com"),
        ("picryl", "picryl.com"),
    ]:
        if host == domain or host.endswith("." + domain):
            return provider
    return "unknown"


def extract_link(cell):
    """Return (url, label, origin) from an embedded hyperlink, a =HYPERLINK() formula or a plain URL."""
    value = cell.value
    text = value.strip() if isinstance(value, str) else ""
    if cell.hyperlink is not None and cell.hyperlink.target:
        label = "" if text.startswith("=") else text
        return cell.hyperlink.target.strip(), label, "embedded_hyperlink"
    match = HYPERLINK_RE.match(text)
    if match:
        return match.group(1).strip(), (match.group(2) or "").replace('""', '"'), "hyperlink_formula"
    match = URL_RE.search(text)
    if match:
        return match.group(0).rstrip(".,;)"), "", "plain_url"
    return "", text, "none"


def read_records(excel_path: Path):
    """Read the final sheet. The Excel file is opened read-only-in-spirit: it is never saved."""
    problems = []
    if not excel_path.exists():
        return [], [f"Excel file not found: {excel_path}"]
    workbook = load_workbook(excel_path)  # formulas are kept (not data_only) so HYPERLINK() is visible
    sheet_name = next((name for name in SHEET_NAMES if name in workbook.sheetnames), None)
    if sheet_name is None:
        return [], [f"None of the sheets {SHEET_NAMES} found. Available sheets: {workbook.sheetnames}"]
    sheet = workbook[sheet_name]

    # find the header row (the sheet has a note row above it)
    header_row, columns = None, {}
    for row in sheet.iter_rows(min_row=1, max_row=15):
        names = {normalise(c.value): c.column - 1 for c in row if c.value is not None}
        if "image id" in names and "filename" in names:
            header_row, columns = row[0].row, names
            break
    if header_row is None:
        return [], ["Header row with 'Image ID' and 'Filename' not found in the first 15 rows."]

    wanted = {
        "image_id": "image id",
        "filename": "filename",
        "source": "source page url",
        "author": "author / creator",
        "license": "license + license url",
        "type": "sample type",
        "category": "sample category",
        "scene": "variety / scene",
        "width": "original width",
        "height": "original height",
        "original_hash": "original sha256",
        "dataset_hash": "dataset sha256",
    }
    missing = [label for label in wanted.values() if label not in columns]
    if missing:
        return [], [f"Missing column(s) in sheet: {missing}. Found: {sorted(columns)}"]
    col = {key: columns[label] for key, label in wanted.items()}

    records = []
    for row in sheet.iter_rows(min_row=header_row + 1):
        image_id = str(row[col["image_id"]].value or "").strip()
        filename = str(row[col["filename"]].value or "").strip()
        if not image_id and not filename:
            continue  # empty row
        where = f"row {row[0].row} ({image_id or '?'})"
        url, _, origin = extract_link(row[col["source"]])
        if not url.lower().startswith(("http://", "https://")):
            problems.append(f"{where}: no valid source URL found")
        if not filename:
            problems.append(f"{where}: Filename is empty")
        sample_type = normalise(row[col["type"]].value)
        if sample_type not in ("positive", "negative"):
            problems.append(f"{where}: Sample type must be Positive or Negative, got '{sample_type}'")
        lic_url, lic_label, _ = extract_link(row[col["license"]])
        width = row[col["width"]].value
        height = row[col["height"]].value
        original_hash = normalise(row[col["original_hash"]].value)
        dataset_hash = normalise(row[col["dataset_hash"]].value)
        if not all(type(value) is int and value > 0 for value in (width, height)):
            problems.append(f"{where}: Original Width and Original Height must be positive integers")
            continue
        if not all(re.fullmatch(r"[0-9a-f]{64}", digest) for digest in (original_hash, dataset_hash)):
            problems.append(f"{where}: Original SHA256 and Dataset SHA256 must each have 64 hex digits")
            continue
        records.append(
            Record(
                image_id=image_id,
                filename=filename,
                source_url=url,
                url_origin=origin,
                author=str(row[col["author"]].value or "").strip(),
                license_name=lic_label,
                license_url=lic_url,
                sample_type=sample_type.capitalize(),
                sample_category=str(row[col["category"]].value or "").strip(),
                scene=str(row[col["scene"]].value or "").strip(),
                provider=detect_provider(url),
                original_width=width,
                original_height=height,
                original_sha256=original_hash,
                dataset_sha256=dataset_hash,
            )
        )
    return records, problems


def validate_records(records):
    """Check that the sheet really contains the 30 expected records."""
    problems = []
    ids = [r.image_id for r in records]
    if len(records) != EXPECTED_TOTAL:
        problems.append(f"Expected {EXPECTED_TOTAL} records, found {len(records)}")
    for label, values in (("Image ID", ids), ("Filename", [r.filename for r in records])):
        seen = defaultdict(list)
        for value in values:
            seen[value.lower()].append(value)  # lower(): macOS filesystems ignore case
        for same in seen.values():
            if len(same) > 1:
                problems.append(f"Duplicate {label} (case-insensitive): {same}")
    positives = sum(r.sample_type == "Positive" for r in records)
    negatives = sum(r.sample_type == "Negative" for r in records)
    if (positives, negatives) != (EXPECTED_POSITIVE, EXPECTED_NEGATIVE):
        problems.append(
            f"Expected {EXPECTED_POSITIVE} positive / {EXPECTED_NEGATIVE} negative, "
            f"found {positives} / {negatives}"
        )
    for part in MUST_INCLUDE_URL_PARTS:
        if not any(part in r.source_url for r in records):
            problems.append(f"required source page '{part}' is missing from the sheet")
    return problems


def step_a_extract_urls(paths: Paths):
    records, problems = read_records(paths.excel)
    if not problems:
        problems = validate_records(records)
    if problems:
        log("STEP A FAILED - the Excel file does not look as expected:")
        for problem in problems:
            log(f"  - {problem}")
        sys.exit(1)
    write_csv(
        paths.metadata / "image_urls.csv",
        ["image_id", "filename", "source_url", "url_origin", "provider", "author",
         "license_name", "license_url", "sample_type", "sample_category", "scene"],
        [r.__dict__ for r in records],
    )
    origins = defaultdict(int)
    for r in records:
        origins[r.url_origin] += 1
    log(f"STEP A  {len(records)} records read -> metadata/image_urls.csv")
    log(f"        URL origins: {dict(origins)}")
    return records


# --------------------------------------------------------------------------
# STEP B - HTTP helper with retries / rate-limit handling
# --------------------------------------------------------------------------
def throttle_key(url: str) -> str:
    """Track rate limits separately for each host."""
    return urlparse(url).netloc.lower()


def request_interval(key: str) -> float:
    return WIKIMEDIA_SECONDS_BETWEEN_REQUESTS if key.endswith("wikimedia.org") else DEFAULT_SECONDS_BETWEEN_REQUESTS


def parse_retry_after(value):
    """Retry-After is either seconds or an HTTP date. Returns seconds or None."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        return max(0.0, (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds())
    except (TypeError, ValueError):
        return None


class Fetcher:
    """requests wrapper: polite delays, limited retries, honours Retry-After."""

    def __init__(self, max_retries=MAX_RETRIES, user_agent=USER_AGENT, max_wait=ORIGINAL_MAX_WAIT_SECONDS):
        self.max_wait = max_wait
        self.max_retries = max_retries
        self.session = requests.Session()
        self.session.headers["User-Agent"] = user_agent
        self.next_allowed = defaultdict(float)  # per site: earliest next request time
        self.blocked = {}  # per site: (until, reason) after a very long Retry-After

    def get(self, url, params=None, allow_redirects=True, headers=None):
        """Return (response, attempts). Raises FetchError with a readable reason.
        The same wait limit applies to page requests and image downloads."""
        max_wait = self.max_wait
        key = throttle_key(url)
        interval = request_interval(key)
        for attempt in range(1, self.max_retries + 2):
            now = time.monotonic()
            if key in self.blocked and now < self.blocked[key][0]:
                remaining = self.blocked[key][0] - now
                if remaining > max_wait:
                    raise FetchError(f"skipped, site is rate limiting us: {self.blocked[key][1]}",
                                     attempt - 1, 429, retry_after=remaining)
                log(f"        rate limit active on {key}: waiting {remaining:.0f}s")
                time.sleep(remaining)
            wait_for = self.next_allowed[key] - time.monotonic()
            if wait_for > 0:
                time.sleep(wait_for)
            status = None
            retry_after = None
            try:
                response = self.session.get(
                    url, params=params, allow_redirects=allow_redirects, headers=headers,
                    timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
                )
            except requests.Timeout:
                reason = "timeout"
            except (requests.ConnectionError, requests.exceptions.ChunkedEncodingError) as exc:
                reason = f"network error: {type(exc).__name__}"
            except requests.RequestException as exc:  # invalid URL etc. - not worth retrying
                raise FetchError(f"request failed: {exc}", attempt)
            else:
                self.next_allowed[key] = time.monotonic() + interval
                status = response.status_code
                if status < 400:
                    return response, attempt
                if status not in RETRYABLE_STATUS:  # 403, 404, ... are permanent
                    raise FetchError(f"HTTP {status}", attempt, status)
                reason = f"HTTP {status}"
                retry_after = parse_retry_after(response.headers.get("Retry-After"))

            wait = retry_after if retry_after is not None else BACKOFF_SECONDS * 2 ** (attempt - 1)
            if wait > max_wait and status == 429:
                message = f"{reason}, server asked to wait {wait:.0f}s (limit {max_wait:.0f}s)"
                self.blocked[key] = (time.monotonic() + wait, message)
                raise FetchError(message, attempt, status, retry_after=wait)
            if attempt > self.max_retries or wait > max_wait:
                raise FetchError(f"{reason} (gave up after {attempt} attempts)", attempt, status)
            log(f"        {reason} - waiting {wait:.0f}s before retry {attempt}/{self.max_retries}")
            self.next_allowed[key] = max(self.next_allowed[key], time.monotonic() + wait)
        raise FetchError("unexpected retry loop exit")  # pragma: no cover


# --------------------------------------------------------------------------
# STEP B - turn a source PAGE url into the real image url (one function per site)
# --------------------------------------------------------------------------
def wikimedia_api(fetcher: Fetcher, title: str):
    """Query the official Commons API; returns the imageinfo dict of one file."""
    params = {"action": "query", "titles": title, "prop": "imageinfo", "iiprop": "url|size|mime|sha1",
              "redirects": 1, "format": "json"}
    response, _ = fetcher.get("https://commons.wikimedia.org/w/api.php", params=params)
    try:
        page = next(iter(response.json()["query"]["pages"].values()))
    except (ValueError, KeyError, TypeError, AttributeError, StopIteration):
        raise FetchError("unexpected answer from the Wikimedia API")
    if not isinstance(page, dict) or not page.get("imageinfo") or "missing" in page:
        raise FetchError("file does not exist on Wikimedia Commons (deleted or renamed)", status=404)
    entries = page["imageinfo"]
    if not isinstance(entries, list) or not isinstance(entries[0], dict):
        raise FetchError("unexpected image details from the Wikimedia API")
    return entries[0]


def resolve_wikimedia(fetcher: Fetcher, page_url: str) -> Resolved:
    path = urlparse(page_url).path
    title = unquote(path.split("/wiki/", 1)[1]) if "/wiki/" in path else ""
    if not title.lower().startswith("file:"):
        raise FetchError("not a Wikimedia Commons 'File:' page URL")
    info = wikimedia_api(fetcher, title)
    if not info.get("sha1") or not info.get("url"):
        raise FetchError("Wikimedia did not provide a verifiable original")
    return Resolved(info["url"], sha1=info["sha1"])


def resolve_unsplash(fetcher: Fetcher, page_url: str) -> Resolved:
    """Use Unsplash's official download endpoint; it redirects to the full-size file."""
    slug = urlparse(page_url).path.rstrip("/").split("/")[-1]
    photo_id = slug[-11:]  # Unsplash photo ids are always 11 characters
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", photo_id):
        raise FetchError("could not read the Unsplash photo id from the URL")
    access_key = os.environ.get("UNSPLASH_ACCESS_KEY")
    if access_key:
        response, _ = fetcher.get(
            f"https://api.unsplash.com/photos/{photo_id}/download",
            headers={"Authorization": f"Client-ID {access_key}"}, allow_redirects=False,
        )
        try:
            location = response.json()["url"]
            target = urlparse(location)
        except (ValueError, KeyError, TypeError, AttributeError):
            raise FetchError("Unsplash API did not return a download URL")
        if target.scheme != "https" or target.hostname not in {"images.unsplash.com", "image.unsplash.com"}:
            raise FetchError("Unexpected Unsplash API download host")
        return Resolved(location)

    url = f"https://unsplash.com/photos/{photo_id}/download?force=true"
    for _ in range(4):
        response, _ = fetcher.get(url, allow_redirects=False)
        location = urljoin(url, response.headers.get("Location", ""))
        target = urlparse(location)
        if response.is_redirect and target.scheme == "https":
            if target.hostname == "images.unsplash.com":
                return Resolved(location)
            if target.hostname == "unsplash.com" and target.path.startswith("/photos/"):
                url = location
                continue
        raise FetchError(f"Unsplash HTTP {response.status_code}: no original image redirect "
                         "(browser verification may be required)")
    raise FetchError("Unsplash redirect limit reached")


def resolve_manual_only(label):
    """Report source access errors without substituting previews."""

    def resolver(fetcher: Fetcher, page_url: str) -> Resolved:
        try:
            fetcher.get(page_url)
        except FetchError as exc:
            raise FetchError(
                f"{label} page not accessible for scripts ({exc.reason}) - download manually",
                exc.attempts, exc.status,
            )
        raise FetchError(
            f"{label} page is reachable, but the original-resolution file cannot be resolved "
            "automatically (previews are not accepted) - download manually"
        )

    return resolver


RESOLVERS = {
    "wikimedia": resolve_wikimedia,
    "unsplash": resolve_unsplash,
    "pixabay": resolve_manual_only("Pixabay"),
    "picryl": resolve_manual_only("PICRYL"),
}


# --------------------------------------------------------------------------
# STEP D (functions first, because B uses them) - image integrity
# --------------------------------------------------------------------------
def dhash(image: Image.Image) -> str:
    """64-bit difference hash as 16 hex chars: similar pictures give similar hashes."""
    try:
        image = ImageOps.exif_transpose(image)
    except Exception:
        pass
    pixels = image.convert("L").resize((9, 8), Image.Resampling.LANCZOS).tobytes()
    bits = 0
    for row in range(8):
        for column in range(8):
            bits = (bits << 1) | (pixels[row * 9 + column] > pixels[row * 9 + column + 1])
    return f"{bits:016x}"


def hamming(hash_a: str, hash_b: str) -> int:
    return (int(hash_a, 16) ^ int(hash_b, 16)).bit_count()


def inspect_image(path: Path) -> dict:
    """Open the file with Pillow. Never deletes or changes it."""
    info = {"ok": False, "format": "", "width": 0, "height": 0, "dhash": "", "error": ""}
    try:
        with Image.open(path) as image:
            info["format"] = image.format or ""
            info["width"], info["height"] = image.size
            image.verify()  # detects many forms of corruption
        with Image.open(path) as image:
            image.load()  # fully decodes pixels -> detects truncated files
            info["dhash"] = dhash(image)
        info["ok"] = True
    except Exception as exc:  # noqa: BLE001 - any failure means "not a usable image"
        info["error"] = f"{type(exc).__name__}: {exc}".replace(str(path), path.name)
    return info


# --------------------------------------------------------------------------
# STEP B - acquire every image
# --------------------------------------------------------------------------
def find_existing(raw_dir: Path, filename: str):
    """Return ('exact', None) | ('name_mismatch', other_name) | ('absent', None).
    Exact-case matching on purpose: macOS is case-insensitive and would hide wrong names."""
    names = [p.name for p in raw_dir.iterdir() if p.is_file() and not p.name.startswith(".")]
    if filename in names:
        return "exact", None
    stem = Path(filename).stem.lower()
    for name in names:
        if Path(name).stem.lower() == stem:
            return "name_mismatch", name
    return "absent", None


def fetch_image_bytes(fetcher: Fetcher, resolved: Resolved):
    """GET the image url and make sure we really received an image. Returns (bytes, attempts)."""
    response, attempts = fetcher.get(resolved.image_url, allow_redirects=False)
    if response.status_code != 200:
        raise FetchError(f"Expected original file, received HTTP {response.status_code}", attempts)
    content_type = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
    if not content_type.startswith("image/"):
        raise FetchError(f"response is not an image (Content-Type: {content_type or 'missing'})", attempts)
    data = response.content
    if resolved.sha1 and hashlib.sha1(data).hexdigest() != resolved.sha1:
        raise FetchError("downloaded bytes do not match the sha1 published by Wikimedia", attempts)
    return data, attempts


def download_one(fetcher: Fetcher, record: Record, raw_dir: Path) -> dict:
    """Save only a byte-for-byte match for the original from the recorded source."""
    result = {"status": "failed", "resolved_image_url": "", "attempts": 0, "bytes": 0, "error": "",
              "quality_tier": "", "original_size": "", "deferred": False}
    temp_path = raw_dir / (record.filename + ".part")
    try:
        resolver = RESOLVERS.get(record.provider)
        if resolver is None:
            raise FetchError(f"unsupported source website: {urlparse(record.source_url).netloc}")
        # Avoid repeating the Commons metadata request while its file host is blocked.
        if record.provider == "wikimedia" and "upload.wikimedia.org" in fetcher.blocked:
            until, reason = fetcher.blocked["upload.wikimedia.org"]
            remaining = until - time.monotonic()
            if remaining > 0:
                raise FetchError(f"Wikimedia cooldown active: {reason}", 0, 429, retry_after=remaining)
        resolved = resolver(fetcher, record.source_url)
        result["original_size"] = f"{record.original_width}x{record.original_height}"
        data, attempts = fetch_image_bytes(fetcher, resolved)
        result["resolved_image_url"] = resolved.image_url.split("?", 1)[0]
        if hashlib.sha256(data).hexdigest() != record.original_sha256:
            raise FetchError("SHA-256 differs from the recorded original. File rejected.", attempts)
        result["attempts"] = attempts

        temp_path.write_bytes(data)
        check = inspect_image(temp_path)
        if not check["ok"]:
            raise FetchError(f"downloaded file is not a valid image ({check['error']})", attempts)
        if (check["width"], check["height"]) != (record.original_width, record.original_height):
            raise FetchError("Image dimensions differ from the workbook", attempts)
        destination = raw_dir / record.filename
        if destination.exists():
            with Image.open(destination) as existing:
                if check["width"] < existing.width or check["height"] < existing.height:
                    raise FetchError("Original has smaller dimensions. Existing file preserved.", attempts)
        temp_path.replace(destination)
        result.update(status="downloaded", quality_tier="original", bytes=len(data), deferred=False)
    except FetchError as exc:
        result["deferred"] = exc.status == 429 and exc.retry_after is not None
        result.update(error=exc.reason, attempts=max(result["attempts"], exc.attempts))
    finally:
        if temp_path.exists():
            temp_path.unlink()  # our own temporary file, never a user image
    return result


def step_b_acquire(paths: Paths, records, download_enabled: bool, user_agent=USER_AGENT,
                   final_max_wait=FINAL_MAX_WAIT_SECONDS, upgrade_originals=False):
    fetcher = Fetcher(user_agent=user_agent, max_wait=min(ORIGINAL_MAX_WAIT_SECONDS, final_max_wait))
    report = []
    deferred = []  # rows that only failed because the ORIGINAL file is rate limited
    log(f"STEP B  acquiring {len(records)} images into raw_images/")

    def acquire(record, row, upgrading):
        result = download_one(fetcher, record, paths.raw)
        retry = result.pop("deferred")
        result["attempts"] += row["attempts"]
        row.update(result)
        if upgrading and row["status"] == "downloaded":
            row["status"] = "upgraded_to_original"
        return retry

    def show(index, record, row):
        tier = f" [{row['quality_tier']}]" if row.get("quality_tier") and row["quality_tier"] != "original" else ""
        suffix = f" - {row['error']}" if row["error"] else ""
        log(f"  [{index:2d}/{len(records)}] {record.image_id} {record.filename:<12} {row['status']}{tier}{suffix}")

    for index, record in enumerate(records, start=1):
        row = {
            "image_id": record.image_id, "filename": record.filename, "provider": record.provider,
            "source_url": record.source_url, "resolved_image_url": "", "status": "",
            "quality_tier": "", "original_size": "", "attempts": 0, "bytes": 0, "error": "",
            "timestamp": now_iso(),
        }
        state, other_name = find_existing(paths.raw, record.filename)
        if state == "exact":
            path = paths.raw / record.filename
            digest = sha256_of(path)
            row["original_size"] = f"{record.original_width}x{record.original_height}"
            if digest == record.original_sha256:
                with Image.open(path) as image:
                    if image.size != (record.original_width, record.original_height):
                        row.update(status="failed", error="Image dimensions differ from the workbook")
                    else:
                        row.update(status="already_present", bytes=path.stat().st_size, quality_tier="original")
            elif digest == record.dataset_sha256:
                if upgrade_originals and download_enabled and record.provider == "wikimedia":
                    if acquire(record, row, True):
                        deferred.append((index, record, row, True))
                else:
                    row.update(status="already_present", bytes=path.stat().st_size, quality_tier="dataset_copy")
            else:
                row.update(status="failed", error="Existing file does not match the recorded original "
                           "or labeled dataset. Move it aside and retry.")
        elif state == "name_mismatch":
            row["status"] = "name_mismatch"
            row["error"] = (f"found '{other_name}' but Excel requires '{record.filename}' - "
                            "rename the file (not downloading again to avoid overwriting it)")
        elif not download_enabled:
            row.update(status="missing", error="download skipped (--no-download)")
        elif acquire(record, row, False):
            deferred.append((index, record, row, False))
        row["timestamp"] = now_iso()
        show(index, record, row)
        report.append(row)

    # A provider may allow only part of the batch before imposing another cooldown.
    budget = final_max_wait
    for _ in range(MAX_RETRIES):
        if not deferred or budget <= 0:
            break
        now = time.monotonic()
        wait = max((until - now for until, _ in fetcher.blocked.values()), default=0)
        if wait > budget:
            log(f"        Cooldown exceeds remaining wait budget ({budget:.0f}s).")
            break
        if wait > 0:
            log(f"        Waiting {wait:.0f}s before retrying {len(deferred)} original(s)")
            time.sleep(wait)
            budget -= wait
        pending, deferred = deferred, []
        for index, record, row, upgrading in pending:
            if acquire(record, row, upgrading):
                deferred.append((index, record, row, upgrading))
            row["timestamp"] = now_iso()
            show(index, record, row)
    return report


# --------------------------------------------------------------------------
# STEP D - integrity check of everything that is present
# --------------------------------------------------------------------------
def step_d_integrity(paths: Paths, records, report):
    checks = {}
    by_filename = {row["filename"]: row for row in report}
    for record in records:
        row = by_filename[record.filename]
        if row["status"] not in ("downloaded", "already_present", "upgraded_to_original"):
            continue
        path = paths.raw / record.filename
        info = inspect_image(path)
        info["sha256"] = sha256_of(path)
        info["size_bytes"] = path.stat().st_size
        notes = []
        if info["ok"]:
            if min(info["width"], info["height"]) < MIN_SIDE_PIXELS:
                notes.append(f"small image ({info['width']}x{info['height']}, minimum side {MIN_SIDE_PIXELS})")
            allowed = EXTENSION_FORMATS.get(path.suffix.lower())
            if allowed is None:
                notes.append(f"unusual file extension '{path.suffix}'")
            elif info["format"] not in allowed:
                notes.append(f"extension {path.suffix} but real format is {info['format']}")
        else:
            notes.append(f"cannot be opened: {info['error']}")
            if row["status"] == "already_present":
                row["status"] = "invalid_existing"
                row["error"] = f"existing file is corrupt/invalid ({info['error']}) - replace it manually"
        info["notes"] = notes
        row["downloaded_size"] = f"{info['width']}x{info['height']}" if info["ok"] else ""
        checks[record.filename] = info
    return checks


# --------------------------------------------------------------------------
# STEP E - duplicates
# --------------------------------------------------------------------------
def step_e_duplicates(records, checks, near_threshold):
    valid = [r for r in records if checks.get(r.filename, {}).get("ok")]
    by_sha = defaultdict(list)
    for r in valid:
        by_sha[checks[r.filename]["sha256"]].append(r)
    exact_groups = [group for group in by_sha.values() if len(group) > 1]

    near_pairs = []
    for i, a in enumerate(valid):
        for b in valid[i + 1:]:
            if checks[a.filename]["sha256"] == checks[b.filename]["sha256"]:
                continue  # already reported as exact duplicate
            distance = hamming(checks[a.filename]["dhash"], checks[b.filename]["dhash"])
            if distance <= near_threshold:
                near_pairs.append((a, b, distance))

    # clusters = images that must stay together in the same split
    parent = {r.filename: r.filename for r in records}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for group in exact_groups:
        for other in group[1:]:
            parent[find(other.filename)] = find(group[0].filename)
    for a, b, _ in near_pairs:
        parent[find(a.filename)] = find(b.filename)
    clusters = defaultdict(list)
    for r in records:
        clusters[find(r.filename)].append(r)
    return exact_groups, near_pairs, list(clusters.values())


# --------------------------------------------------------------------------
# STEP F - reproducible, stratified split
# --------------------------------------------------------------------------
def make_split(records, clusters, seed):
    """Return {filename: 'train'|'val'} or (None, reason).

    Random search with a fixed seed: many random assignments are tried, only those
    with the exact required validation counts are kept, and the one whose Sample
    Category mix is closest to the overall mix wins. Duplicate clusters are never
    separated (no leakage)."""
    by_type = defaultdict(list)
    for r in records:
        by_type[r.sample_type].append(r)
    val_target = {t: int(len(items) * VAL_FRACTION + 0.5) for t, items in by_type.items()}

    units = sorted(clusters, key=lambda cluster: min(r.image_id for r in cluster))
    for cluster in units:
        if len({r.sample_type for r in cluster}) > 1:
            ids = [r.image_id for r in cluster]
            return None, f"duplicate cluster mixes Positive and Negative images: {ids}"

    category_totals = defaultdict(int)
    for r in records:
        category_totals[(r.sample_type, r.sample_category)] += 1

    rng = random.Random(seed)
    best_score, best_val = None, None
    for _ in range(SPLIT_TRIES):
        order = units[:]
        rng.shuffle(order)
        taken = defaultdict(int)
        val_files, val_records = set(), []
        for cluster in order:
            sample_type = cluster[0].sample_type
            if taken[sample_type] + len(cluster) <= val_target[sample_type]:
                taken[sample_type] += len(cluster)
                val_files.update(r.filename for r in cluster)
                val_records.extend(cluster)
        if any(taken[t] != val_target[t] for t in val_target):
            continue
        in_val = defaultdict(int)
        for r in val_records:
            in_val[(r.sample_type, r.sample_category)] += 1
        score = sum(
            abs(in_val[key] - total * val_target[key[0]] / len(by_type[key[0]]))
            for key, total in category_totals.items()
        )
        if best_score is None or score < best_score:
            best_score, best_val = score, val_files
    if best_val is None:
        return None, "could not reach the required validation counts while keeping duplicate clusters together"
    return {r.filename: ("val" if r.filename in best_val else "train") for r in records}, ""


def existing_split_on_disk(paths: Paths):
    mapping = {}
    for split, folder in paths.images.items():
        if folder.exists():
            for p in folder.iterdir():
                if p.is_file() and not p.name.startswith("."):
                    mapping[p.name] = split
    return mapping


def apply_split(paths: Paths, plan):
    """Copy raw images into train/ and val/. Refuses to touch unexpected files."""
    on_disk = existing_split_on_disk(paths)
    conflicts = [f"{name} is in {split}/ but the plan says {plan.get(name, 'not part of the dataset')}"
                 for name, split in on_disk.items() if plan.get(name) != split]
    if conflicts:
        return False, ("dataset/images already contains files that differ from the new plan "
                       "(delete them manually if you want a fresh split): " + "; ".join(conflicts[:5]))
    copied = 0
    for name, split in plan.items():
        source, target = paths.raw / name, paths.images[split] / name
        if target.exists():
            if sha256_of(target) != sha256_of(source):
                return False, f"{target} exists but differs from raw_images/{name}"
            continue
        shutil.copy2(source, target)
        copied += 1
    return True, f"{copied} files copied"


# --------------------------------------------------------------------------
# STEP G - YOLO yaml
# --------------------------------------------------------------------------
def write_dataset_yaml(paths: Paths):
    content = (
        "# Generated by prepare_dataset.py\n"
        "# 'path' is omitted on purpose: Ultralytics then uses the folder of this file.\n"
        "train: images/train\n"
        "val: images/val\n"
        "nc: 1\n"
        "names:\n"
        f"  0: {CLASS_NAME}\n"
    )
    (paths.dataset / "dataset.yaml").write_text(content, encoding="utf-8")


# --------------------------------------------------------------------------
# Reports + summary
# --------------------------------------------------------------------------
def build_manual_list(records, report):
    by_filename = {row["filename"]: row for row in report}
    rows = []
    for r in records:
        row = by_filename[r.filename]
        if row["status"] in ("downloaded", "already_present", "upgraded_to_original"):
            continue
        action = f"Save the original from the listed source as raw_images/{r.filename}."
        if "HTTP 429" in row["error"]:
            action = "Wait for the rate limit to reset, then rerun prepare_dataset.py."
        elif row["status"] == "failed" and "Existing file" in row["error"]:
            action = "Review the existing file before replacing it."
        elif row["status"] == "invalid_existing":
            action = f"Replace the corrupt file raw_images/{r.filename} with a valid download (same filename)."
        elif row["status"] == "name_mismatch":
            action = "Rename the existing file to the exact name from Excel."
        rows.append({
            "image_id": r.image_id, "filename": r.filename, "provider": r.provider,
            "source_url": r.source_url, "resolved_image_url": row["resolved_image_url"],
            "error_reason": row["error"], "action_needed": action,
        })
    return rows


def split_directory_summary(split_map, records):
    summary = {}
    for split in ("train", "val"):
        members = [r for r in records if split_map.get(r.filename) == split]
        summary[split] = {
            "total": len(members),
            "positive": sum(r.sample_type == "Positive" for r in members),
            "negative": sum(r.sample_type == "Negative" for r in members),
        }
    return summary


def main():
    # command-line options
    parser = argparse.ArgumentParser(description="Prepare the Wasteer gas cylinder dataset.")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help="random seed for the split (default 42)")
    parser.add_argument("--accept-near-duplicates", action="store_true",
                        help="use AFTER you reviewed metadata/near_duplicates.csv; allows the split to be created")
    parser.add_argument("--no-download", action="store_true",
                        help="do not contact any website, only validate/split what is in raw_images/")
    parser.add_argument("--near-threshold", type=int, default=NEAR_DUPLICATE_MAX_DISTANCE,
                        help="dHash distance up to which two images count as near-duplicates")
    parser.add_argument("--max-wait", type=int, default=FINAL_MAX_WAIT_SECONDS,
                        help="total seconds for shared cooldowns across up to three retry rounds "
                             "(0 disables retries, default 1800)")
    parser.add_argument("--upgrade-originals", action="store_true",
                        help="replace known labeled Wikimedia copies only with verified originals")
    parser.add_argument("--contact", default="",
                        help="optional contact (e-mail or URL) added to the User-Agent; Wikimedia recommends it")
    parser.add_argument("--project-dir", default=str(Path(__file__).resolve().parent),
                        help="project folder (default: folder of this script)")
    args = parser.parse_args()

    if args.max_wait < 0:
        parser.error("--max-wait must be nonnegative")

    # set up the project folders
    paths = Paths(Path(args.project_dir).resolve())
    paths.create_folders()
    started = now_iso()

    # step A: read the Excel sheet and extract the image URLs
    records = step_a_extract_urls(paths)
    user_agent = f"{USER_AGENT[:-1]}; contact: {args.contact})" if args.contact else USER_AGENT
    # step B: download the images and respect rate limits
    report = step_b_acquire(paths, records, download_enabled=not args.no_download,
                            user_agent=user_agent, final_max_wait=args.max_wait,
                            upgrade_originals=args.upgrade_originals)

    # step D: make sure every image opens and decodes
    log("STEP D  integrity check (Pillow)")
    checks = step_d_integrity(paths, records, report)
    flagged = {name: c["notes"] for name, c in checks.items() if c["notes"]}
    for name, notes in flagged.items():
        log(f"        ! {name}: {'; '.join(notes)}")
    if not flagged:
        log(f"        {len(checks)} available image(s) checked, no integrity problems")

    # step E: find exact and near-duplicate images
    log("STEP E  duplicate detection (SHA-256 + dHash)")
    exact_groups, near_pairs, clusters = step_e_duplicates(records, checks, args.near_threshold)
    log(f"        exact duplicate groups: {len(exact_groups)}, near-duplicate pairs: {len(near_pairs)}")

    # list the images that still need a manual download
    manual_rows = build_manual_list(records, report)
    acquired_ok = [r for r in records if checks.get(r.filename, {}).get("ok")]

    # ---- STEP F: decide whether the split may be created
    blockers = []
    if manual_rows:
        blockers.append(f"{len(manual_rows)} image(s) still missing/invalid (see metadata/manual_downloads.csv)")
    if exact_groups:
        blockers.append("exact duplicates found (metadata/exact_duplicates.csv) - replace one image of each group")
    if near_pairs and not args.accept_near_duplicates:
        blockers.append("near-duplicates need manual review (metadata/near_duplicates.csv); "
                        "afterwards run again with --accept-near-duplicates")
    split_status, split_map = "not created", {}
    if not blockers:
        plan, reason = make_split(records, clusters, args.seed)
        if plan is None:
            blockers.append(reason)
        else:
            done, message = apply_split(paths, plan)
            if done:
                split_status, split_map = f"created ({message})", plan
            else:
                blockers.append(message)
    if blockers:
        split_status = "NOT created: " + " | ".join(blockers)
        split_map = existing_split_on_disk(paths)  # for leakage columns only
    log(f"STEP F  split: {split_status}")

    # step G: write dataset.yaml
    write_dataset_yaml(paths)
    log("STEP G  dataset/dataset.yaml written (label folders untouched)")

    # ---- reports
    dup_group_of, near_of = {}, defaultdict(list)
    exact_rows = []
    for number, group in enumerate(exact_groups, start=1):
        splits = {split_map.get(r.filename, "") for r in group} - {""}
        for r in group:
            dup_group_of[r.filename] = f"EXACT_{number}"
        exact_rows.append({
            "group": f"EXACT_{number}", "sha256": checks[group[0].filename]["sha256"],
            "image_ids": " | ".join(r.image_id for r in group),
            "filenames": " | ".join(r.filename for r in group),
            "splits": " | ".join(split_map.get(r.filename, "not split") for r in group),
            "cross_split_leakage": "YES" if len(splits) > 1 else "no",
        })
    near_rows = []
    for a, b, distance in near_pairs:
        near_of[a.filename].append(b.image_id)
        near_of[b.filename].append(a.image_id)
        split_a, split_b = split_map.get(a.filename, ""), split_map.get(b.filename, "")
        near_rows.append({
            "image_id_a": a.image_id, "filename_a": a.filename, "split_a": split_a or "not split",
            "image_id_b": b.image_id, "filename_b": b.filename, "split_b": split_b or "not split",
            "dhash_distance": distance,
            "cross_split_leakage": "YES" if split_a and split_b and split_a != split_b else "no",
            "review_status": "REVIEW_REQUIRED",
        })
    # write the duplicate and download reports
    write_csv(paths.metadata / "exact_duplicates.csv",
              ["group", "sha256", "image_ids", "filenames", "splits", "cross_split_leakage"], exact_rows)
    write_csv(paths.metadata / "near_duplicates.csv",
              ["image_id_a", "filename_a", "split_a", "image_id_b", "filename_b", "split_b",
               "dhash_distance", "cross_split_leakage", "review_status"], near_rows)
    write_csv(paths.metadata / "download_report.csv",
              ["image_id", "filename", "provider", "source_url", "resolved_image_url", "status",
               "quality_tier", "original_size", "downloaded_size", "attempts", "bytes", "error",
               "timestamp"], report)
    write_csv(paths.metadata / "manual_downloads.csv",
              ["image_id", "filename", "provider", "source_url", "resolved_image_url",
               "error_reason", "action_needed"], manual_rows)

    # manifest: one row per image with source, licence and checks
    status_of = {row["filename"]: row["status"] for row in report}
    tier_of = {row["filename"]: row.get("quality_tier", "") for row in report}
    original_of = {row["filename"]: row.get("original_size", "") for row in report}
    manifest_rows = []
    for r in records:
        c = checks.get(r.filename, {})
        manifest_rows.append({
            "image_id": r.image_id, "filename": r.filename, "sample_type": r.sample_type,
            "sample_category": r.sample_category, "scene": r.scene, "provider": r.provider,
            "source_url": r.source_url, "author": r.author, "license_name": r.license_name,
            "license_url": r.license_url, "acquisition_status": status_of[r.filename],
            "quality_tier": tier_of.get(r.filename, ""), "original_size": original_of.get(r.filename, ""),
            "file_ok": c.get("ok", False), "format": c.get("format", ""),
            "width": c.get("width", ""), "height": c.get("height", ""),
            "file_size_bytes": c.get("size_bytes", ""), "sha256": c.get("sha256", ""),
            "dhash": c.get("dhash", ""), "exact_duplicate_group": dup_group_of.get(r.filename, ""),
            "near_duplicate_of": " | ".join(near_of.get(r.filename, [])),
            "split": split_map.get(r.filename, ""), "check_notes": "; ".join(c.get("notes", [])),
        })
    write_csv(paths.metadata / "manifest.csv", list(manifest_rows[0].keys()), manifest_rows)

    # find files in raw_images/ that are not in the Excel sheet
    unexpected = sorted(
        p.name for p in paths.raw.iterdir()
        if p.is_file() and not p.name.startswith(".") and p.name not in {r.filename for r in records}
    )
    counts = defaultdict(int)
    for row in report:
        counts[row["status"]] += 1
    distribution = split_directory_summary(split_map, records)
    # run summary, saved as run_summary.json
    summary = {
        "started_utc": started, "finished_utc": now_iso(), "seed": args.seed,
        "expected_images": len(records),
        "downloaded_now": counts["downloaded"],
        "existing_verified": sum(1 for row in report if row["status"] == "already_present"),
        "upgraded_to_original": sum(1 for row in report if row["status"] == "upgraded_to_original"),
        "existing_dataset_copies": sum(row["quality_tier"] == "dataset_copy" for row in report),
        "failed_or_missing": len(manual_rows),
        "verified_images": len(acquired_ok),
        "positive_verified": sum(r.sample_type == "Positive" for r in acquired_ok),
        "negative_verified": sum(r.sample_type == "Negative" for r in acquired_ok),
        "status_counts": dict(counts),
        "exact_duplicate_groups": len(exact_groups),
        "near_duplicate_pairs": len(near_pairs),
        "near_duplicate_max_distance": args.near_threshold,
        "flagged_images": flagged,
        "unexpected_files_in_raw_images": unexpected,
        "split_status": split_status,
        "split_distribution": distribution if split_map else {},
    }
    (paths.metadata / "run_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")

    # ---- terminal summary
    log("\n" + "=" * 60)
    log("SUMMARY")
    log("=" * 60)
    log(f"Total expected images       : {summary['expected_images']}")
    log(f"Downloaded in this run      : {summary['downloaded_now']}")
    log(f"Existing verified images    : {summary['existing_verified']}")
    log(f"Upgraded copies to originals: {summary['upgraded_to_original']}")
    log(f"Existing labeled copies     : {summary['existing_dataset_copies']}")
    log(f"Failed / missing images     : {summary['failed_or_missing']}  -> metadata/manual_downloads.csv")
    log(f"Verified positive / negative: {summary['positive_verified']} / {summary['negative_verified']}"
        f"  (expected {EXPECTED_POSITIVE} / {EXPECTED_NEGATIVE})")
    log(f"Exact duplicate groups      : {summary['exact_duplicate_groups']}")
    log(f"Potential near-duplicates   : {summary['near_duplicate_pairs']}")
    if split_map and not blockers:
        for split in ("train", "val"):
            d = distribution[split]
            log(f"{split:<5}: {d['total']} images ({d['positive']} positive, {d['negative']} negative)")
    else:
        log(f"Train / val split           : {split_status}")
    if unexpected:
        log(f"Unexpected files in raw_images/: {unexpected}")
    if manual_rows:
        log("\nINCOMPLETE - no substitute images were downloaded. Review metadata/manual_downloads.csv")
    for row in manual_rows:
        log(f"  FAILED: {row['image_id']} {row['filename']} - {row['error_reason']}")
        log(f"          {row['action_needed']}")
        log(f"          {row['source_url']}")
    log("Details: metadata/run_summary.json, manifest.csv, download_report.csv")
    if blockers:
        sys.exit(1)


if __name__ == "__main__":
    main()
