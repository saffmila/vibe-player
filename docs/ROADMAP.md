# Roadmap & Code-Verified Status — Vibe Player

All statuses below were verified directly against repository `.py` files, `VibePlayer.spec`, build/release scripts, and `profiling/*` scripts. Where `README.md` contradicts the source code, the source code is treated as ground truth and the discrepancy is recorded in Section 2.

---

## Completed and verified in code

- **Core desktop browser & virtual grid:** Pooled `tk.Canvas` virtual grid with modulo row recycling, wide-folder filmstrips with PNG mtime/source validation, folder tree with state persistence (`tree_state.json`), favorites (`folder_favorites.json`), LRU scroll memory (`folder_scroll_state.json`), virtual libraries (`virtual_folders.json`), recursive 2x2 folder previews on `folder-preview-worker`, structured/glob/dimension/file-size SQLite search, `tkinterdnd2` DnD, and Windows `CF_HDROP` clipboard (`app/video_thumbnail_player.py`, `app/vtp_virtual_grid.py`, `app/vtp_mixin_grid.py`, `app/vtp_mixin_dnd.py`, `app/vtp_mixin_legacy_drag.py`, `app/clipboard_file_list.py`).
- **Windows shell integration & Superfast Media Mode:** Per-user HKCU file associations (`--register-file-associations` / `--unregister-file-associations`), lightweight standalone viewer launch without loading the library DB/grid, and `open_library()` relaunch into the full app (`app/main.py`, `register_file_associations.bat`, `unregister_file_associations.bat`, `app/external_apps.py`).
- **VLC video playback:** Lazy libVLC initialization, Windows D3D11/DXVA2/D3D11VA (plus legacy MPEG D3D9/SW fallback) and non-Windows option stripping, `media_new_path` colon-in-filename handling, `pynput` global mouse queue pump, A/B looping, repeat, discrete speed (`0.2x`–`1.0x`), frame stepping, bookmark sidecars (`*_bookmarks.json`) and `BookmarkManager`, playlist auto-advance, muted embedded preview, and async stop/release teardown (`app/video_operations.py`, `app/bookmark_manager.py`, `app/playlist.py`).
- **Timeline & multi-timeline tools:** Multi-segment loop/cut editor, adaptive zoom, overview minimap, bookmark/subtitle/thumbnail markers, snapping/magnet, disk-cached thumbnail strips, and synchronized `MultiTimelineViewer` inside Info Panel ("Strips" mode) (`app/timeline_bar_widget.py`, `app/timeline_manager.py`, `app/multi_timeline_viewer.py`).
- **OpenCV compare/crop & FFmpeg convert/merge/export:** Fullscreen side-by-side `VideoCompareDialog`, interactive `VideoCropDialog`, shared `VideoEncodeSettingsPanel` with presets and Edit unlock, lossless/custom `VideoConvertDialog`, `VideoMergeDialog`, and Timeline Export with optional RIFE interpolation (`app/opencv_video_clip.py`, `app/video_compare_dialog.py`, `app/video_crop_dialog.py`, `app/video_encode_settings.py`, `app/video_convert.py`, `app/video_merge.py`).
- **Image viewers & editing:** Default Tk/Pillow `ImageViewerLegacy` (mipmaps, viewport tiling, animated GIF/WebP/PNG, prefetch cache, inline crop/rotate HUD), optional Pyglet/OpenGL `ImageViewerGPU` on dedicated `pyglet-worker` thread with 3 s startup fallback, PSD/PSB & Affinity embedded-PNG decoding, `ImageCompareDialog` (Side-by-Side & Split Slider), resize/canvas-size dialogs, and atomic batch convert/rename (`app/image_operations.py`, `app/image_loader.py`, `app/image_crop_hud.py`, `app/image_resize_dialog.py`, `app/image_canvas_size_dialog.py`, `app/image_compare_dialog.py`, `app/batch_processing_dialog.py`).
- **Captions, prompts & Info Panel:** Sidecar `.txt` caption editor with folder-wide Find/Replace and DnD sidecar transfer, ComfyUI/A1111 prompt extractor with unified diff Compare mode, 6-tab Info Panel (`Preview`, `General`+Database, `Tags`, `EXIF`, `Video`, `Catalog` donut/disk usage) (`app/caption_editor_widget.py`, `app/prompt_preview_widget.py`, `app/comfyui_prompt_extractor.py`, `app/text_find_bar.py`, `app/info_panel.py`).
- **Local AI autotagging:** `ClipYoloPlugin` + `generate_tags_ilektra.py` (CLIP/OpenCLIP + YOLOv8, 3-pass tiling/voting, 3-frame video sampling, CUDA preflight, `app/tag_engine/*.txt` vocabularies, SQLite keyword writes) (`app/vtp_mixin_tagging.py`, `app/plugins/clip_yolo_plugin.py`, `app/generate_tags_ilektra.py`).
- **Optional AI processing backends:** SeedVR2 (one-shot & persistent worker, runner/weights installers, audio remux, optional FFV1->RIFE chain), Spandrel Fast Upscale (one-shot killable worker, presets, SHA-256 curated downloads, live split preview), BiRefNet background removal (in-process FP32, mask post-processing, cancelable CUDA/dep installers), RIFE frame interpolation (in-app installer + FFmpeg/ncnn pipeline), and Topaz Photo AI CLI integration (`app/plugins/birefnet_plugin.py`, `app/plugins/upscalers/*.py`, `app/seedvr2_*.py`, `app/spandrel_*.py`, `app/birefnet_*.py`, `app/rife_*.py`, `app/topaz_*.py`).
- **Build, Pinokio & profiling infrastructure:** PyInstaller split-release pipeline (`VibePlayer.spec`, `build_release.bat`, `scripts/verify_release_bundle.py`, `scripts/split_release.py`, `scripts/fetch_rife_ncnn.py`, `scripts/pack_rife_optional.py`), Pinokio 1-click setup (`pinokio.js`, `install.js`, `start.js`, `update.js`, `install_ffmpeg.ps1`), and 13-mode profiling harness (`app/run_profiling.py`, `profiling/*`).

