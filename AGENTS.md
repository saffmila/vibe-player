# AGENTS.md — Vibe Player

## Core philosophy

Vibe Player is a fast, local-first, no-nonsense Windows desktop media manager and player built with Python, CustomTkinter, `python-vlc`, optional Pyglet/OpenGL still-image viewing, SQLite (`dataset`), FFmpeg, local CLIP/OpenCLIP/YOLOv8 autotagging, and a dynamic `app/plugins/` layer. Its core invariant is to browse, play, loop, compare, inspect, and tag thousands of local videos and images (especially generative AI outputs) without UI stalls, cloud dependencies, or bloatware.

## Hard rules

1. **Keep the Tk/CustomTkinter UI thread non-blocking and respect thread ownership.**
   Offload filesystem scans, FFmpeg/OpenCV decoding, thumbnail generation, SQLite bulk/probe work, and AI inference to background workers (`self.executor`, `self.io_executor`, `PreviewIO`, `PanelInfoIO`, `folder-preview-worker`) or child processes (`seedvr2_worker_host`, `spandrel_worker_host`). Keep all Tk widget mutations and libVLC calls (`media_new_path`, `set_hwnd`, `play`, `set_media`) on the Tk main thread, and all Pyglet/OpenGL calls on the `pyglet-worker` thread. Never call raw `Thread.start()` on UI click paths without `tk_font_gc_fix.install()` / `tk_font_gc_fix.spawn()` (avoids the `tkinter.font.Font.__del__` deadlock). Never block a worker thread on `Event.wait()` for a modal Tk dialog scheduled via `after(0, ...)`.

2. **Guarantee deterministic teardown of VLC, OpenGL, subprocesses, and Windows file handles.**
   Before switching, deleting, moving, or closing media: detach the VLC HWND (`embed_vlc_window(player, 0)`), stop VLC off the Tk thread without pumping `Tk.update()`, and call `player.set_media(None)` followed by `media.release()` so Windows closes file locks. Always load PIL images via `with Image.open(...)`, `.load()`, and `.copy()`. Drain subprocess `stderr` pipes on a daemon thread, terminate GPU child trees with `kill_process_tree()` (`taskkill /F /T /PID`), cancel scheduled `after()` callbacks, stop `pynput` listeners, and never `join()` a `watchdog.Observer` on the Tk thread.

3. **Core must start and operate cleanly with zero optional plugins or AI packs.**
   `app/plugins/`, `VibePlayer-autotag-gpu-pack*.zip`, `tools/rife/`, `seedvr2_runner/`, `models/`, and Topaz Photo AI are optional extensions. Heavy ML/CUDA imports stay lazy; missing runtimes or weights must surface clear status/error dialogs without breaking browsing, playback, timeline, image viewing, or database operations.

4. **No speculative abstractions, wrapper layers, or blind deletion of legacy-named modules.**
   Verify all callers before removing or consolidating modules. `app/vtp_mixin_legacy_drag.py` owns all active Ctrl+C/X/V file clipboard and tree-scroll handlers; `app/video_merge.py` exports shared FFmpeg filter, codec, and progress helpers consumed by convert, crop, timeline export, and RIFE. Preserve the frozen PyInstaller flat layout (`contents_directory='.'`) and the existing `app_paths.install_root()` vs `app/` CWD path contracts.

5. **Explain multi-file changes before editing and preserve packaging invariants.**
   Before executing a multi-file change, state the affected files, interfaces, and PyInstaller impacts. Any Python module imported only from `app/plugins/**/*.py` (shipped in `_datas`, not analyzed by PyInstaller) must be listed in `VibePlayer.spec` `hiddenimports`. Any helper script executed directly by an external runner `.venv` must be shipped on disk in `_datas`.

6. **Write dry English docstrings and comments focused on *why*.**
   Document invariants, Windows/DPI/Tk/VLC/OpenGL/CUDA workarounds, and non-obvious failure modes in plain, factual English. Do not restate obvious syntax and do not introduce non-English comments or user-facing strings.

## Publish & build hygiene boundary

The following artifacts must never be committed to git or shipped in public release ZIPs (`VibePlayer-base.zip`, `VibePlayer-autotag-gpu-pack.zip` / `.partNN.zip`, `VibePlayer-rife-pack.zip`, PyInstaller `dist/VibePlayer`, or Pinokio installs), matching `.gitignore`, `VibePlayer.spec`, `scripts/split_release.py`, `scripts/verify_release_bundle.py`, and `check_build.py`:

