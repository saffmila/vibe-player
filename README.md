# Vibe Player

A fast, local-first Windows media manager and video player built for creators drowning in thousands of unnamed `.mp4` and `.png` generations in a ComfyUI `output` folder (or Wan, Kling, MiniMax, and A1111 exports). Browse massive folders in a pooled virtual grid, play and loop clips with 64-bit VLC, inspect and diff embedded ComfyUI/A1111 prompts side-by-side, and autotag media locally with CLIP/OpenCLIP and YOLOv8 — with zero cloud accounts, zero telemetry, optional offline AI plugins, and 1-click setup via Pinokio or a portable Windows ZIP.

<!-- VISUAL PLACEHOLDER 1: Main virtual-grid browser & wide-folder filmstrips
![Vibe Player Virtual Grid](docs/images/vibe-player-grid.png)
-->
<!-- VISUAL PLACEHOLDER 2: Multi-segment timeline looping & side-by-side video/image compare
![Timeline & Compare](docs/images/vibe-player-compare.gif)
-->
<!-- VISUAL PLACEHOLDER 3: ComfyUI/A1111 prompt diff & local autotagging
![Prompt Diff & Autotagging](docs/images/vibe-player-prompts.png)
-->

## Key Features

- **Virtual-Grid Browsing for Massive Folders:** Pooled `tk.Canvas` virtual grid built for thousands of videos and images, disk-cached thumbnails, wide-folder filmstrips, 2×2 subfolder previews, folder tree with saved state, pinned favorites, per-folder scroll memory, virtual libraries, drag-and-drop, and Windows clipboard copy/cut/paste (`Ctrl+C` / `Ctrl+X` / `Ctrl+V`).
- **VLC Playback, Timeline & Bookmarks:** 64-bit VLC backend covering 15 video formats (`.mp4`, `.mkv`, `.mov`, `.webm`, `.avi`, `.wmv`, `.flv`, `.mpeg`, `.mpg`, `.3gp`, `.ogv`, `.vob`, `.asf`, `.rm`, `.qt`), A/B looping, discrete playback speed (`0.2x`–`1.0x`), frame stepping (`,` / `.`), color-coded bookmark sidecars (`*_bookmarks.json`), in-session playlists with auto-advance, and a multi-segment timeline bar with overview minimap, snapping, synchronized multi-video strip preview (**Strips** mode), and FFmpeg export.
- **Compare, Crop & FFmpeg Processing:** Fullscreen synchronized side-by-side OpenCV video compare (`1x`–`8x` zoom), interactive video crop, lossless or custom single/batch FFmpeg convert, and video merge.
- **Still-Image Viewer & Batch Tools:** Default Tk/Pillow viewer with power-of-2 mipmaps, viewport tiling, animated GIF/WebP/PNG playback, and inline crop/rotate HUD, plus an optional Pyglet/OpenGL GPU viewer for static images. Supports 16 image formats including `.psd`/`.psb` and Affinity files (`.af`, `.afphoto`, `.afdesign`, `.afpub`), side-by-side and split-slider image compare, resize, canvas resize, and batch convert/rename.
- **Gen-AI Prompt, Caption & Local Search Workflows:** ComfyUI graph/workflow and A1111 prompt extractor with 2-file unified diff compare, sibling `.txt` caption editor with folder-wide find/replace and sidecar-aware move/copy, 6-tab Info Panel (`Preview`, `General`/DB, `Tags`, `EXIF`, `Video`, `Catalog` disk usage), and local SQLite search (`catalog.db`) by keywords, `0`–`5` ratings, dimensions, and file size.
- **Superfast Media Mode & Windows Shell Integration:** Per-user (`HKCU`) file associations (`register_file_associations.bat`) launch single videos or images immediately in a lightweight viewer without loading the full library database, with a one-click jump into the full library browser.
- **100% Local & Modular Plugins:** Core runs cleanly with zero AI packs installed. Optional offline plugins add local CLIP/OpenCLIP + YOLOv8 autotagging, Spandrel Fast Upscale, SeedVR2 video/image upscale, BiRefNet background removal, RIFE frame interpolation, and licensed Topaz Photo AI CLI integration — zero cloud accounts, zero telemetry.

## Quick Start

