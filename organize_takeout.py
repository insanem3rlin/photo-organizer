"""
organize_takeout.py
===================
Organizes local photos/videos exported via Google Takeout (or any local
export, e.g. iCloud). Reads metadata from the .json sidecar files Google
includes when present, falling back to EXIF, the filename, and file mtime.

- Copies/moves files into <dest_dir>/YYYY/MM-MonthName/
- Renames: YYYY-MM-DD_CameraModel_City-Country_001.jpg
- Skips .json sidecar files

Configuration:
    Copy config.example.yaml to config.yaml and edit the `local:` section.

Requirements:
    pip install -r requirements.txt
"""

import json
import os
import re
import shutil
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image
from PIL.ExifTags import TAGS, GPSTAGS

try:
    from pillow_heif import register_heif_opener
    register_heif_opener()
    HEIF_OK = True
except ImportError:
    HEIF_OK = False

# ── Configuration (from config.yaml — see config.example.yaml) ───────────────

from config import load_config

_cfg = load_config()
_local = _cfg.get("local") or {}

SOURCE_DIR     = _local.get("source_dir") or ""
DEST_DIR       = _local.get("dest_dir") or ""
MOVE_FILES     = bool(_local.get("move_files", False))
SKIP_PROCESSED = bool(_local.get("skip_processed", True))
DRY_RUN        = bool(_cfg.get("dry_run", True))
INCLUDE_VIDEOS = bool(_cfg.get("include_videos", True))
VERBOSITY      = int(_cfg.get("verbosity", 1))

# ── Constants ─────────────────────────────────────────────────────────────────

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".heic", ".heif",
                    ".tiff", ".tif", ".webp", ".gif", ".bmp"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".avi", ".mkv", ".m4v", ".3gp", ".webm"}

MONTH_NAMES = {
    1: "01-January", 2: "02-February", 3: "03-March", 4: "04-April",
    5: "05-May",     6: "06-June",     7: "07-July",   8: "08-August",
    9: "09-September", 10: "10-October", 11: "11-November", 12: "12-December"
}


# Windows consoles often default to a legacy codepage that can't print emoji
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def log(level, msg=""):
    if VERBOSITY >= level:
        print(msg)

# ── JSON sidecar ──────────────────────────────────────────────────────────────

def find_sidecar(media_path: Path) -> dict:
    """Find and parse Google Takeout JSON sidecar for a media file."""
    candidates = [
        media_path.parent / (media_path.name + ".json"),
        media_path.parent / (media_path.stem + media_path.suffix[:3] + ".json"),  # truncated ext
        media_path.parent / (media_path.name + ".supplemental-metadata.json"),
    ]
    for path in candidates:
        if path.exists():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                pass
    return {}


def date_from_sidecar(meta: dict) -> datetime | None:
    ts = meta.get("photoTakenTime", {}).get("timestamp")
    if ts:
        try:
            return datetime.fromtimestamp(int(ts), tz=timezone.utc).replace(tzinfo=None)
        except Exception:
            pass
    return None


def gps_from_sidecar(meta: dict):
    geo = meta.get("geoData") or meta.get("geoDataExif") or {}
    lat = geo.get("latitude")
    lon = geo.get("longitude")
    if lat and lon and not (lat == 0.0 and lon == 0.0):
        return lat, lon
    return None, None

# ── EXIF ──────────────────────────────────────────────────────────────────────

def get_exif(path: Path) -> dict:
    try:
        img = Image.open(path)
        raw = img._getexif()
        if raw:
            return {TAGS.get(tag, tag): val for tag, val in raw.items()}
    except Exception:
        pass
    return {}


def date_from_exif(exif: dict) -> datetime | None:
    for field in ("DateTimeOriginal", "DateTime", "DateTimeDigitized"):
        val = exif.get(field)
        if val:
            try:
                return datetime.strptime(val, "%Y:%m:%d %H:%M:%S")
            except ValueError:
                pass
    return None


# Matches: IMG-20231205-WA0012.jpg, VID-20190101-WA0000.mp4, etc.
_WHATSAPP_RE = re.compile(r"(?:IMG|VID|AUD|PTT)-(\d{8})-WA\d+", re.IGNORECASE)

def date_from_filename(name: str) -> datetime | None:
    m = _WHATSAPP_RE.search(name)
    if m:
        try:
            return datetime.strptime(m.group(1), "%Y%m%d")
        except ValueError:
            pass
    return None