---

## Implemented — partial, fragile, or legacy paths

### Dead / dormant files and unused dependencies

- `app/image_operations_legacy.py` — 12-line re-export shim with 0 imports/references anywhere in the repository.
- `app/demo_tools.py` — dormant; `app/demo_texts.json` is absent so `enabled` is always `False`, leaving 7 no-op `_demo_toast()` call sites.
- `app/vibe_player.ico` — duplicate of `app/icons/vibe_player.ico` (spec and runtime use `app/icons/vibe_player.ico`).
- Unused/dead/transitive `requirements.txt` entries:
  - Truly unused: `CTkListbox==0.3`, `pycocotools`, `scipy`.
  - Dead direct import: `chardet==5.2.0` (imported in `app/video_operations.py:15`; sole call at line 4506 is commented out).
  - Unimported in `app/`: `torchaudio==2.9.1`, `dill>=0.4.1` (only referenced in installers/spec/verify).
  - Transitive-only: `alembic==1.13.1` (no `alembic.ini` or migrations; required internally by `dataset==2.0.0`).
  - Dynamic/remote-code only: `einops`, `kornia` (imported by BiRefNet `trust_remote_code`; `einops` also used by `spandrel`).
- Notable dead/broken methods inside live modules:
  - `app/video_thumbnail_player.py`: `catalog_file_info` (L4871, nonexistent `self.db.insert_file`), `get_full_pathOld` (L6222), `get_selected_thumbnail_path` (L5091, compares path string to canvas item ID), `auto_tag_with_plugin` (L1202), `estimate_thumbnail_creation_time`, `measure_time_for_thumbnail`, `contains_thumbnails`, `set_active_player`, unreachable `Thread.start()` after `return "break"` (L6278), broken harnesses `launch_only` / `profile_visible_thumbnails` / `profile_grid_render` (L6795-6834, pass `ctk.CTk()` root and hardcode `c:\Images\...`), unused `import sqlite3` (L98) and `self.gui_render_queue` (L523).
  - `app/vtp_mixin_grid.py`: legacy folder-browsing methods (`_queue_visible_thumbnails`, `_worker_generate_all_thumbnails`, `_start_progressive_render`, `_render_remaining`, `_render_all_at_once`, `_on_scroll`, `load_next_thumbnail_batch`, `process_virtual_library`, `process_directory_contents`, `display_visible_thumbnails`, `_load_remaining_v2`, `_create_empty_folder_strip`, `display_search_results`), `adjust_info_panel_height` indented after `return None` (L4782).
  - `app/video_operations.py`: `load_iconsOld`, `safe_switch_videoOld`, `convert_subtitle_preserved`, `configure_buttons_with_icons`, misplaced `remove_bookmark_at` (L2240, references `TimelineBarWidget` attributes), `skip_next_in_playlist`, `skip_previous_in_playlist`, no-op `on_resize`.
  - `app/timeline_bar_widget.py`: `update_info_toolbarOld`, `redraw_timelineOld`, `draw_markers`, `get_snap_times`, `on_thumb_click_event`, `on_thumb_click`, `on_timeline_drag`, `toggle_snap_type`, `_delayed_seek`, `get_closest_marker`, `set_video_window`, `Settings (TODO)` menu item (L2044, no command), unused `import cv2`.
  - `app/file_operations.py`: `create_video_thumbnailOld`, commented `capture_frame`, `probe_video_display_rotation`, `get_file_info`.
  - `app/database.py`: `update_cache_statusOld`, `get_all_entries`.
  - `app/info_panel.py:18`: unused module-level `db = Database()` executed at import time.
  - `app/gui_elements.py`: `build_edit_menuOld`, `list_audio_devices`, `update_vlc_settings`, `add_hover_effect`, `show_menu_popup`.
  - `app/vtp_mixin_preferences.py`: `apply_treeview_theme`, `ensure_info_panel_container`, `set_thumbnail_format`.
  - `app/image_edit_guard.py`: `confirm_discard_image_edit`.
  - `app/external_apps.py`: `_friendly_name_cache`, `clear_association_cache`, unused constants.
  - `app/comfyui_prompt_extractor.py`: `clear_prompt_cache`.
  - `app/generate_tags_ilektra.py`: `vit_model`/`vit_preprocess`/`global_feats`/`detail_feats`/`TAGS_JSON_PATH`, `SAVE_TO_IMAGE_METADATA=False`, `NORMALIZE_MAIN_SUB=False`, CLI `generate_tags_for_folder()`.
  - `app/seedvr2_config.py` / `seedvr2_plugin.py`: `ensure_bytedance_ckpts_link`, `find_inference_cli`, rejected ByteDance branch in `detect_runner`, `_is_gpu_pack_missing_error`, `prepare_prescaled_media`.
  - `app/upscale_dialog.py`: `_save_paths_only`. `app/birefnet_config.py`: `WEIGHTS_MISSING_MESSAGE`. `app/spandrel_preview_window.py`: `set_compare_mode`.

