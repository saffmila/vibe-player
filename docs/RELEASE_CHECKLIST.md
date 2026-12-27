# Release Checklist — Vibe Player

Pre-release hygiene, packaging verification, and smoke-test checklist for publishing `VibePlayer-base.zip`, `VibePlayer-autotag-gpu-pack*.zip`, and optional `VibePlayer-rife-pack.zip` on GitHub Releases.

---

## 1. Pre-Build Cleanup Check

Before running `build_release.bat`, confirm the working tree and PyInstaller staging directories contain no local state, caches, or personal files:

1. **Git working tree:** Confirm zero local artifacts (`.db`, `.db-wal`, `.db-shm`, `.sqlite*`, local `.json` configs/sidecars, `thumbnail_cache/`, `bookmarks/`, `*.log`, `*.prof`, `*.reg`, `.env*`, test media) are tracked.
2. **Directories copied recursively by `VibePlayer.spec`:**
   - Delete any local `app/tag_engine/cache_*.pkl` before building (otherwise PyInstaller copies the local CUDA pickle cache into `dist/VibePlayer/tag_engine/` and `VibePlayer-base.zip`).
   - Delete `app/plugins/**/__pycache__` directories before building (otherwise `.pyc` files containing local build paths are copied into `VibePlayer-base.zip`).
   - Confirm `VP_INCLUDE_LOCAL_MODELS` is unset unless intentionally opting in to bundle `app/models/`.
   - Confirm `tools/ffmpeg/bin/` contains only the FFmpeg binaries (`ffmpeg.exe`, `ffprobe.exe`, `ffplay.exe`).

Run this PowerShell check from the repository root:

```powershell
# 1. Check git-tracked files for leaked local artifacts
git ls-files | Select-String -Pattern '\.(db|db-wal|db-shm|sqlite|sqlite3|json|log|prof|pkl|pt|pth|onnx|engine|safetensors|ckpt|reg|env)$|thumbnail_cache|bookmarks|run_debug|install_log|crash\.log|vlc-log|startup_errors|trace start|update\.txt|seedvr2_runner|models/|tools/'

# 2. Check PyInstaller-copied directories for local caches/bytecode
Get-ChildItem -Path "app\tag_engine" -Filter "*.pkl" -ErrorAction SilentlyContinue
Get-ChildItem -Path "app\plugins" -Recurse -Directory -Filter "__pycache__" -ErrorAction SilentlyContinue
Write-Host "VP_INCLUDE_LOCAL_MODELS=$env:VP_INCLUDE_LOCAL_MODELS"
```

---

## 2. Build & Split Release Packaging