def gps_from_exif(exif: dict):
    gps_info = exif.get("GPSInfo")
    if not gps_info:
        return None, None
    try:
        gps = {GPSTAGS.get(k, k): v for k, v in gps_info.items()}
        def rat(x): return x[0] / x[1] if isinstance(x, tuple) else float(x)
        def to_dec(val): return rat(val[0]) + rat(val[1]) / 60 + rat(val[2]) / 3600
        lat = to_dec(gps["GPSLatitude"])
        lon = to_dec(gps["GPSLongitude"])
        if gps.get("GPSLatitudeRef", "N") == "S": lat = -lat
        if gps.get("GPSLongitudeRef", "E") == "W": lon = -lon
        return lat, lon
    except Exception:
        return None, None


def camera_from_exif(exif: dict) -> str:
    make  = (exif.get("Make") or "").strip()
    model = (exif.get("Model") or "").strip()
    if make and model and not model.lower().startswith(make.lower()):
        camera = f"{make}-{model}"
    elif model:
        camera = model
    elif make:
        camera = make
    else:
        return "UnknownCamera"
    camera = re.sub(r"[^\w\-]", "-", camera)
    camera = re.sub(r"-{2,}", "-", camera).strip("-")
    return camera[:40]

# ── Reverse geocoding ─────────────────────────────────────────────────────────

_geo_cache = {}

def reverse_geocode(lat, lon) -> str:
    key = (round(lat, 3), round(lon, 3))
    if key in _geo_cache:
        return _geo_cache[key]
    try:
        import requests
        url = "https://nominatim.openstreetmap.org/reverse"
        params = {"lat": lat, "lon": lon, "format": "json", "zoom": 10}
        headers = {"User-Agent": "TakeoutOrganizer/1.0"}
        r = requests.get(url, params=params, headers=headers, timeout=5)
        addr = r.json().get("address", {})
        city    = addr.get("city") or addr.get("town") or addr.get("village") or addr.get("county", "")
        country = addr.get("country_code", "").upper()
        location = "-".join(filter(None, [city, country]))
        location = re.sub(r"[^\w\-]", "-", location)
        location = re.sub(r"-{2,}", "-", location).strip("-") or "UnknownLocation"
        time.sleep(1)
    except Exception:
        location = "UnknownLocation"
    _geo_cache[key] = location
    return location

# ── Filename & folder helpers ─────────────────────────────────────────────────

def build_filename(original: str, dt: datetime, camera: str, location: str, counter: int) -> str:
    ext = Path(original).suffix.lower() or ".jpg"
    date_str = dt.strftime("%Y-%m-%d") if dt else "undated"
    parts = [date_str]
    if camera and camera != "UnknownCamera":
        parts.append(camera)
    if location and location != "UnknownLocation":
        parts.append(location)
    parts.append(f"{counter:03d}")
    return "_".join(parts) + ext


def get_or_create_dir(path: Path) -> Path:
    if not DRY_RUN:
        path.mkdir(parents=True, exist_ok=True)
    return path

# ── Dedup manifest ────────────────────────────────────────────────────────────
# Remembers which source files were already organized so re-runs skip them.
# Keyed by name|size|mtime — metadata only, so cloud-placeholder files
# (iCloud / Google Drive "online-only") are never downloaded just to check.

MANIFEST_NAME = ".organizer_manifest.json"


def file_key(path: Path) -> str:
    st = path.stat()
    return f"{path.name}|{st.st_size}|{int(st.st_mtime)}"


def load_manifest(dest: Path) -> set:
    path = dest / MANIFEST_NAME
    if path.exists():
        try:
            return set(json.loads(path.read_text(encoding="utf-8")).get("keys", []))
        except Exception as e:
            log(0, f"⚠️  Could not read {MANIFEST_NAME} ({e}) — treating all files as new")
    return set()


def save_manifest(dest: Path, keys: set):
    try:
        (dest / MANIFEST_NAME).write_text(
            json.dumps({"version": 1, "keys": sorted(keys)}), encoding="utf-8")
    except Exception as e:
        log(0, f"⚠️  Could not save {MANIFEST_NAME}: {e}")

# ── Main ──────────────────────────────────────────────────────────────────────

SKIP_EXTENSIONS = {".json"}  # sidecar files — expected, don't log