### Confirmed bugs and fragile runtime paths

- **Database (`app/database.py`):**
  - **Silent keyword loss:** `add_entry()` (L167-180) inserts `new_row` without `"id"` and caches that `id`-less dict in `_entry_cache`. Subsequent `update_keywords()` (L320-335) calls `self.table.update(record, ["id"])`, generating `WHERE id IS NULL` (0 rows updated in SQLite) while mutating the in-memory dict.
  - `remove_duplicates_from_db` (L431) lacks `@staticmethod`, uses CWD-relative `"catalog.db"`, normalizes without `abspath`/`NFC`, and does not clear live caches.
  - `update_rating()` (L251) uses `update` instead of `upsert` (drops ratings for unindexed files).
  - `update_folder_path()` (L283-305) does not escape `%`/`_` in `LIKE` prefix and does not update `_cached_paths_set`.
  - `_entry_cache` and `_cached_paths_set` have no locks despite concurrent access from ~32+ workers.
  - `vtp_mixin_dnd._sync_db_after_copy_move` bypasses `Database` methods and skips `_cached_paths_set`.
- **Core UI & Preferences (`app/vtp_mixin_grid.py`, `app/video_thumbnail_player.py`, `app/gui_elements.py`):**
  - `_format_thumb_duration` (`app/vtp_mixin_grid.py:5893`) is missing `@staticmethod`; calling `self._format_thumb_duration(duration)` raises `TypeError`, swallowed in VGrid `except Exception: parts = []`, dropping metadata lines from video captions when duration display is enabled.
  - `set_wide_folder_preview_count` / `_refresh_wide_folder_strips` (`app/vtp_mixin_grid.py:1779, 1826`) call `self.memory_cache.clear()` on a `bool`.
  - `debug_selected_thumbnail` (0 args) and `on_thumbnail_enter_key` (`(self, event)`) are called with an extra path argument (`TypeError`).
  - `run_plugin_by_name("timelinebar_plugin")` (`app/video_thumbnail_player.py:3868-3880, 4068`) looks up `"timelinebar_plugin"` instead of `"plugins.timelinebar_plugin"`, always returning `None`.
  - `_update_status` thread (`app/video_thumbnail_player.py:2396-2441`) reassigns `self.selected_thumbnails` without a lock.
  - `save_preferences()` (`app/gui_elements.py:3117-3142, 3750-3763, 3847-3874`) ignores local `audio_device_var` and `thumbnail_size_var` parameters (changes silently lost); `build_view_menu` (L1370-1378) uses invalid radiobutton variables; `thumbnail_size_dropdown` lists `"460x320"` vs `"480x360"` elsewhere.
  - `vtp_mixin_grid.py:5192`: the `if self.plugin_manager.plugins or upscale_plugins:` guard wraps only `menu.add_separator()`, leaving AI menu items shown even with 0 plugins (graceful error on click).
  - `view_catalog` (`app/vtp_mixin_grid.py:7755`) starts a non-daemon thread.