**Prerequisite (all methods):** Windows (64-bit) with **[VLC Media Player (64-bit)](https://www.videolan.org/vlc/)** installed (required for video playback).

### 1. Pinokio (1-Click Setup)

1. Open [Pinokio](https://pinokio.computer/) and click **Discover** (or **Download from URL**).
2. Paste the repository URL: `https://github.com/saffmila/vibe-player`
3. Click **Install** (creates an isolated `env` virtual environment and downloads FFmpeg automatically), then click **Start Vibe Player**.

### 2. Portable Windows Release (Recommended — No Python Required)

1. Download **`VibePlayer-base.zip`** from [GitHub Releases](https://github.com/saffmila/vibe-player/releases/).
2. Extract it to any folder and run **`VibePlayer.exe`** (FFmpeg is bundled).
3. *(Optional) Windows file associations:* Run **`register_file_associations.bat`** from the extracted folder (or **`unregister_file_associations.bat`** to remove), then choose **Vibe Player** in Windows Default apps or **Open with**.
4. *(Optional) GPU AI Pack (Autotagging & BiRefNet CUDA runtime):* Download **`VibePlayer-autotag-gpu-pack.zip`** (or all `.part01.zip`, `.part02.zip`, … parts) from Releases and extract them over the same `VibePlayer/` folder.
5. *(Optional) RIFE Frame Interpolation Pack:* Download **`VibePlayer-rife-pack.zip`** and extract it over `VibePlayer/`, or install it directly in-app via **Install RIFE pack…** in the RIFE dialog.

### 3. Run from Source (Developers)

1. Install **Python 3.11** (accessible via `py -3.11`) and **64-bit VLC**.
2. Run **`run install.bat`** to create `venv/`, install `requirements.txt` + PyInstaller, and download FFmpeg into `tools/ffmpeg/bin` (output logged to `install_log.txt`).
3. Launch with **`run.bat`** (windowed). For console logs and debug output, run from the repository root:
   ```powershell
   venv\Scripts\python.exe app\main.py --debug
   ```

## Optional Offline AI Extensions

- **Local Autotagging (CLIP / OpenCLIP + YOLOv8):** Right-click media or a folder (or press `Ctrl+Shift+A`) to tag single images, 3-frame video samples, or folders recursively into local SQLite.
- **Fast Upscale (Spandrel):** Right-click an image → **Upscale → Upscale…** (`Ctrl+Shift+U`). Supports curated model downloads (SHA-256 verified), saved presets, and interactive A|B split preview.
- **SeedVR2 Video & Image Upscale (NVIDIA GPU):** Offline upscale via [ComfyUI-SeedVR2](https://github.com/numz/ComfyUI-SeedVR2_VideoUpscaler). Right-click a video or image → **Upscale → SeedVR 2…** (`Ctrl+Shift+E`) → open **Advanced**:
  1. **Install runner…** — downloads ComfyUI-SeedVR2 and creates a local `.venv` with PyTorch CUDA (`cu130`, ~6–8 GB). Requires **Python 3.10–3.13** on `PATH` (or Pinokio's `env`).
  2. **Install weights…** — downloads the recommended **3B FP8** DiT + VAE (~4 GB) from Hugging Face.
  3. Supports Low VRAM tiled VAE, a persistent VRAM worker, and optional SeedVR2 → RIFE chaining.
- **BiRefNet Background Removal:** Right-click an image → **Remove Background** (`Ctrl+Shift+B`), with in-app Hugging Face model download and mask feather/morph controls.
- **RIFE 2× / 4× Frame Interpolation (Vulkan — NVIDIA / AMD / Intel):** Offline interpolation via [rife-ncnn-vulkan](https://github.com/nihui/rife-ncnn-vulkan). Install via the in-app **Install RIFE pack…** button, by extracting **`VibePlayer-rife-pack.zip`** over `VibePlayer/`, or from source with `python scripts/fetch_rife_ncnn.py`. Available via **Timeline → Export Video → Custom → Interpolate frames** or right-click → **RIFE Interpolate…** (`Ctrl+Shift+R`).
- **Topaz Photo AI (Optional External CLI):** Automatically detects an existing licensed Windows installation (`tpai.exe`).

## Privacy & Release Verification

- **100% Local:** Library indexing, thumbnail caching, prompt extraction, and AI inference run locally on your machine with zero cloud accounts or telemetry.
- **Release Hygiene:** Every public release is checked against [docs/RELEASE_CHECKLIST.md](docs/RELEASE_CHECKLIST.md) for clean packaging (no local databases, user configs, logs, or caches), clean-folder smoke tests, SHA-256 checksums, and VirusTotal scanning.

## Architecture & Contributor Docs

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — module map, SQLite schema, caches, concurrency model, plugin layer, and build pipeline.
- [docs/ROADMAP.md](docs/ROADMAP.md) — code-verified feature status, known bugs/limitations, and open technical areas.
- [docs/PROBLEMS_AND_FIXES.md](docs/PROBLEMS_AND_FIXES.md) — Windows, Tk, VLC, OpenGL, and CUDA quirks and fixes.
- [docs/RELEASE_CHECKLIST.md](docs/RELEASE_CHECKLIST.md) — pre-release cleanup, archive audit, and smoke-test checklist.

## Disclaimer & License

This software is beta quality and provided **"as is"**, without warranty of any kind. Test batch or file-modifying operations on a copy of your media first.

Licensed under the terms in [LICENSE](LICENSE).
