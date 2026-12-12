"""
organize_drive_photos.py
========================
Organizes photos AND videos directly inside Google Drive:
- Moves files from the source folder into the destination folder
- Inside destination: YYYY/MM-MonthName/ folder structure
- Renames each file: YYYY-MM-DD_CameraModel_City-Country_001.jpg

IMPORTANT:
- Files are MOVED (removed from source folder after move).
- Set verbosity: 3 in config.yaml to print all available EXIF data per photo.

Configuration:
    Copy config.example.yaml to config.yaml and edit the `drive:` section.

Requirements:
    pip install -r requirements.txt

Setup:
    1. Go to https://console.cloud.google.com/
    2. Create a project, enable the Google Drive API
    3. Create OAuth 2.0 credentials (Desktop app) and download as 'credentials.json'
    4. Place credentials.json in the same directory as this script
"""

import io
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from collections import defaultdict

import requests
from PIL import Image
from PIL.ExifTags import TAGS, GPSTAGS

# Optional: HEIC/HEIF support for iPhone photos
try:
    from pillow_heif import register_heif_opener
    register_heif_opener()
    HEIF_OK = True
except ImportError:
    HEIF_OK = False

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

# ── Configuration (from config.yaml — see config.example.yaml) ───────────────

SCOPES = ["https://www.googleapis.com/auth/drive"]

from config import load_config

_cfg = load_config()
_drive = _cfg.get("drive") or {}

# Source folder ID — files are moved FROM here. Empty/None = all of My Drive.
SOURCE_FOLDER_ID = _drive.get("source_folder_id") or None

# Destination folder ID — files are moved INTO here (YYYY/MM/ structure inside).
# If set, takes priority over DEST_FOLDER_NAME.
DEST_FOLDER_ID = _drive.get("dest_folder_id") or None

# Folder names to skip ENTIRELY (including all subfolders inside them).
EXCLUDE_FOLDER_NAMES = _drive.get("exclude_folder_names") or []

# Fallback: destination folder created at Drive root if DEST_FOLDER_ID unset.
DEST_FOLDER_NAME = _drive.get("dest_folder_name") or "Organized Photos"

DRY_RUN        = bool(_cfg.get("dry_run", True))
INCLUDE_VIDEOS = bool(_cfg.get("include_videos", True))
VERBOSITY      = int(_cfg.get("verbosity", 1))


# Windows consoles often default to a legacy codepage that can't print emoji
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def log(level, msg=""):
    """Print msg only if VERBOSITY >= level. Errors (level 0) always print."""
    if VERBOSITY >= level:
        print(msg)

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".heic", ".heif",
                    ".tiff", ".tif", ".webp", ".gif", ".bmp"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".avi", ".mkv", ".m4v", ".3gp", ".webm"}

MONTH_NAMES = {
    1: "01-January", 2: "02-February", 3: "03-March", 4: "04-April",
    5: "05-May",     6: "06-June",     7: "07-July",   8: "08-August",
    9: "09-September", 10: "10-October", 11: "11-November", 12: "12-December"
}

# ── Auth ─────────────────────────────────────────────────────────────────────