- **Video & Timeline (`app/video_operations.py`, `app/timeline_bar_widget.py`, `app/timeline_manager.py`, `app/playlist.py`, `app/video_compare_dialog.py`):**
  - `VideoPlayer.on_panel_resize()` (L1247) calls nonexistent `self.show_placeholder()`.
  - `toggle_repeat()` / `monitor_video()` (L2641-2680) lack thread deduplication, teardown/None checks, and `duration > 0` guard.
  - `convert_subtitle_to_utf8_no_bom()` leaks `NamedTemporaryFile(delete=False)` paths (never deleted in `cleanup()`), hardcodes `windows-1250`, and retains stray `print()` calls.
  - `get_gpu_vendor()` runs `wmic` without `startupinfo` / `CREATE_NO_WINDOW` (console flash; `wmic` deprecated/removed on newer Windows 11).
  - `VideoPlayer.apply_preferences()` overwrites `self.instance`/`self.player` without releasing previous handles.
  - `toggle_mute`, `rewind_to_start`, `rewind_to_end`, `set_loop_start_from_timeline`, `set_loop_end_from_timeline` lack `None` guards.
  - Fullscreen starts a duplicate `pynput.mouse.Listener` (`self.listener`) alongside `self.global_listener`.
  - Timeline Export (`app/timeline_bar_widget.py:2513-2597`) omits `video_merge.transform_input_args()` and `baked_video_output_args()`, risking double-rotation on rotated source videos.
  - `TimelineManager` (`app/timeline_manager.py`): DB duration cache is dead (`self.controller` is never set); `capture_method` / `set_capture_method` are ignored.
  - `TimelineBarWidget._reload_thumbnail_strip()` drops rapid video switches while `worker_thread` is alive and `thumb_queue` has no generation token.
  - Lossless merged export (`app/timeline_bar_widget.py:2934-2960`) appends failed segment paths without checking `_convert_worker_lossless` errors.
  - `PlaylistManager` (`app/playlist.py`) has no JSON persistence despite its docstring and `import json`; `add_files_dialog` restricts extensions to 4 formats instead of `VIDEO_FORMATS`.
  - `VideoCompareDialog._tick()` (L1173-1177) still seeks Target to Reference time even when `Sync` is unchecked.
  - Off-main-thread `after(0, ...)` calls without `winfo_exists()` / teardown guards in `video_operations.py:4769`, `multi_timeline_viewer.py:341`, and `video_compare_dialog.py:900`.