def collect_media_files(source: Path):
    allowed = IMAGE_EXTENSIONS | (VIDEO_EXTENSIONS if INCLUDE_VIDEOS else set())
    media, unknown = [], []
    for p in source.rglob("*"):
        if not p.is_file():
            continue
        ext = p.suffix.lower()
        if ext in allowed:
            media.append(p)
        elif ext not in SKIP_EXTENSIONS:
            unknown.append(p)
    return media, unknown


def main():
    if not SOURCE_DIR or not DEST_DIR:
        print("ERROR: set local.source_dir and local.dest_dir in config.yaml")
        return

    source = Path(SOURCE_DIR)
    dest   = Path(DEST_DIR)

    if not source.exists():
        print(f"ERROR: SOURCE_DIR not found: {source}")
        return

    files, unknown = collect_media_files(source)

    if unknown:
        print(f"⚠️  {len(unknown)} unrecognized file(s) skipped:")
        for p in unknown:
            print(f"   {p.relative_to(source)}")
        print()

    log(0, f"Found {len(files)} media file(s) in {source}\n")
    if not files:
        return

    seen = load_manifest(dest) if SKIP_PROCESSED else set()
    if seen:
        log(1, f"Manifest: {len(seen)} file(s) already organized\n")

    counters = defaultdict(int)
    processed = errors = skipped = 0

    for media_path in files:
        if SKIP_PROCESSED:
            manifest_key = file_key(media_path)
            if manifest_key in seen:
                skipped += 1
                log(2, f"⏭  {media_path.name} — already organized, skipping")
                continue

        name     = media_path.name
        is_video = media_path.suffix.lower() in VIDEO_EXTENSIONS

        log(1, f"{'🎥' if is_video else '🖼'}  {name}")

        meta = find_sidecar(media_path)
        exif = {} if is_video else get_exif(media_path)

        # Date: sidecar → EXIF → filename → file mtime
        dt = date_from_sidecar(meta) or (date_from_exif(exif) if not is_video else None)
        if not dt:
            dt = date_from_filename(name)
            if dt:
                log(2, f"   ℹ️  Date from filename: {dt.date()}")
        if not dt:
            mtime = media_path.stat().st_mtime
            dt = datetime.fromtimestamp(mtime)
            log(2, f"   ⚠️  No metadata date — using file mtime: {dt.date()}")

        year  = str(dt.year)
        month = MONTH_NAMES[dt.month]

        # Camera (images only)
        camera = "Video" if is_video else camera_from_exif(exif)

        # GPS: sidecar → EXIF
        lat, lon = gps_from_sidecar(meta)
        if lat is None and not is_video:
            lat, lon = gps_from_exif(exif)

        location = reverse_geocode(lat, lon) if lat is not None else "UnknownLocation"

        key = (year, month)
        counters[key] += 1
        new_name = build_filename(name, dt, camera, location, counters[key])

        dest_folder = dest / year / month
        dest_path   = dest_folder / new_name

        log(2, f"   ➡️  {year}/{month}/{new_name}")

        if not DRY_RUN:
            try:
                get_or_create_dir(dest_folder)
                # Avoid overwrite: append counter suffix if needed
                while dest_path.exists():
                    counters[key] += 1
                    new_name  = build_filename(name, dt, camera, location, counters[key])
                    dest_path = dest_folder / new_name
                if MOVE_FILES:
                    shutil.move(str(media_path), str(dest_path))
                else:
                    shutil.copy2(str(media_path), str(dest_path))
            except Exception as e:
                log(0, f"   ❌  {'Move' if MOVE_FILES else 'Copy'} failed for '{name}': {e}")
                errors += 1
                continue

        processed += 1
        if SKIP_PROCESSED and not DRY_RUN:
            seen.add(manifest_key)
            if processed % 200 == 0:
                save_manifest(dest, seen)

    if SKIP_PROCESSED and not DRY_RUN and processed:
        save_manifest(dest, seen)

    log(0, "=" * 50)
    verb = "Moved" if MOVE_FILES else "Copied"
    log(0, f"✅  Done!  {verb}: {processed}  |  Skipped (already organized): {skipped}  |  Errors: {errors}")
    log(0, f"   Destination: {dest}")
    if DRY_RUN:
        log(0, "   (DRY RUN — no files were moved)")


if __name__ == "__main__":
    main()