def get_drive_service():
    creds = None
    if os.path.exists("token.json"):
        creds = Credentials.from_authorized_user_file("token.json", SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file("credentials.json", SCOPES)
            creds = flow.run_local_server(port=0)
        with open("token.json", "w") as f:
            f.write(creds.to_json())
    return build("drive", "v3", credentials=creds)

# ── Google Drive helpers ─────────────────────────────────────────────────────

def get_excluded_folder_ids(service, folder_names):
    """
    Find all folder IDs matching the given names, plus IDs of every
    subfolder underneath them. Returns a set of folder IDs to exclude.
    """
    if not folder_names:
        return set()

    excluded = set()

    # Find top-level matches by name
    for name in folder_names:
        safe = name.replace("'", "\\'")
        query = (
            f"name='{safe}' and mimeType='application/vnd.google-apps.folder' "
            "and trashed=false"
        )
        resp = service.files().list(q=query, fields="files(id, name)").execute()
        for f in resp.get("files", []):
            log(2, f"🚫 Excluding folder: {f['name']} ({f['id']})")
            excluded.add(f["id"])

    # Recursively expand to include all subfolders
    to_check = list(excluded)
    while to_check:
        parent = to_check.pop()
        query = (
            f"'{parent}' in parents and mimeType='application/vnd.google-apps.folder' "
            "and trashed=false"
        )
        page_token = None
        while True:
            resp = service.files().list(
                q=query,
                fields="nextPageToken, files(id, name)",
                pageToken=page_token
            ).execute()
            for f in resp.get("files", []):
                if f["id"] not in excluded:
                    excluded.add(f["id"])
                    to_check.append(f["id"])
                    log(3, f"   ↳ also excluding subfolder: {f['name']}")
            page_token = resp.get("nextPageToken")
            if not page_token:
                break

    return excluded


def list_media_files(service, folder_id=None, excluded_folder_ids=None):
    """Return all images (and optionally videos) in Drive,
    skipping files whose parent is in excluded_folder_ids."""
    excluded_folder_ids = excluded_folder_ids or set()

    mime_clauses = ["mimeType contains 'image/'"]
    if INCLUDE_VIDEOS:
        mime_clauses.append("mimeType contains 'video/'")

    query_parts = [f"({' or '.join(mime_clauses)})", "trashed = false"]
    if folder_id:
        query_parts.append(f"'{folder_id}' in parents")

    query = " and ".join(query_parts)
    files = []
    page_token = None

    log(2, "📂 Listing media in Google Drive...")
    while True:
        resp = service.files().list(
            q=query,
            pageSize=200,
            fields=("nextPageToken, files(id, name, parents, mimeType, "
                    "createdTime, modifiedTime, imageMediaMetadata, videoMediaMetadata)"),
            pageToken=page_token
        ).execute()
        files.extend(resp.get("files", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            break

    # Filter out files whose parent is excluded
    before = len(files)
    if excluded_folder_ids:
        files = [
            f for f in files
            if not any(p in excluded_folder_ids for p in f.get("parents", []))
        ]
        skipped = before - len(files)
        if skipped:
            log(1, f"   Skipped {skipped} file(s) in excluded folders.")

    log(1, f"   Found {len(files)} file(s) to process.\n")
    return files


def download_bytes(service, file_id):
    request = service.files().get_media(fileId=file_id)
    buf = io.BytesIO()
    downloader = MediaIoBaseDownload(buf, request)
    done = False
    while not done:
        _, done = downloader.next_chunk()
    buf.seek(0)
    return buf


def get_or_create_folder(service, name, parent_id):
    """Find or create a folder. Returns its ID."""
    safe_name = name.replace("'", "\\'")
    query = (
        f"name='{safe_name}' and mimeType='application/vnd.google-apps.folder' "
        f"and '{parent_id}' in parents and trashed=false"
    )
    results = service.files().list(q=query, fields="files(id)").execute()
    items = results.get("files", [])
    if items:
        return items[0]["id"]

    if DRY_RUN:
        return f"dry-run-{name}"

    meta = {
        "name": name,
        "mimeType": "application/vnd.google-apps.folder",
        "parents": [parent_id]
    }
    folder = service.files().create(body=meta, fields="id").execute()
    return folder["id"]


def move_file(service, file_id, new_name, new_parent_id, old_parent_ids):
    """Move file to new_parent_id with new_name, removing it from old parents."""
    if DRY_RUN:
        return
    service.files().update(
        fileId=file_id,
        addParents=new_parent_id,
        removeParents=",".join(old_parent_ids),
        body={"name": new_name},
        fields="id, parents"
    ).execute()

# ── EXIF extraction ───────────────────────────────────────────────────────────

def get_exif_data(image_bytes):
    """Extract EXIF as a flat dict with human-readable tag names."""
    try:
        img = Image.open(image_bytes)
        raw = img._getexif()
        if not raw:
            return {}
        return {TAGS.get(tag, tag): value for tag, value in raw.items()}
    except Exception as e:
        log(3, f"   ⚠️  EXIF read error: {e}")
        return {}


def debug_print_exif(exif, drive_metadata):
    """Print all EXIF tags + Drive metadata in readable form. Level 3 only."""
    if VERBOSITY < 3:
        return
    print("   ── DEBUG: EXIF & Drive metadata ────────────────")
    if exif:
        for k, v in exif.items():
            if k == "GPSInfo" and isinstance(v, dict):
                print(f"      {k}:")
                for gk, gv in v.items():
                    name = GPSTAGS.get(gk, gk)
                    print(f"         {name}: {gv}")
            else:
                val_str = str(v)
                if len(val_str) > 80:
                    val_str = val_str[:80] + "…"
                print(f"      {k}: {val_str}")
    else:
        print("      (no EXIF data)")

    if drive_metadata:
        print("   ── Drive media metadata ────────────────────────")
        for k, v in drive_metadata.items():
            print(f"      {k}: {v}")
    print("   ───────────────────────────────────────────────")


def parse_date(exif):
    for field in ("DateTimeOriginal", "DateTime", "DateTimeDigitized"):
        val = exif.get(field)
        if val:
            try:
                return datetime.strptime(val, "%Y:%m:%d %H:%M:%S")
            except ValueError:
                pass
    return None


def get_camera_model(exif, drive_meta):
    """Try EXIF first, then fall back to Drive's parsed metadata."""
    make  = (exif.get("Make") or drive_meta.get("cameraMake") or "").strip()
    model = (exif.get("Model") or drive_meta.get("cameraModel") or "").strip()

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


def _to_decimal(value):
    d, m, s = value
    def rat(x):
        return x[0] / x[1] if isinstance(x, tuple) else float(x)
    return rat(d) + rat(m) / 60 + rat(s) / 3600


def get_gps_coords(exif, drive_meta):
    """Try EXIF GPS first, then Drive's parsed location."""
    gps_info = exif.get("GPSInfo")
    if gps_info:
        try:
            gps = {GPSTAGS.get(k, k): v for k, v in gps_info.items()}
            lat = _to_decimal(gps["GPSLatitude"])
            lon = _to_decimal(gps["GPSLongitude"])
            if gps.get("GPSLatitudeRef", "N") == "S":
                lat = -lat
            if gps.get("GPSLongitudeRef", "E") == "W":
                lon = -lon
            return lat, lon
        except Exception:
            pass

    # Fall back to Drive's parsed location
    loc = drive_meta.get("location") or {}
    if "latitude" in loc and "longitude" in loc:
        return loc["latitude"], loc["longitude"]

    return None, None


# ── Reverse geocoding ────────────────────────────────────────────────────────

_geo_cache = {}

def reverse_geocode(lat, lon):
    key = (round(lat, 3), round(lon, 3))
    if key in _geo_cache:
        return _geo_cache[key]
    try:
        url = "https://nominatim.openstreetmap.org/reverse"
        params = {"lat": lat, "lon": lon, "format": "json", "zoom": 10}
        headers = {"User-Agent": "PhotoOrganizer/1.0"}
        r = requests.get(url, params=params, headers=headers, timeout=5)
        data = r.json()
        addr = data.get("address", {})
        city    = addr.get("city") or addr.get("town") or addr.get("village") or addr.get("county", "")
        country = addr.get("country_code", "").upper()
        location = "-".join(filter(None, [city, country]))
        location = re.sub(r"[^\w\-]", "-", location)
        location = re.sub(r"-{2,}", "-", location).strip("-") or "UnknownLocation"
        time.sleep(1)  # Nominatim rate limit: 1 req/sec
    except Exception:
        location = "UnknownLocation"
    _geo_cache[key] = location
    return location

# ── Filename builder ──────────────────────────────────────────────────────────

def build_new_filename(original_name, dt, camera, location, counter):
    ext = Path(original_name).suffix.lower() or ".jpg"
    date_str = dt.strftime("%Y-%m-%d") if dt else "undated"
    parts = [date_str]
    if camera and camera != "UnknownCamera":
        parts.append(camera)
    if location and location != "UnknownLocation":
        parts.append(location)
    parts.append(f"{counter:03d}")
    return "_".join(parts) + ext

# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    service = get_drive_service()

    if not HEIF_OK:
        log(1, "ℹ️  pillow-heif not installed — .heic files will be skipped for EXIF.")
        log(1, "    Install with: pip install pillow-heif\n")

    # Build the set of folder IDs to skip
    excluded_ids = get_excluded_folder_ids(service, EXCLUDE_FOLDER_NAMES)
    if excluded_ids:
        log(2, f"   Total excluded folder IDs (incl. subfolders): {len(excluded_ids)}\n")

    files = list_media_files(service, SOURCE_FOLDER_ID, excluded_ids)
    if not files:
        log(0, "No files found.")
        return

    # Resolve destination root
    if DEST_FOLDER_ID:
        dest_root_id = DEST_FOLDER_ID
        log(2, f"📁 Using destination folder ID: {dest_root_id}")
    else:
        log(2, f"📁 Creating destination folder: '{DEST_FOLDER_NAME}'")
        dest_root_id = get_or_create_folder(service, DEST_FOLDER_NAME, "root")
        log(2, f"   ID: {dest_root_id}\n")

    counters = defaultdict(int)
    processed = errors = skipped = 0

    for file in files:
        name      = file["name"]
        file_id   = file["id"]
        mime      = file.get("mimeType", "")
        is_video  = mime.startswith("video/")
        drive_img_meta = file.get("imageMediaMetadata", {}) or {}
        drive_vid_meta = file.get("videoMediaMetadata", {}) or {}
        drive_meta_for_debug = drive_vid_meta if is_video else drive_img_meta

        kind = "🎥" if is_video else "🖼"
        log(1, f"{kind}  {name}")

        # ── Extract EXIF (images only) ────────────────────────────────────
        exif = {}
        if not is_video:
            try:
                img_bytes = download_bytes(service, file_id)
                exif = get_exif_data(img_bytes)
            except Exception as e:
                log(0, f"   ⚠️  Download error for '{name}': {e}\n")
                errors += 1
                continue

        debug_print_exif(exif, drive_meta_for_debug)

        # ── Date ─────────────────────────────────────────────────────────
        dt = parse_date(exif) if not is_video else None

        # Fall back to Drive's parsed imageMediaMetadata.time
        if not dt and drive_img_meta.get("time"):
            try:
                dt = datetime.strptime(drive_img_meta["time"], "%Y:%m:%d %H:%M:%S")
                log(2, f"   ℹ️  Using Drive imageMediaMetadata.time: {dt}")
            except Exception:
                pass

        # Final fallback: Drive createdTime
        if not dt:
            raw_ct = file.get("createdTime", "")
            try:
                dt = datetime.strptime(raw_ct[:19], "%Y-%m-%dT%H:%M:%S")
                log(2, f"   ℹ️  Using Drive createdTime: {dt.date()}")
            except Exception:
                log(2, "   ⚠️  No usable date — filing under 'undated'")

        year  = str(dt.year) if dt else "undated"
        month = MONTH_NAMES[dt.month] if dt else "00-Unknown"

        # ── Camera & GPS (images only — videos skip these) ────────────────
        if not is_video:
            camera = get_camera_model(exif, drive_img_meta)
            log(2, f"   📷  Camera: {camera}")

            lat, lon = get_gps_coords(exif, drive_img_meta)
            if lat is not None:
                location = reverse_geocode(lat, lon)
                log(2, f"   📍  Location: {location} ({lat:.4f}, {lon:.4f})")
            else:
                location = "UnknownLocation"
                log(2, "   📍  No GPS data found (checked EXIF + Drive metadata)")
        else:
            camera = "Video"
            location = "UnknownLocation"

        # ── Build destination & move ──────────────────────────────────────
        key = (year, month)
        counters[key] += 1
        new_name = build_new_filename(name, dt, camera, location, counters[key])

        log(2, f"   ➡️  {year}/{month}/{new_name}")

        if not DRY_RUN:
            try:
                year_folder_id  = get_or_create_folder(service, year, dest_root_id)
                month_folder_id = get_or_create_folder(service, month, year_folder_id)
                move_file(service, file_id, new_name, month_folder_id, file.get("parents", []))
            except Exception as e:
                log(0, f"   ❌  Move failed for '{name}': {e}\n")
                errors += 1
                continue

        processed += 1
        log(2, "")

    # Final summary always prints (level 0)
    log(0, "=" * 50)
    log(0, f"✅  Done!  Moved: {processed}  |  Skipped: {skipped}  |  Errors: {errors}")
    dest_label = DEST_FOLDER_ID or DEST_FOLDER_NAME
    log(0, f"   Destination: {dest_label}")
    if DRY_RUN:
        log(0, "   (DRY RUN — no files were actually moved)")


if __name__ == "__main__":
    main()