1. Run `build_release.bat` from the repository root:
   - Builds `dist\VibePlayer\` via `VibePlayer.spec --clean`
   - Runs `scripts\verify_release_bundle.py --dist-root "dist\VibePlayer"`
   - Runs `scripts\split_release.py --dist-root "dist\VibePlayer" --out-dir "dist\releases"`
2. Confirm expected archives exist in `dist\releases\`:
   - `VibePlayer-base.zip`
   - `VibePlayer-autotag-gpu-pack.zip` (or `.part01.zip`, `.part02.zip`, …)
   - *(Optional)* `VibePlayer-rife-pack.zip` (built via `python scripts/fetch_rife_ncnn.py` and `python scripts/pack_rife_optional.py`)

> [!NOTE]
> `check_build.py` is **not** called by `build_release.bat`, always exits `0`, flags legitimate runtime files (`open_clip/model_configs/*.json` and `tag_engine/*.txt`), and misses `.pkl` and `__pycache__`. Use the archive audit command below instead.

---

## 3. Archive & Fresh-Unpack Verification

### Audit generated ZIPs for leaked files

Run this check on every ZIP in `dist\releases\` before uploading:

```powershell
python -c "
import pathlib, zipfile

BAD_EXT = ('.db', '.db-wal', '.db-shm', '.sqlite', '.sqlite3', '.pkl', '.log', '.prof', '.reg', '.env', '.pyc', '.pyo')
BAD_NAMES = {'run_debug.bat', 'crash.log', 'vlc-log.txt', 'install_log.txt', 'startup_errors.txt', 'trace start.txt', 'update.txt', '_polars_runtime.pyd'}
BAD_DIRS = ('thumbnail_cache/', 'bookmarks/', '__pycache__/', '_polars_runtime_32/', 'seedvr2_runner/')
LOCAL_JSONS = {'settings.json', 'settings_autotag.json', 'recent_directories.json', 'folder_favorites.json', 'folder_scroll_state.json', 'virtual_folders.json', 'tree_state.json', 'catalog_stats_cache.json', 'demo_texts.json'}

failed = False
for zp in sorted(pathlib.Path('dist/releases').glob('*.zip')):
    with zipfile.ZipFile(zp) as zf:
        hits = []
        for n in zf.namelist():
            low = n.lower()
            name = pathlib.PurePosixPath(low).name
            if low.endswith(BAD_EXT) or name in BAD_NAMES or any(d in low for d in BAD_DIRS):
                hits.append(n)
            elif name in LOCAL_JSONS or name.endswith(('_bookmarks.json', '_segments.json')):
                hits.append(n)
            elif '/models/' in low and 'kornia/models/' not in low and 'transformers/models/' not in low and 'timm/models/' not in low and 'ultralytics/' not in low:
                hits.append(n)
        print(f'{zp.name}: {len(hits)} suspect(s)')
        for h in hits:
            print('  ->', h)
            failed = True
raise SystemExit(1 if failed else 0)
"
```

### Extract `VibePlayer-base.zip` to a clean temp folder

```powershell
$smokeRoot = Join-Path $env:TEMP "VibePlayer_smoke"
if (Test-Path $smokeRoot) { Remove-Item $smokeRoot -Recurse -Force }
Expand-Archive -LiteralPath "dist\releases\VibePlayer-base.zip" -DestinationPath $smokeRoot -Force

$appDir = Join-Path $smokeRoot "VibePlayer"
@(
    "VibePlayer.exe",
    "tools\ffmpeg\bin\ffmpeg.exe",
    "tools\ffmpeg\bin\ffprobe.exe",
    "register_file_associations.bat",
    "unregister_file_associations.bat",
    "tag_engine\candidate_tags.txt"
) | ForEach-Object {
    $p = Join-Path $appDir $_
    if (-not (Test-Path $p)) { throw "Missing required file: $p" }
}
Write-Host "Base unpack verified: $appDir"
```

---

## 4. Security, Smoke Test & Trust Steps

### Base-only clean-folder smoke test

Run from `$env:TEMP\VibePlayer_smoke\VibePlayer` (with zero prior `catalog.db` or `settings.json`):

1. Launch `VibePlayer.exe` and confirm clean startup with no errors in generated `app.log` or `app.fault.log`.
2. Open a small test folder (1–2 videos + 1–2 images) and verify:
   - Virtual-grid thumbnail generation
   - VLC playback, seek, and A/B loop
   - Still-image viewer open/zoom/close
   - Timeline bar expand/scrub
   - Local SQLite search and rating (`0`–`5`)
3. Trigger an optional AI action (e.g., Autotag or RIFE) and verify a clear missing-pack/install prompt appears without crashing.
4. Close the window and confirm `VibePlayer.exe` exits cleanly (no lingering process).

### Overlay pack smoke tests (when publishing GPU / RIFE packs)

1. **GPU pack:** Extract all `VibePlayer-autotag-gpu-pack*.zip` parts over `$env:TEMP\VibePlayer_smoke\VibePlayer` (so they merge into `VibePlayer\`), run:
   ```powershell
   python scripts\verify_release_bundle.py --dist-root "$env:TEMP\VibePlayer_smoke\VibePlayer"
   ```
   Launch `VibePlayer.exe` and verify autotagging CUDA preflight succeeds.
2. **RIFE pack:** Extract `VibePlayer-rife-pack.zip` over `VibePlayer\` and confirm `tools\rife\rife-ncnn-vulkan.exe` is detected in the RIFE dialog.

### Checksums & VirusTotal (GitHub Release Notes)

1. Generate SHA-256 checksums for all release ZIPs and include them in the GitHub Release notes:
   ```powershell
   Get-FileHash dist\releases\*.zip -Algorithm SHA256 | Format-Table Algorithm, Hash, @{Label="File";Expression={Split-Path $_.Path -Leaf}} -AutoSize
   ```
2. Upload **`VibePlayer.exe`** (extracted from the exact `VibePlayer-base.zip` being published) and **`VibePlayer-base.zip`** to [VirusTotal](https://www.virustotal.com/), wait for analysis to complete, and add the VirusTotal permalink(s) to the GitHub Release notes.
3. Confirm the GitHub Release notes state the **64-bit VLC** prerequisite and note that multi-part `VibePlayer-autotag-gpu-pack.part*.zip` archives must all be extracted into the same `VibePlayer\` folder.
4. Delete `$env:TEMP\VibePlayer_smoke` after verification.
