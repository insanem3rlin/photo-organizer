# Photo Organizer

Scripts that organize messy photo/video collections into a clean
`YYYY/MM-MonthName/` folder structure with descriptive filenames:

```
2023/
  07-July/
    2023-07-14_Apple-iPhone-13_Vienna-AT_001.heic
    2023-07-14_Apple-iPhone-13_Vienna-AT_002.heic
  08-August/
    2023-08-02_Video_001.mp4
```

Filename pattern: `YYYY-MM-DD_CameraModel_City-Country_NNN.ext` — camera comes
from EXIF, location from reverse-geocoded GPS coordinates
([Nominatim](https://nominatim.org/)/OpenStreetMap).

## Scripts

| Script | What it does |
|---|---|
| `organize_takeout.py` | Organizes a **local** export (Google Takeout, iCloud, any folder). Reads Takeout `.json` sidecars, EXIF, WhatsApp-style filenames, file mtime — in that order. Copies or moves into the destination folder. |
| `organize_drive_photos.py` | Organizes files **inside Google Drive** via the Drive API. Downloads each image to read EXIF, then moves + renames it within Drive. |
| `list_folders.py` | Helper: lists your Drive folders with their IDs, to fill into `config.yaml`. |

## Setup

```bash
pip install -r requirements.txt
cp config.example.yaml config.yaml   # then edit config.yaml
```

All settings (paths, folder IDs, dry-run, verbosity) live in `config.yaml` —
see the comments in [`config.example.yaml`](config.example.yaml).
`config.yaml` is gitignored, so your personal paths stay private.

### Google Drive scripts only

1. Go to [Google Cloud Console](https://console.cloud.google.com/)
2. Create a project and enable the **Google Drive API**
3. Create **OAuth 2.0 credentials** (type: Desktop app) and download as `credentials.json`
4. Place `credentials.json` next to the scripts

First run opens a browser for Google sign-in; the token is cached in
`token.json`. Both files are gitignored — **never commit them**.

## Usage

```bash
# Local export → organized folder
python organize_takeout.py

# Find Drive folder IDs for config.yaml
python list_folders.py
python list_folders.py vacation      # filter by name

# Organize inside Google Drive
python organize_drive_photos.py
```

**Start with `dry_run: true`** (the default in the example config) — it prints
what would happen without touching any files. Set `dry_run: false` once the
preview looks right.

## How dates are determined

`organize_takeout.py` (first match wins):

1. Google Takeout JSON sidecar (`photoTakenTime`)
2. EXIF (`DateTimeOriginal` → `DateTime` → `DateTimeDigitized`)
3. WhatsApp-style filename (`IMG-20231205-WA0012.jpg`)
4. File modification time

`organize_drive_photos.py`:

1. EXIF (downloaded image bytes)
2. Drive `imageMediaMetadata.time`
3. Drive `createdTime`

## Re-running / incremental sync

`organize_takeout.py` keeps a manifest (`.organizer_manifest.json` in the
destination) of every file it has organized. With `skip_processed: true`
(default) a re-run only picks up files it hasn't seen before — point it at the
same growing source folder (camera dump, iCloud sync, ...) and run it whenever
you like. The dedup key is `name|size|mtime` metadata, so online-only
cloud placeholder files are never downloaded just for the check. Delete the
manifest to re-process everything.

## Notes

- **HEIC/HEIF** (iPhone) support via `pillow-heif` — installed by
  `requirements.txt`; without it, `.heic` EXIF is skipped.
- **Privacy:** GPS coordinates from your photos are sent to the public
  Nominatim (OpenStreetMap) API to resolve city/country names. Results are
  cached per run; requests are rate-limited to 1/sec per their usage policy.
- **Videos** get no camera/location in the filename (no reliable EXIF);
  they're dated and filed the same way.
- `organize_drive_photos.py` **moves** files within Drive;
  `organize_takeout.py` copies by default (`move_files: false`).

## License

[MIT](LICENSE)