- **SQLite databases and journals:** `*.db`, `*.db-wal`, `*.db-shm`, `*.sqlite`, `*.sqlite3` (e.g., `app/catalog.db`).
- **Local JSON configs, state, and sidecars:** `*.json` (`app/settings.json`, `app/settings_autotag.json`, `app/recent_directories.json`, `app/folder_favorites.json`, `app/folder_scroll_state.json`, `app/virtual_folders.json`, `app/tree_state.json`, `app/catalog_stats_cache.json`, `app/demo_texts.json`, and media sidecars `*_bookmarks.json`, `*_segments.json`). Third-party runtime JSONs bundled inside installed libraries (e.g., `open_clip/model_configs/*.json` in `dist/VibePlayer`) are distinct and required at runtime.
- **Local caches and bookmark stores:** `thumbnail_cache/`, `bookmarks/`, `app/tag_engine/cache_*.pkl`.
- **Logs, crash dumps, profiling outputs, and local launchers:** `*.log`, `*.log.*`, `app/app.log`, `app/app.fault.log`, `crash.log`, `vlc-log.txt`, `install_log.txt`, `startup_errors.txt`, `trace start.txt`, `update.txt`, `run_debug.bat`, `*.prof`, `profiling/local/`, `profiling/*_tottime.txt`, `profiling/*_cumtime.txt`, `app/*_cprofile.txt`, `app/profile_paths_*.txt`.
- **Environments, build outputs, external tools, runners, and AI weights:** `venv/`, `.venv/`, `env/`, `build/`, `dist/`, `tools/` (base release bundles only `tools/ffmpeg/bin`; `tools/rife/` is split into `VibePlayer-rife-pack.zip`), `models/`, `app/models/` (`*.pt`, `*.pth`, `*.onnx`, `*.engine`, `*.safetensors`, `*.ckpt` unless explicitly opted in via `VP_INCLUDE_LOCAL_MODELS=1`), `app/yolov8n.pt`, `seedvr2_runner/`, `seedvr2_runner_bitedance/`, `ComfyUI-SeedVR2_VideoUpscaler/`, `_polars_runtime_32/`, `_polars_runtime.pyd`.
- **Test media, registry exports, secrets, and machine-specific absolute paths:** personal media files, `*.reg`, `.env`, `.env.*`, and hardcoded developer paths (the dead benchmark functions in `app/video_thumbnail_player.py:6795-6834` contain legacy `c:\Images\...` paths and must not be replicated).

## What this project is (and is not)