- **Image viewer, file ops & batch (`app/image_operations.py`, `app/file_operations.py`, `app/image_crop_hud.py`, `app/image_resize_dialog.py`, `app/batch_processing_dialog.py`):**
  - `ImageViewerGPU` lacks animation playback, crop HUD, and `win32clipboard` DIB fallback; reads/mutates `self.original_image` and calls `self.window.set_caption()` across threads without locking/dispatch.
  - Save As in both image viewers calls `self.original_image.save(save_path)` directly (crashes RGBA -> JPEG, truncates animated GIF/WebP).
  - Inconsistent EXIF orientation: `get_pil_image_size(apply_exif=True)`, `create_image_thumbnail`, and `InfoPanelFrame.show_image_preview` transpose; `load_pil_image` / `load_pil_frames` do not (viewers, compare, resize, canvas, batch show/edit raw orientation).
  - `create_video_thumbnail` disk-cache hit (`app/file_operations.py:817`) opens cached JPEG without `with`/`.load()` (handle leak); `thumbnail_cache` memory cache ignores `thumbnail_size`.
  - `save_recent_directories()` (`app/file_operations.py:591`) overwrites the entire `settings_file` JSON with only `recent_directories`.
  - `CropModeController._save_frames`, `resize_image_file`, and `canvas_size_image_file` write non-atomically with quality/lossless downgrades (no WebP `prefer_lossless` check).
  - Context-menu Delete in image viewer bypasses `_confirm_leave_edit_for_navigation()`; `draw_zoom_overlay` uses `bbox` instead of `_tile_meta` during viewport-tile zoom.
  - `BatchProcessDialog` Canvas hint reads `"Image is centered."` despite 3x3 `AnchorGridWidget`; custom hex input silently falls back to black; `apply_rename_pattern` `used_index` branch is a no-op.
  - `comfyui_prompt_extractor.py:276-291` returns early on `minimax`/`wan`/`kling` nodes before checking later nodes for checkpoint/negative prompt.
- **AI tagging & processing backends:**
  - `app/tag_engine/cache_CLIP_F_SUPER_AGGRESSIVE.pkl` (local generated cache) serializes CUDA `HalfStorage` on `cuda:0` (fails on CPU-only machines without `map_location`); `load_candidate_tags()` does not skip `#` header lines, embedding headers like `# People` as literal candidate tags.
  - `generate_tags_ilektra.py`: `_cached_clip_model`/`_cached_clip_processor` are not keyed by `engine` (switching `CLIP`<->`VIT` without restart crashes); `load_image()` returning `None` crashes `precompute_splits()`; `get_device()` selects last CUDA GPU (`cuda:{count-1}`); `settings.number_of_passes` is ignored (`max_passes=3` hardcoded).
  - `app/plugins/clip_yolo_plugin.py:10`: appends `../../tag_engine` (repo root, missing) instead of `../tag_engine`.
  - `app/app_settings.py`: `TaggingSettings.save_to_json()` writes flat keys while `AppSettings.load()` expects keys nested under `"tagging": {}`.
  - `app/vtp_mixin_tagging.py`: `get_plugin_name_for_engine()` maps all engines to `"clip_yolo_plugin"`; `auto_tag_with_plugin_from_file` / standalone `auto_tag_video_with_plugin` have incomplete `stop_requested` / stop-callback wiring.
  - `app/seedvr2_worker_host.py:163-190, 257-281`: `_read_event(timeout_s=0.75)` spawns a new `readline()` daemon thread every 0.75 s on timeout, leaking threads and racing on stdout; `seedvr2_preview_hook.py:213` prints non-JSON noise to stdout.
  - `app/birefnet_dialog.py:935`: sets `"unload_after": True`, reloading BiRefNet weights on every batch image. Docstrings/UI advertise `"FP16 @ 1024"` while `birefnet_pipeline.py:155-158` forces FP32. `birefnet_weights_setup.py` docstring claims `"no huggingface_hub required"` while `download_recommended_weights()` imports it.
  - `app/fast_upscale_dialog.py` / `app/spandrel_preview_window.py` / `app/spandrel_pipeline.py`: preview close never calls `unload_model()`; `shutdown_seedvr2_worker_host()` inside `spandrel_pipeline.py:488-495` is a no-op inside the `spandrel_worker` child process.
  - `app/vtp_mixin_upscale.py`: `start_fast_upscale_batch` formats `0.0..1.0` progress fractions as `{pct:.0f}%` (`0%`/`1%`); `error_code == "weights_missing"` at L46 shadows the Spandrel branch at L53; `start_upscale_batch` does not bind `progress.set_cancel_callback`.
  - `app/rife_pipeline.py` / `app/rife_setup.py`: `_run()` and `_run_rife_pass()` open `stdout=PIPE, stderr=PIPE` without draining them (deadlock risk on verbose output); `zf.extract()` lacks path-traversal sanitization; `rife_config._repo_root()` does not use `app_paths.install_root()`.
  - `app/topaz_pipeline.py`: HKCU registry patch can leak `winreg` handles on error and leaves user Autopilot scale modified after a hard crash; cancel is only checked per stdout line.