- **Now:**
  - Core desktop media browser with pooled `tk.Canvas` virtual grid, wide-folder filmstrips, folder tree, favorites, scroll-position memory, virtual libraries, structured SQLite search, `tkinterdnd2` DnD, and Windows `CF_HDROP` clipboard (`app/video_thumbnail_player.py`, `app/vtp_virtual_grid.py`, `app/vtp_mixin_grid.py`, `app/vtp_mixin_dnd.py`, `app/vtp_mixin_legacy_drag.py`, `app/clipboard_file_list.py`, `app/folder_favorites.py`, `app/folder_scroll_state.py`, `app/virtual_folders.py`).
  - Windows per-user (`HKEY_CURRENT_USER`) file associations and lightweight Superfast Media Mode viewer launch (`app/main.py`, `register_file_associations.bat`, `unregister_file_associations.bat`).
  - `python-vlc` video player with A/B looping, repeat thread, bookmarks, playlist auto-advance, frame step, discrete playback speed (`0.2x`–`1.0x`), subtitle conversion, and muted Info Panel preview (`app/video_operations.py`, `app/bookmark_manager.py`, `app/playlist.py`, `app/info_panel.py`).
  - Multi-segment timeline editor, disk-cached thumbnail strips, and multi-video strip viewer (`app/timeline_bar_widget.py`, `app/timeline_manager.py`, `app/multi_timeline_viewer.py`).
  - OpenCV side-by-side video comparison, interactive video crop, FFmpeg convert/merge/export with shared encode presets (`app/opencv_video_clip.py`, `app/video_compare_dialog.py`, `app/video_crop_dialog.py`, `app/video_convert.py`, `app/video_merge.py`, `app/video_encode_settings.py`).
  - Still-image viewers (default Tk/Pillow `ImageViewerLegacy` and optional Pyglet/OpenGL `ImageViewerGPU`), PSD/PSB and Affinity embedded-PNG decoding, inline crop/rotate HUD, resize/canvas-size dialogs, dual-mode image compare, and batch image convert/rename (`app/image_operations.py`, `app/image_loader.py`, `app/image_crop_hud.py`, `app/image_resize_dialog.py`, `app/image_canvas_size_dialog.py`, `app/image_compare_dialog.py`, `app/batch_processing_dialog.py`).
  - Sidecar `.txt` caption editor with folder-wide find/replace, ComfyUI/A1111 prompt extractor with unified diff compare, and Catalog stats donut/disk usage (`app/caption_editor_widget.py`, `app/prompt_preview_widget.py`, `app/comfyui_prompt_extractor.py`, `app/text_find_bar.py`, `app/info_panel.py`).
  - Local AI autotagging via CLIP/OpenCLIP/YOLOv8 (`app/generate_tags_ilektra.py`, `app/plugins/clip_yolo_plugin.py`, `app/vtp_mixin_tagging.py`, `app/tag_engine/*.txt`).
  - Optional AI processing backends under `UpscaleBackend`: SeedVR2 (one-shot and persistent worker), Spandrel Fast Upscale (one-shot worker + in-process live preview), BiRefNet background removal, RIFE frame interpolation, and Topaz Photo AI CLI (`app/plugins/birefnet_plugin.py`, `app/plugins/upscalers/*.py`, `app/seedvr2_*.py`, `app/spandrel_*.py`, `app/birefnet_*.py`, `app/rife_*.py`, `app/topaz_*.py`).
  - PyInstaller split release build, Pinokio 1-click setup, and cProfile harness (`VibePlayer.spec`, `build_release.bat`, `scripts/*.py`, `pinokio.js`, `install.js`, `start.js`, `update.js`, `app/run_profiling.py`, `profiling/*`).

- **Not yet:**
  - Direct Alembic migrations (`alembic.ini` / `migrations/`); schema evolution currently relies on `dataset` auto-sync only.
  - Plugin enable/disable UI, persisted plugin state, or `on_unload`/`shutdown` lifecycle hooks.
  - Playlist JSON persistence (`app/playlist.py` is memory-only).
  - Virtual-grid rendering for search results and subtree scans (still on legacy widget-per-thumbnail grid).
  - `media_title` DB column (referenced in `_text_search_columns()` but never created).
  - User-facing Cancel controls for FFmpeg Export, Convert, Merge, and Crop dialogs.
  - Timeline `Settings (TODO)` menu command (`app/timeline_bar_widget.py:2044`).
  - `ImageViewerGPU` animation playback and inline crop HUD parity with `ImageViewerLegacy`.
  - VLC aspect-ratio / zoom controls (`video_set_aspect_ratio`, `video_set_scale`, `video_set_crop_geometry`).
  - Automated test suite and CI-enforced release hygiene (`check_build.py` is unhooked and exits `0`).
  - Frozen-build `topaz_pipeline` bundling (`VibePlayer.spec` omission) and `spandrel` bundle verification/split placement.
  - Honoring `TaggingSettings.number_of_passes` and reconciling `AppSettings.load()` with flat `app/settings_autotag.json`.
  - Full non-Windows feature parity (Windows registry file associations, `Open with`, `CF_HDROP`, DWM dark titlebar, `wmic`/`taskkill`, and Topaz discovery are Windows-specific).

- **Never:**
  - Heavy multi-track NLE video-editing bloat.
  - Cloud accounts, remote syncing, or telemetry.
  - Replacing the lightweight native desktop core with heavy web/Electron wrappers.

## Documentation map

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — Ground-truth module map, SQLite schema, caches, execution flows, concurrency model, plugin layer, and build pipeline.
- [docs/ROADMAP.md](docs/ROADMAP.md) — Code-verified status: completed subsystems, partial/fragile/legacy paths, bugs, `README.md` discrepancies, and open technical areas.
- [docs/PROBLEMS_AND_FIXES.md](docs/PROBLEMS_AND_FIXES.md) — Institutional memory of platform quirks, concurrency deadlocks, file-lock traps, and packaging workarounds.
- [README.md](README.md) — End-user overview and setup guide (note: see `docs/ROADMAP.md` for places where `README.md` lags behind `.py` source code).