- **Packaging, hygiene & profiling:**
  - `VibePlayer.spec`: missing `topaz_pipeline` in `hiddenimports` (guaranteed `ModuleNotFoundError` in frozen builds). `spandrel` is absent from `hiddenimports`, `scripts/verify_release_bundle.py`, and `scripts/split_release.py` (stays in base ZIP instead of GPU pack, contradicting `spandrel_config.py:32`). `birefnet_*`, `topaz_*`, `spandrel_*` rely solely on transitive AST reachability.
  - `check_build.py`: not called by `build_release.bat`, never exits non-zero, and flags 151 legitimate files in `dist/VibePlayer` (`144` `open_clip/model_configs/*.json` + `7` `tag_engine/*.txt`).
  - `build_release.bat:24`: step counter prints `[1/4]` then `[2/5]`–`[5/5]`.
  - `profiling/run_profile_grid.bat` & `profiling/run_profile_switching.bat`: nested `cProfile` hijack where `run_profiling.py`'s inner `cProfile.Profile().enable()` silently overwrites `_profile_wrapper.py`'s outer profiler, leaving `profiling/profile_grid.prof` and `profiling/profile_switching.prof` with startup-only data.
  - `app/plugin_manager.py`: `load_plugins()` executes top-level imports for all plugins on an unlocked daemon thread; `get_upscale_plugin()` instantiates earlier upscale classes linearly until `instance.id == name`, defeating lazy loading.

### Partial migrations, duplicate helpers & unreferenced DB fields

- Search results and subtree scans still render on the legacy widget-per-thumbnail grid in `app/vtp_mixin_grid.py`.
- `app/vtp_mixin_legacy_drag.py` keeps parallel middle-mouse drag-and-drop wired alongside `tkinterdnd2`.
- `VideoMergeDialog` (`app/video_merge.py`) still uses legacy `CTkTabview` + 3 hardcoded presets instead of `VideoEncodeSettingsPanel`.
- Duplicated helpers across modules: dark Win32 titlebar (4+ sites), `_SUBPROCESS_STARTUPINFO` (4 sites), `_OPENCV_FRAGILE_VIDEO_EXTS` (3 sites), `_with_native_dialogs` (2 sites), `_bookmarks_for_storage` (2 sites), `_format_clock` (2 sites), `_get_local_ffprobe_path` / `_find_ffprobe` vs `file_operations.get_ffprobe_path`, FFmpeg progress loop (`timeline_bar_widget.py` vs `video_merge.py`), JPEG/alpha flatten & Pillow save logic (3 sites), BMP clipboard logic (3 sites), mipmap helpers (2 sites), `_after_save_as` (2 sites).
- Unreferenced DB field: `media_title` in `Database._text_search_columns()` (`app/database.py:838`).

### Discrepancies between `README.md` and actual code

| Topic | `README.md` | Actual code |
| --- | --- | --- |
| Portable release ZIP name | `VibePlayer.zip` (`README.md:14`) | `build_release.bat` + `scripts/split_release.py` produce `VibePlayer-base.zip`, `VibePlayer-autotag-gpu-pack.zip` (or `.partNN.zip`), and optional `VibePlayer-rife-pack.zip`. |
| Debug launcher | Lists `run_debug.bat` (`README.md:24`; also `install.bat:99`) | `run_debug.bat` is listed in `.gitignore:60` and is untracked / absent from a fresh clone. |
| Build audit claim | Claims `check_build.py` ensures every public release is clean (`README.md:61-65`) | `build_release.bat` never calls `check_build.py`; script exits `0` and flags 151 legitimate runtime files. |
| SeedVR2 menu path | `Right-click -> Upscale -> open Advanced` (`README.md:38`) | Context menu (`vtp_mixin_grid.py:5205-5227`) has submenu `Upscale -> Upscale…` (Spandrel) and `Upscale -> SeedVR 2…`. |
| SeedVR2 Python version | `Python 3.10–3.12 on PATH` (`README.md:39`) | `app/seedvr2_runner_setup.py:139` accepts **3.10–3.13** (preference order 3.12 > 3.11 > 3.10 > 3.13). |
| RIFE install flow | Manual ZIP extraction or `scripts/fetch_rife_ncnn.py` | In-app one-click **"Install RIFE pack…"** button also exists (`app/rife_dialog.py`, `app/rife_setup.py`). |
| Undocumented features | Covers VLC player, tagging, SeedVR2, RIFE only | Omits Spandrel Fast Upscale, Topaz Photo AI, BiRefNet background removal, `VibePlayer-autotag-gpu-pack*.zip`, Batch Convert/Rename, Caption Editor, ComfyUI/A1111 Prompt Preview & diff, Virtual Libraries, Multi-Timeline Viewer, Image/Video Compare, Crop/Resize/Canvas editors, and Superfast Media Mode. |

---

## Open technical areas

- **Concurrency & modal-dialog locking:** Six worker call sites still block on `threading.Event.wait()` while scheduling a modal `open_conflict_dialog` via `self.after(0, ...)` (`vtp_mixin_legacy_drag.py:32-47`, `vtp_mixin_dnd.py:1324-1356`, `vtp_mixin_grid.py:3416-3442`, `vtp_mixin_upscale.py:661-687`, `vtp_mixin_upscale.py:1078-1102`, `vtp_mixin_birefnet.py:568-595`). Shared mutable state (`selected_thumbnails`, `_entry_cache`, `_cached_paths_set`, `_vg_pending_gen`, `thumbnail_cache`, `PluginManager.plugins`/`upscale_plugins`) lacks synchronization.
- **Shutdown completeness:** `_teardown_and_destroy()` does not explicitly clean up active `VideoPlayer` / `info_panel.preview_player` VLC handles, image viewers, `executor` / `io_executor`, `Database`, or loaded BiRefNet weights.
- **Config/DB path consistency:** State files split between CWD-relative (`settings.json`, `recent_directories.json`, `folder_favorites.json`, `folder_scroll_state.json`, `virtual_folders.json`, `tree_state.json`, `Database.remove_duplicates_from_db`), `__file__`-relative (`Database.__init__`, `app/settings_autotag.json`, `app/catalog_stats_cache.json`), and `app_paths.install_root()` (`thumbnail_cache`, `models/`, `seedvr2_runner/`, `tools/`). `rife_config._repo_root()` also bypasses `install_root()`.
- **Verification & release gating:** No automated unit/integration test suite exists. `build_release.bat` verifies bundle contents (`verify_release_bundle.py`) but has no passing automated privacy/hygiene check (`check_build.py` needs exclusion tuning and non-zero exit code). Current local `dist/VibePlayer` may lag behind recent `spandrel_*`/`topaz_*` commits until rebuilt.
- **Plugin lifecycle & lazy loading:** `PluginManager` has no ready event, no `on_unload`/`shutdown` hook (worker teardown is hardcoded in `video_thumbnail_player.py`), eager top-level `exec_module` imports, and linear instantiation in `get_upscale_plugin()`.
- **Monolithic UI modules:** `app/vtp_mixin_grid.py` (9,684 LOC), `app/video_thumbnail_player.py` (6,834 LOC), `app/video_operations.py` (5,971 LOC), `app/timeline_bar_widget.py` (5,339 LOC), `app/gui_elements.py` (5,146 LOC), and `app/image_operations.py` (3,958 LOC) concentrate UI layout, threading, I/O, and dead legacy paths in single files, making localized refactoring and review error-prone.
