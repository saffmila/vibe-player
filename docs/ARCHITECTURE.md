# Architecture — Vibe Player

Ground-truth system map verified directly against repository source files, PyInstaller specs, and scripts.

> Scope note on rendering stacks: **Pyglet/OpenGL** is used strictly for the optional GPU still-image viewer (`ImageViewerGPU` in `app/image_operations.py`), not for video playback. Video playback uses **`python-vlc`** (`app/video_operations.py`) and silent **`cv2.VideoCapture`** (`app/opencv_video_clip.py`, `app/video_compare_dialog.py`, `app/video_crop_dialog.py`).

---

## 1. Module map

All 113 tracked `.py` files, tracked data/asset directories, build/release scripts, Pinokio manifests, and profiling scripts are listed below. There is **no** database migration directory (`alembic/` or `migrations/`) and no `alembic.ini` in the repository.

### Entry point, logging, diagnostics & shared utilities

| File / Path | Responsibility |
| --- | --- |
| `app/main.py` | Process entry point: frozen-helper dispatch (`--vibe-splash`, `--vibe-spandrel-job`), logging & `faulthandler` setup (`app.fault.log`), `SIGBREAK` handler, HKCU file-association CLI, Superfast Media Mode (`_FastVideoController`, `_run_superfast_image`, `_run_superfast_video`), and full `run_application()`. |
| `app/app_paths.py` | Writable install-root resolver (`install_root()`, `default_thumbnail_cache_dir()`): executable directory when frozen, repository root when running from source. |
| `app/app_settings.py` | Dataclasses `TaggingSettings` (flat JSON at `app/settings_autotag.json`, fallback repo root) and `AppSettings` (nested schema expecting `"tagging": {}`). |
| `app/logging_setup.py` | Rotating file logger (`app/app.log`, `SafeRotatingFileHandler` surviving `WinError 32`), `SafeStreamHandler`, and `StreamToLogger` stdout/stderr redirection (`fileno()` returns `-1`). |
| `app/log_window.py` | `LogWindow(tk.Toplevel)` debug console tailing `app.log` via periodic `after(500, ...)` polling. |
| `app/ui_hang_watchdog.py` | Daemon thread `UIHangWatchdog` checking a 500 ms Tk heartbeat against an 8.0 s threshold (skipped while LMB is held) and dumping all thread stacks to `app/app.fault.log`. |
| `app/tk_font_gc_fix.py` | Patches `tkinter.font.Font.__del__` to queue off-thread Tcl font deletes for UI-thread draining (`500 ms`) and provides the pre-warmed 2-worker `UiSpawn` pool (`spawn()`). |
| `app/splash_image.py` | Borderless topmost `tk.Tk` splash subprocess invoked standalone or via `VibePlayer.exe --vibe-splash <image_path>`. |
| `app/debug_overlay.py` | Floating semi-transparent `DebugOverlay` (`Ctrl+D` / `F9` / `Shift+F9`) polling `psutil` CPU/RAM every 1000 ms. Cache counters are stale (`update_cache_stats` uncalled; `total_threads` stays `0`). |
| `app/demo_tools.py` | **DORMANT** — Optional `DemoNotifier` recording toast loading `app/demo_texts.json`; permanently disabled when absent, though 7 `_demo_toast()` call sites remain. |
| `app/promo_banner.py` | `<Configure>`-resized 976x132 PNG promo strips on `tk.Canvas` (`attach_promo_strip`, `sync_promo_strip`) used by SeedVR2, RIFE, BiRefNet, Fast Upscale, and Topaz dialogs. |
| `app/dark_dialogs.py` | Dark CustomTkinter drop-in monkey-patch for `tkinter.messagebox` (`install_dark_messagebox()`) and Win32 DWM dark titlebar helper (`_apply_windows_immersive_dark_titlebar`). |
| `app/hotkeys.py` | `DEFAULT_HOTKEYS`, help-only `DOCUMENTED_EXTRA_HOTKEYS`, `HOTKEY_HELP_SECTIONS`, `HOTKEY_LABELS`, and menu accelerator formatters. |
| `app/clipboard_file_list.py` | Windows `CF_HDROP` + `Preferred DropEffect` (`DROPEFFECT_COPY`/`DROPEFFECT_MOVE`) clipboard I/O via `pywin32`, with auto-clearing in-process fallback. |
| `app/vtp_constants.py` | Shared extension tuples `VIDEO_FORMATS` (15 exts), `IMAGE_FORMATS` (16 exts), and `_PREVIEW_SKIP_SUBDIRS` / `preview_skip_subdir()`. |
| `app/utils.py` | `Tooltip`, singleton `ThumbnailCache` (`RLock`-guarded, `OrderedDict` LRU-bounded `maxsize=2500`, size-aware, `(mtime_ns, size)` fingerprints with `verify_stat=False` UI fast path and `discard_path()`), `get_video_size()` (`ffprobe` + OpenCV fallback), `create_menu()`, `extract_video_info()` (`pymediainfo`), and `parse_srt_file()`. |

### Core browser window, mixins, grid & UI shell

| File / Path | Responsibility |
| --- | --- |
| `app/video_thumbnail_player.py` | Root `VideoThumbnailPlayer` class (`dnd.TkinterDnD.Tk` + 9 mixins), module-import splash/`crash.log`/DPI setup, folder tree, global hotkeys, delete/rename/folder ops, virtual libraries, subtree scan, status-bar polling, bottom-panel mode switching, and shutdown. Contains dead/broken methods (`catalog_file_info`, `get_full_pathOld`, `auto_tag_with_plugin`, `get_selected_thumbnail_path`, hardcoded `launch_only`/`profile_*` harnesses). |
| `app/vtp_virtual_grid.py` | `VtpVirtualGridMixin`: pooled `tk.Canvas.create_window` virtual-scroll grid (standard cells + wide-folder filmstrips), modulo row recycling, `_vg_gen_queue` (limit 6), `folder-preview-worker` 2x2 BFS, `vg-meta-probe`, and surgical in-place rename/remove. |
| `app/vtp_mixin_grid.py` | `VtpGridMixin` & `_BookmarkSeekProxy`: folder load pipeline (`display_thumbnails` -> `io_executor`), search results (legacy grid), selection/navigation, thumbnail RMB context menu, batch/edit/compare/crop/convert entry points, wide-folder PNG generator, DPI/Treeview scaling, keyword/rating editors, and `tree_state.json` persistence. Retains extensive dead legacy folder-browsing methods. |
| `app/vtp_mixin_dnd.py` | `VtpDndMixin`: `tkinterdnd2` drag-source/drop-target bindings on `canvas` and `tree`, anti-micro-shake gates, synchronous tree edge autoscroll, external drag-out reconciliation, virtual-library drops, caption sidecar transfer, and post-op DB/cache sync. `_dnd_parse_paths` is also imported by `playlist.py` and `video_operations.py`. |
| `app/vtp_mixin_legacy_drag.py` | **MIXED (LEGACY B2 DRAG + ACTIVE CLIPBOARD/TREE-SCROLL)** — `VtpLegacyDragMixin`: parallel middle-mouse drag-and-drop (still bound on `tree`, VGrid standard slots, and `bind_canvas_events`), plus all active `Ctrl+C`/`Ctrl+X`/`Ctrl+V` clipboard handlers and `on_tree_scrollbar` / `refresh_tree_coordinates`. Do not delete blindly. |
| `app/vtp_mixin_window_layout.py` | `DirectoryChangeHandler` & `VtpWindowLayoutMixin`: two-phase `initialize_gui_content`, catalog stats panel (`app/catalog_stats_cache.json`) + 20 s idle disk scan, DPI query, `tk.PanedWindow` slave repair, sash restoration, fullscreen toggle, and debounced `watchdog` observer lifecycle. |
| `app/vtp_mixin_preferences.py` | `VtpPreferencesMixin`: `settings.json` loading, legacy cache/SeedVR2 path migration, panel state restoration, Preferences/AutoTag dialog launchers, and `Database.remove_duplicates_from_db("catalog.db")`. Contains dead `apply_treeview_theme`, `ensure_info_panel_container`, `set_thumbnail_format`. |
| `app/vtp_mixin_tagging.py` | `VtpTaggingMixin`: single-image, 3-frame video, and recursive-folder AI autotagging orchestration with CUDA preflight (`_ensure_autotag_runtime`). `auto_tag_with_plugin_from_file` is unused. |
| `app/vtp_mixin_upscale.py` | `VtpUpscaleMixin`: orchestrates SeedVR2 (incl. optional FFV1->RIFE chain), RIFE, Spandrel Fast Upscale + favorites/model download, Topaz Photo AI + favorites, and favorites menu population. |
| `app/vtp_mixin_birefnet.py` | `VtpBirefnetMixin`: shared app-process PyTorch CUDA + `einops`/`kornia` preflight and cancelable pip installer (`ensure_app_torch_cuda`, `ensure_birefnet_ready`), plus batch BiRefNet execution and relaunch helper. |
| `app/gui_elements.py` | `TogglePanelFrame`, `ConflictDialog`, `FileOpProgressDialog`, `CTkFlatContextMenu`, top menus, toolbar, Preferences window (`save_preferences`), Search window, Hotkeys help, About dialog, rating color/HUD helpers, and AutoTag settings window. Contains dead `build_edit_menuOld`, `list_audio_devices`, `update_vlc_settings`, `add_hover_effect`, `show_menu_popup`. |
| `app/statusbar.py` | `StatusBar(ctk.CTkFrame)`: action/status text, inline action button, Stop button (`stop_scan_flag`), determinate progress bar, collapsible Thumbnail Time slider (`1..95%`), and non-recursive directory/selection counting. |
| `app/info_panel.py` | `InfoPanelFrame` (tabs: `Preview`, `General`+Database, `Tags`, `EXIF`, `Video`, `Catalog` donut/disk usage) and dedicated `PreviewIO` thread. |
| `app/folder_favorites.py` | Pinned folder bookmarks persisted in CWD `folder_favorites.json`, `FolderFavoritesManager` organize window, and Favorites menu builders. |
| `app/folder_scroll_state.py` | LRU-ordered (`MAX_SCROLL_ENTRIES = 300`) per-folder Tk `yview` fraction persistence in CWD `folder_scroll_state.json`. |
| `app/virtual_folders.py` | CRUD helpers for named file-path collections persisted in CWD `virtual_folders.json`. |
| `app/external_apps.py` | Windows `AssocQueryStringW` + `winreg` "Open with" enumerator, custom apps persisted in CWD `settings.json` (`external_apps`), detached launchers, lazy Tk cascade/flat menu builders, and `ManageExternalAppsDialog`. |

### Video playback, timeline, bookmarks & FFmpeg/OpenCV processing

| File / Path | Responsibility |
| --- | --- |
| `app/video_operations.py` | `VideoPlayer` (standalone `CTkToplevel` and embedded `tk.Frame`), `_build_vlc_options`, `prewarm_vlc_instance`, `embed_vlc_window`, async stop/release helpers (`_vlc_stop_with_timeout`, `_vlc_release_chain_in_background`), `get_gpu_vendor()`, and `get_audio_devices()`. Contains dead `*Old` methods, misplaced `remove_bookmark_at`, and unused `chardet`/`PlaylistManager` imports. |
| `app/timeline_bar_widget.py` | `TimelineBarWidget` (multi-segment loop/cut editor, filmstrip thumbnails, overview minimap, markers, snapping/magnet, FFmpeg/RIFE export workers) and `VideoExportDialog`. Contains dead `*Old` methods, unused `cv2` import, and dead `Settings (TODO)` menu item. |
| `app/timeline_manager.py` | `TimelineManager`: disk-cached timeline strip thumbnail extraction (FFmpeg for `_OPENCV_FRAGILE_VIDEO_EXTS`, OpenCV otherwise) and duration lookup. `controller` DB duration cache and `capture_method` / `set_capture_method` are dead/ignored. |
| `app/multi_timeline_viewer.py` | `MultiTimelineViewer(ctk.CTkFrame)`: stacked multi-video thumbnail strips with synchronized horizontal scrolling inside Info Panel `Preview` ("Strips" mode). |
| `app/bookmark_manager.py` | `BookmarkManager(CTkToplevel)`: filterable, color-coded time-bookmark window with 500 ms playback polling and custom hex color validation helpers. |
| `app/playlist.py` | `PlaylistManager(CTkToplevel)`: memory-only playlist window (`tk.Listbox`, DnD copy drop, A-Z/Z-A/Shuffle sort, auto-advance target). Docstring claims persistence and `import json` is unused. |
| `app/opencv_video_clip.py` | `OpenCvClip`: silent `cv2.VideoCapture` wrapper (`CAP_FFMPEG`, `VIDEO_ACCELERATION_ANY`, fallback default) with sequential forward-stepping (`<= 45` frames). |
| `app/video_compare_dialog.py` | `VideoCompareDialog`: fullscreen side-by-side OpenCV comparison (Fit/1:1, 1x–8x zoom, synced wall-clock playback, 2-worker `_paint_pool` 2-pass resize). |
| `app/video_crop_dialog.py` | `VideoCropDialog` & `_CropFrameHost`: interactive `OpenCvClip` scrubber hosting `image_crop_hud.CropModeController`, exporting via `video_convert._convert_custom`. |
| `app/video_encode_settings.py` | Shared `VideoEncodeSettingsPanel` (`ENCODE_PRESETS`, Edit unlock, session `_last_manual_settings`, rotate/flip, optional RIFE toggle) used by export, convert, crop, batch, and RIFE dialogs. |
| `app/video_convert.py` | `VideoConvertDialog`, `_probe_source_props()`, and single/batch FFmpeg conversion workers (`_convert_lossless`, `_convert_custom`, `_convert_batch_worker`). |
| `app/video_merge.py` | `VideoMergeDialog` (legacy `CTkTabview` UI) and shared FFmpeg library (`_custom_video_filter`, `_custom_codec_args`, `_custom_audio_args`, `transform_input_args`, `baked_video_output_args`, `_has_audio_stream`, `_run_ffmpeg_with_progress`). |

### Image viewing, editing, file operations, captions & prompts

| File / Path | Responsibility |
| --- | --- |
| `app/image_operations.py` | Hosts both `ImageViewerLegacy` (Tk `Canvas` + mipmaps + viewport tiling + animation + crop) and optional `ImageViewerGPU` (Pyglet/OpenGL `pyglet-worker` thread), `create_image_viewer` router, delete/missing helpers, and `_image_worker_pool`. |
| `app/image_operations_legacy.py` | **UNUSED / LEGACY** — 12-line re-export shim (`ImageViewer = ImageViewerLegacy`); 0 imports or references anywhere in the repo. |
| `app/image_loader.py` | Stateless Pillow decoder & header reader (`get_pil_image_size`, `load_pil_image`, `load_pil_frames`) supporting PSD/PSB (`psd-tools`), Affinity (`.af`/`.afphoto`/`.afdesign`/`.afpub` via `mmap` embedded PNG scan), animated GIF/WebP/PNG, and MPO largest-frame selection. |
| `app/image_compare_dialog.py` | `ImageCompareDialog`: borderless-fullscreen Reference-vs-Target comparator (`Side-by-Side` and clip-frame `Split Slider`) with power-of-2 mipmaps and 2-thread viewport tiling. Contains dead `_redraw_pane` / `_reposition_split_images`. |
| `app/image_crop_hud.py` | Inline `CropModeController` and `CropOverlayHUD` (aspect presets, live downscaled-proxy free rotation, overwrite/copy/clipboard apply, `apply_video_crop` hook). |
| `app/image_edit_guard.py` | Dark modal leave-edit confirmation (`confirm_leave_image_edit`). `confirm_discard_image_edit` has 0 callers. |
| `app/image_resize_dialog.py` | `ResizeImageDialog`, `BatchResizeImageDialog`, and disk helpers (`save_pil_frames`, `prepare_image_for_save`, `webp_file_is_lossless`, `compute_resize_size`, `resize_image_file`, `transform_image_file`). |
| `app/image_canvas_size_dialog.py` | `CanvasSizeImageDialog` and `canvas_size_image_file` reusing `AnchorGridWidget` and `apply_canvas_size` from `batch_processing_dialog.py`. |
| `app/batch_processing_dialog.py` | `BatchProcessDialog`, `BatchAdvancedOptionsDialog`, `AnchorGridWidget`, rename pattern engine, AI upscale/BiRefNet config bridge, and atomic `process_one_image()`. |
| `app/file_operations.py` | `FileOperations` (2x2 folder previews), `create_image_thumbnail`, `create_video_thumbnail`, `captureFrameFFmpeg`/`OpenCV`/`Imageio`, `capture_fullres_frame`, FFmpeg/ffprobe path discovery, `get_video_duration_mediainfo`, `probe_first_video_stream`, and recent-directories JSON I/O. Contains dead `create_video_thumbnailOld`, `probe_video_display_rotation`, `get_file_info`. |
| `app/caption_editor_widget.py` | `CaptionEditorWidget` for sibling `.txt` sidecars (autosave, dirty tracking, folder-wide Find/Replace) plus transfer/dedup helpers for DnD/move/copy. |
| `app/prompt_preview_widget.py` | Read-only `PromptPreviewWidget` with idle-debounced async extraction, `<Picture N>` ref-token coloring, formatting, and 2-file unified diff Compare mode. |
| `app/comfyui_prompt_extractor.py` | ComfyUI graph/workflow JSON and A1111 `parameters` extractor (PIL info chunks + `ffprobe`), in-memory cache (cap 256), ref-token parser, and word/char unified diff builder. `clear_prompt_cache` is uncalled. |
| `app/text_find_bar.py` | Reusable inline `TextFindReplaceBar` for `CTkTextbox` shared by `CaptionEditorWidget` and `PromptPreviewWidget`. |

### Database & plugin loader

| File / Path | Responsibility |
| --- | --- |
| `app/database.py` | `Database` wrapping `dataset` (SQLAlchemy `NullPool`, 60 s timeout, WAL mode) for the single `files` table (all 10 columns declared up front, partial covering index `idx_files_is_cached_true`, binary range bounds for folder prefixes, `remove_entries_under_folder()`), `_entry_cache` (cap 8,000), `_cached_paths_set`, CRUD, stats, and structured/glob/size/dimension search. Dead `update_cache_statusOld` and `get_all_entries`. |
| `app/plugin_manager.py` | `PluginManager` dynamic loader scanning `app/plugins/*.py` and `app/plugins/upscalers/*.py` via `importlib.util.spec_from_file_location`, separating `TaggingPlugin` and `UpscaleBackend` with marker-based lazy instantiation. |
| `app/plugins/__init__.py` | Docstring-only package marker for `plugins`. |
| `app/plugins/plugin_base.py` | `TaggingPlugin` base class (`run(file_path, metadata=None)`). |
| `app/plugins/processing_base.py` | `UpscaleBackend` base contract (`id`, `name`, `lazy_load`, `supports`, `runtime_status`, `weights_status`, `default_options`, `suggested_output_path`, `process`). |
| `app/plugins/timelinebar_plugin.py` | `TimelineBarPlugin(TaggingPlugin)`: UI plugin opening/focusing `TimelineBarWidget` (eagerly instantiated). |
| `app/plugins/clip_yolo_plugin.py` | `ClipYoloPlugin(TaggingPlugin)`: lazy wrapper importing `generate_tags_ilektra.run_tagging_pipeline()` inside `run()`. |
| `app/plugins/birefnet_plugin.py` | `BirefnetRemoveBgPlugin(UpscaleBackend)` (`id="birefnet"`): delegates still-image background removal to `birefnet_pipeline`. |
| `app/plugins/upscalers/__init__.py` | Docstring-only package marker for `plugins.upscalers`. |
| `app/plugins/upscalers/rife_plugin.py` | `RifeInterpolatePlugin(UpscaleBackend)` (`id="rife"`): delegates video interpolation to `rife_pipeline`. |
| `app/plugins/upscalers/seedvr2_plugin.py` | `SeedVR2UpscalePlugin(UpscaleBackend)` (`id="seedvr2"`): prescaling, attention probing, one-shot/persistent runner execution, error classification, and FFmpeg audio remux. Contains unused `_is_gpu_pack_missing_error` and `prepare_prescaled_media`. |
| `app/plugins/upscalers/spandrel_plugin.py` | `SpandrelUpscalePlugin(UpscaleBackend)` (`id="spandrel"`): dispatches single-image jobs to `SpandrelWorkerHost`. |
| `app/plugins/upscalers/topaz_plugin.py` | `TopazPhotoAiPlugin(UpscaleBackend)` (`id="topaz"`): dispatches single-image jobs to `topaz_pipeline` (listed in `VibePlayer.spec` `hiddenimports` alongside sibling `topaz_*`, `spandrel_*`, and `birefnet_*` dynamic plugin helpers). |

### AI autotagging, upscalers, interpolation & background removal

| File / Path | Responsibility |
| --- | --- |
| `app/generate_tags_ilektra.py` | CLIP (`transformers`) + `open_clip` tokenization / OpenCLIP `ViT-H-14` + YOLOv8 (`ultralytics`) multi-pass tiling/voting autotag pipeline. Contains dead globals/CLI functions (`generate_tags_for_folder`, `normalize_main_subject`, `save_tags_to_metadata`) and ignores `settings.number_of_passes`. |
| `app/tag_engine/*.txt` (7 files) | Tracked UTF-8 vocabularies and hint sets: `candidate_tags.txt`, `class_hint_sets_detail.txt`, `clip_tags_coco_detail.txt`, `clip_tags_detail.txt`, `clip_tags_global.txt`, `clip_tags_human.txt`, `clothing_detail_hints.txt`. |
| `app/upscale_dialog.py` | `SeedVR2RunnerInstallDialog` and `UpscaleOptionsDialog` (basic + Advanced cards, optional SeedVR2->FFV1->RIFE chaining, inline installers, autosave). Unused `_save_paths_only`. |
| `app/fast_upscale_dialog.py` | `FastUpscaleDialog` (Spandrel presets, model browser/sort/rating, A\|B compare, live `SpandrelPreviewWindow`, inline installers). |
| `app/birefnet_config.py` | BiRefNet variants (`general`/`matting`/`portrait`), HF cache path (`<install_root>/models/birefnet`), runtime/deps/weights probes, Batch Convert helpers. Unused `WEIGHTS_MISSING_MESSAGE`. |
| `app/birefnet_dialog.py` | `BirefnetOptionsDialog` (`run` or `settings` mode for Batch Convert), background mode/color, Advanced mask sliders, HF snapshot downloader. |
| `app/birefnet_mask.py` | `post_process_mask()` (soft threshold, 3x3 `MaxFilter`/`MinFilter` morph, Gaussian feather). |
| `app/birefnet_pipeline.py` | In-process `transformers` (`trust_remote_code=True`) BiRefNet inference forced to FP32 under `_model_lock`, NaN/empty-mask guards, PNG output. |
| `app/birefnet_preview_hook.py` | Letterboxed 480x270 JPEG before/after preview renderer (checkerboard composite for alpha). |
| `app/birefnet_weights_setup.py` | Cancelable `pip` installers for `einops`/`kornia` and CUDA PyTorch (`cu130`) with subprocess CUDA verification, plus `huggingface_hub.snapshot_download`. |
| `app/rife_config.py` | Locates optional `tools/rife/rife-ncnn-vulkan.exe` and `PREFERRED_MODELS` (`rife-v4.6`..`rife`), release tag `20221029`, `runtime_status()`. |
| `app/rife_dialog.py` | `RifeOptionsDialog` (2x/4x, Higher FPS vs Slow motion, audio toggle, output folder prompt, inline RIFE installer). |
| `app/rife_pipeline.py` | FFmpeg frame/audio extraction (`-fps_mode passthrough`), 1-/2-pass `rife-ncnn-vulkan`, re-encode, `remux_near_lossless()` (FFV1), and `seedvr_rife_final_path()`. |
| `app/rife_setup.py` | One-click downloader/extractor with Range resume, `ghfast.top` mirror fallback, and slim model pruning. |
| `app/seedvr2_cli_bootstrap.py` | Runner-venv wrapper installing `seedvr2_preview_hook` before calling `inference_cli.main()` (shipped on disk via `VibePlayer.spec`). |
| `app/seedvr2_config.py` | 18 `seedvr2_*` keys in `settings.json`, runner/weights discovery (legacy `%LOCALAPPDATA%\VibePlayer` fallback), `list_cuda_gpus()` (`nvidia-smi`), VRAM-based `vae_tiled`, hardlink/symlink/copy staging. Unused `ensure_bytedance_ckpts_link`, `find_inference_cli`, ByteDance branch. |
| `app/seedvr2_persistent_worker.py` | Long-lived runner-venv process speaking JSON-lines stdin/stdout, holding `runner_cache` in VRAM across jobs (shipped on disk via `VibePlayer.spec`). |
| `app/seedvr2_preview_hook.py` | 480x270 1:1 center-crop JPEG preview hook monkeypatching `inference_cli` save functions (shipped on disk via `VibePlayer.spec`). |
| `app/seedvr2_progress.py` | Regex state machine (`SeedVR2ProgressState`) parsing ComfyUI-SeedVR2 logs into `(frac, message, phase)` (shipped on disk via `VibePlayer.spec`). |
| `app/seedvr2_runner_setup.py` | Downloads ComfyUI-SeedVR2 (`v2.5.23`, fallback `main`), locates CPython 3.10–3.13, creates `<runner>/.venv`, installs `torch==2.9.1` `cu130`, `triton-windows`, and requirements. |
| `app/seedvr2_weights_setup.py` | Plain-HTTPS resumable downloader for `seedvr2_ema_3b_fp8_e4m3fn.safetensors` and `ema_vae_fp16.safetensors` from `numz/SeedVR2_comfyUI`. |
| `app/seedvr2_worker_host.py` | `SeedVR2WorkerHost` singleton managing persistent worker subprocess plus shared `kill_process_tree()` (`taskkill /F /T /PID`). |
| `app/spandrel_config.py` | Recursive model scan under `<install_root>/models/upscale`, regex scale guess, `spandrel`/CUDA/CPU probe, Batch Convert helpers. |
| `app/spandrel_favorites.py` | 4 `BUILTIN_PRESETS` merged with user presets, CRUD, and `preset_to_options()`. |
| `app/spandrel_pipeline.py` | `ImageUpscalerEngine` (`spandrel.ModelLoader`, FP16/FP32 fallback), VRAM-probe auto-tiling (6 GiB headroom, 1.25 fudge), OOM tile shrinking, multi-pass scaling, alpha preservation. |
| `app/spandrel_preview_window.py` | `SpandrelPreviewWindow(ctk.CTkToplevel)`: interactive Original\|A or A\|B split crop preview running `spandrel_pipeline.get_engine()` in-process. Unused `set_compare_mode()`. |
| `app/spandrel_setup.py` | `install_spandrel()` installing `spandrel>=0.4.1` via cancelable pip helper. |
| `app/spandrel_weights_setup.py` | Plain-HTTPS resumable downloader with SHA-256 verification for 4 curated `RECOMMENDED_MODELS`. |
| `app/spandrel_worker.py` | One-shot child-process entrypoint reading job JSON, running `upscale_image_file()`, emitting JSON-lines stdout (`--vibe-spandrel-job` when frozen). |
| `app/spandrel_worker_host.py` | `SpandrelWorkerHost` singleton spawning one `spandrel_worker` subprocess per job for immediate `kill_process_tree()` abort. |
| `app/topaz_config.py` | Auto-discovers licensed `tpai.exe` via env roots & Uninstall registry, version probe, 9 `TOPAZ_UPSCALE_MODELS`, Batch Convert helpers. |
| `app/topaz_favorites.py` | Preset CRUD and `model_stem_suffix()` for Topaz Photo AI. |
| `app/topaz_pipeline.py` | Runs `tpai.exe` into temp dir, temporarily patching HKCU `Software\Topaz Labs LLC\Topaz Photo AI` scale keys to avoid CLI numeric-override crash. |
| `app/topaz_upscale_dialog.py` | `TopazUpscaleDialog` (scale 2x/4x/6x, model, output format/suffix, save favorite). |

### Build, packaging, release, Pinokio, assets & profiling

| File / Path | Responsibility |
| --- | --- |
| `VibePlayer.spec` | PyInstaller 6 onedir spec (`contents_directory='.'`, `console=False`, `upx=True`), bundling assets/icons/tag_engine/plugins/FFmpeg/bat helpers/4 SeedVR2 scripts, `open_clip` datas, `collect_all` for `kornia` & `einops`, `collect_data_files`+`collect_submodules` for `kornia_rs`/`ftfy`/`dill`/`huggingface_hub`, optional `app/models` (`VP_INCLUDE_LOCAL_MODELS=1`), and manual `hiddenimports`. |
| `build_exe.bat` | Activates `venv` and runs `python -m PyInstaller VibePlayer.spec --clean` -> `dist\VibePlayer`. |
| `build_release.bat` | Activates `venv`, builds `dist\VibePlayer`, runs `scripts\verify_release_bundle.py`, runs `scripts\split_release.py` -> `dist\releases`. Does not invoke `check_build.py`. |
| `check_build.py` | Standalone `dist/VibePlayer` scanner reporting forbidden extensions (`.json`, `.db`, `.db-wal`, `.db-shm`, `.log`, `.prof`, `.txt`) and folders (`thumbnail_cache`, `bookmarks`); exits `0` even on findings and currently flags legitimate `tag_engine/*.txt` & `open_clip` JSONs. |
| `scripts/fetch_rife_ncnn.py` | CLI downloader for `rife-ncnn-vulkan` Windows ZIP (`aria2c` -> `curl` -> `urllib`, optional `gh-proxy.org` mirror), delegating extraction to `app/rife_setup.install_from_extracted`. |
| `scripts/pack_rife_optional.py` | Packs `tools/rife/` into `dist/releases/VibePlayer-rife-pack.zip` under `VibePlayer/tools/rife/`. |
| `scripts/split_release.py` | Splits `dist/VibePlayer` into `VibePlayer-base.zip`, `VibePlayer-autotag-gpu-pack.zip` (or `.partNN.zip`, 1500 MB uncompressed cap; routes `spandrel/` and `spandrel_extra_arches/` to the GPU pack), and optional `VibePlayer-rife-pack.zip`; strips `_polars_runtime_32/` and `_polars_runtime.pyd`. |
| `scripts/verify_release_bundle.py` | Post-build check validating `VibePlayer.exe`, 10 AI modules (`PYZ-00.toc` or disk), `kornia_rs/*.pyd`, on-disk `kornia/` & `einops/` `.py` files, and (unless `--base-only`) `torch/`, `transformers/`, `ultralytics/`, `torch/lib/torch_cuda.dll`. |
| `install.bat` | Source installer checking `py -3.11`, creating `venv`, checking `C:\Program Files\VideoLAN\VLC\libvlc.dll`, installing `requirements.txt` + `pyinstaller`, downloading FFmpeg into `tools\ffmpeg`. |
| `run install.bat` | PowerShell wrapper running `.\install.bat \| Tee-Object -FilePath 'install_log.txt'`. |
| `run.bat` | Source launcher invoking `app\main.py` via `venv\Scripts\pythonw.exe` (or blocking `python.exe` for `--register-file-associations` / `--unregister-file-associations`). |
| `ffmpeg_install.bat` | Standalone test helper downloading `gyan.dev` FFmpeg into `tools\ffmpeg\bin\ffmpeg.exe` via `curl` + `tar -a -xf`. |
| `install_ffmpeg.ps1` | Idempotent PowerShell FFmpeg installer (>1 MB ZIP check) used by Pinokio scripts. |
| `register_file_associations.bat` / `unregister_file_associations.bat` | Wrappers invoking `--register-file-associations` / `--unregister-file-associations` on `VibePlayer.exe` or `app\main.py`. |
| `pinokio.js`, `install.js`, `start.js`, `update.js` | Pinokio manifest (`version: "8.0.0"`, 64-bit VLC prerequisite) and recipes using root `env` venv, `install_ffmpeg.ps1` on `win32`, `path: "app"` daemon start, and `git pull` update. |
| `app/run_profiling.py` | Automated profiling harness supporting 13 modes (`--startup`, `--tree`, `--grid`, `--switching`, `--selection`, `--timeline`, `--thumbpipeline`, `--widefolders`, `--visiblethumbnails`, `--imageviewer`, `--treestress`, `--cprofile-grid`, `--cprofile-switching`). |
| `profiling/_profile_wrapper.py` | Outer `cProfile.Profile()` runner executing `app/run_profiling.py`, dumping `.prof`, and calling `os._exit()` so worker pools do not hang batch runs. |
| `profiling/convertprofile_summary.py` | Batch-exports `profiling/*.prof` to `*_tottime.txt` and `*_cumtime.txt` (top 40 entries). |
| `profiling/!!run_all_profiles.bat`, `profiling/_run_single_profile.bat`, `profiling/run_profile_multiple_settings.bat` | Batch profiling orchestrator, shared runner, and multi-settings sweep (`workers`/`batch` matrix). |
| `profiling/run_profile_grid.bat`, `profiling/run_profile_imageview.bat`, `profiling/run_profile_selection.bat`, `profiling/run_profile_startup.bat`, `profiling/run_profile_switching.bat`, `profiling/run_profile_timeline.bat`, `profiling/run_profile_timeline_thumbs.bat`, `profiling/run_profile_tree.bat`, `profiling/run_profile_treestress.bat`, `profiling/run_profile_visiblethumbnails.bat`, `profiling/run_profile_widefolders.bat` | 11 single-scenario wrappers configuring `PROFILE_*` env vars and delegating to `_run_single_profile.bat`. |
| `app/assets/*` | Tracked media/UI art: `vibe_player_final.png` (splash), `black_placeholder.mp4` (legacy fallback dummy), `strip_backgr.png`, `strip_openModels.png`, `strip_rife.png`, `strip_seedvr.png`. |
| `app/icons/*` | Tracked PNG/ICO toolbar, tree, and application icons (incl. `app/icons/vibe_player.ico` used by `VibePlayer.spec`, window icon, and file associations). |
| `app/vibe_player.ico` | **DUPLICATE ICON** — Root-level copy inside `app/`; spec and runtime references use `app/icons/vibe_player.ico`. |
| `icon.png`, `requirements.txt`, `.gitignore`, `README.md`, `LICENSE` | Pinokio app icon, Python dependency pins (35 packages + `cu130` index), ignore rules, user README, and license. |

---

## 2. Data model & persistence

### SQLite database (`app/database.py`)

- **Engine & connection:** `dataset.connect(f"sqlite:///{full_path}", engine_kwargs={"poolclass": NullPool, "connect_args": {"timeout": 60}})`.
  - `poolclass=NullPool` prevents `QueuePool` exhaustion under ~32 thumbnail workers + DnD + preview threads.
  - `connect_args={"timeout": 60}` configures Python's `sqlite3` 60 s busy handler. `check_same_thread` stays default (`True`); `dataset.Database.executable` maintains a per-thread connection dict protected by `threading.RLock()`.
  - `dataset==2.0.0` automatically enables `PRAGMA journal_mode=WAL` (`sqlite_wal_mode=True`). `PRAGMA foreign_keys` is not enabled (`0`). `PRAGMA synchronous` stays default (`2`/FULL).
- **DB path:** `Database.__init__` resolves `catalog.db` relative to `__file__` (`app/catalog.db` from source, `<exe_dir>/catalog.db` frozen with `contents_directory='.'`), **not** via `app_paths.install_root()`. `Database.remove_duplicates_from_db("catalog.db")` diverges by using a CWD-relative path.
- **Direct `sqlite3` usage:** None (`import sqlite3` in `app/video_thumbnail_player.py:98` is unused). All queries go through `dataset` / SQLAlchemy.
- **Path normalization:** `Database.normalize_path()` applies `unicodedata.normalize('NFC', os.path.normcase(os.path.abspath(path.strip())))`.

#### Table: `files` (single table)

| Column | SQLite type | Constraints | Origin |
| --- | --- | --- | --- |
| `id` | `INTEGER` | `NOT NULL`, `PRIMARY KEY` | Auto-created by `dataset` (`_primary_id='id'`) |
| `file_path` | `VARCHAR` | nullable | Explicit `create_column` in `Database.__init__` |
| `is_cached` | `BOOLEAN` | nullable | Explicit `create_column` in `Database.__init__` |
| `duration` | `FLOAT` | nullable | Explicit `create_column` in `Database.__init__` |
| `filename` | `TEXT` | nullable | Explicit `create_column` in `Database.__init__` |
| `width` | `BIGINT` | nullable | Explicit `create_column` in `Database.__init__` |
| `height` | `BIGINT` | nullable | Explicit `create_column` in `Database.__init__` |
| `keywords` | `TEXT` | nullable | Explicit `create_column` in `Database.__init__` |
| `rating` | `BIGINT` | nullable | Explicit `create_column` in `Database.__init__` |
| `thumbnail_timestamp` | `TEXT` | nullable | Explicit `create_column` in `Database.__init__` |

- **Indexes & prefix queries:** Non-unique `idx_file_path` (`CREATE INDEX IF NOT EXISTS idx_file_path ON files (file_path)`) and partial covering index `idx_files_is_cached_true` (`CREATE INDEX IF NOT EXISTS idx_files_is_cached_true ON files (file_path) WHERE is_cached = 1`). No `UNIQUE` constraint on `file_path` (duplicate rows are possible). Folder-prefix queries and `remove_entries_under_folder()` use normalized binary range bounds (`file_path >= :p_lo AND file_path < :p_hi`) so SQLite uses `idx_file_path`.
- **Phantom column:** `media_title` is listed in `Database._text_search_columns()` (`app/database.py:838`) but is never created or written (safely ignored because `get_valid_columns()` filters against `PRAGMA table_info(files)`).
- **Alembic & migrations:** Zero direct Alembic usage (no `alembic.ini`, no `migrations/`, zero `import alembic`). `alembic==1.13.1` in `requirements.txt` is a required transitive dependency of `dataset==2.0.0`, which calls `self.db.op.add_column(...)` inside `Table._sync_table` when adding missing columns.
- **In-memory caches (unlocked):** `_entry_cache: dict[str, dict | None]` (full clear on reaching `_ENTRY_CACHE_MAXSIZE = 8_000`) and `_cached_paths_set: set[str]` (all `file_path` rows where `is_cached=True`, loaded at startup).

### On-disk configs, caches, sidecars & tool paths

| Artifact | Path / Naming Pattern | Owner / Format |
| --- | --- | --- |
| Main DB | `app/catalog.db` (`__file__`-relative; `<exe_dir>/catalog.db` frozen) | `app/database.py` (SQLite WAL) |
| App preferences | `settings.json` (CWD=`app/`; one dead helper uses `_VTP_INSTALL_ROOT / "settings.json"`) | `vtp_mixin_preferences.py`, `gui_elements.py`, `external_apps.py`, `seedvr2_config.py`, `spandrel_config.py`, `birefnet_config.py`, `topaz_config.py` |
| Autotag settings | `app/settings_autotag.json` (load fallback: repo-root `settings_autotag.json`) | `app/app_settings.py` (`TaggingSettings`) |
| Recent dirs | `recent_directories.json` (CWD) | `app/file_operations.py` |
| Folder favorites | `folder_favorites.json` (CWD) | `app/folder_favorites.py` |
| Grid scroll state | `folder_scroll_state.json` (CWD, LRU max 300 entries) | `app/folder_scroll_state.py` |
| Virtual libraries | `virtual_folders.json` (CWD) | `app/virtual_folders.py` |
| Tree state | `tree_state.json` (CWD) | `app/vtp_mixin_grid.py` |
| Catalog stats cache | `app/catalog_stats_cache.json` | `app/vtp_mixin_window_layout.py` |
| Logs & crash dumps | `app/app.log` (rotating 2 MB x 3), `app/app.fault.log`, `<install_root>/crash.log`, `vlc-log.txt` | `logging_setup.py`, `main.py`, `ui_hang_watchdog.py`, `video_thumbnail_player.py`, `video_operations.py` |
| Media thumbnail cache | `<install_root>/thumbnail_cache/<drive>/<dir_parts>/<basename>_<W>x<H>.jpg` + `.src` (`<mtime_ns> <size>\n`) | `app/file_operations.py` |
| Standard folder preview | `<cache_dir_path>/!folder_preview_<safe_base>_<W>x<H>_<standard\|green>_<sha1_10>.png` | `app/file_operations.py` |
| Wide-folder filmstrip | `!folder_wide_<name>_h<H>_g<gap>_r<R>_<style>.png` (PNG text chunks `vtp_sources`, `vtp_mtime`) | `app/vtp_mixin_grid.py` |
| Timeline strip cache | `<cache_dir>/timeline_widget/<drive>/<rel_dir>/<basename>_<int(ts)>s_<W>x<H>.<fmt>` | `app/timeline_manager.py` |
| Caption sidecar | `<media_stem>.txt` (UTF-8, LF) | `app/caption_editor_widget.py` |
| Bookmark sidecar | `<video_stem>_bookmarks.json` (legacy read fallbacks: `<video_path>.json`, `bookmarks/<basename>.json`) | `app/video_operations.py`, `app/timeline_bar_widget.py` |
| Timeline segments | `<video_stem>_segments.json` (`{"version": 1, "active_segment_index": ..., "segments": [...]}`) | `app/timeline_bar_widget.py` |
| Subtitles sidecar | `<video_stem>.srt` | `app/utils.py`, `app/timeline_bar_widget.py` |
| Tag embedding cache | `app/tag_engine/cache_<engine>_<preset>.pkl` (pickle v4; CUDA `HalfStorage`) | `app/generate_tags_ilektra.py` |
| Optional AI weights | `<install_root>/models/{birefnet,upscale,seedvr2}`, `app/models/yolov8/yolov8n.pt`, `app/models/extra/` | Respective `*_config.py` & `generate_tags_ilektra.py` |
| SeedVR2 runner venv | `<install_root>/seedvr2_runner/.venv` (legacy fallback `%LOCALAPPDATA%\VibePlayer\seedvr2_runner`) | `app/seedvr2_config.py`, `app/seedvr2_runner_setup.py` |
| External tools | `<install_root>/tools/ffmpeg/bin`, `<install_root>/tools/rife/` | `file_operations.py`, `rife_config.py` |

---

## 3. Execution & data flows

### 3.1 Startup, Superfast Media Mode & shutdown

1. **`app/main.py` top-level:**
   - If `sys.frozen`, intercepts `--vibe-splash <img_path>` (`splash_image.run_splash`) and `--vibe-spandrel-job <job.json>` (`spandrel_worker.main`) and exits immediately before GUI imports.
   - Calls `setup_logging(debug="--debug" in sys.argv)`, opens `app/app.fault.log` for `faulthandler.enable()` (separate from `app.log` to avoid rollover `WinError 32`), and registers `SIGBREAK` -> `ui_hang_watchdog.dump_all_threads`.
   - `_handle_file_association_cli()` handles `--register-file-associations` / `--unregister-file-associations` (writes/cleans `HKCU\Software\Classes\Applications\VibePlayer.exe`, `VibePlayer.Image`, `VibePlayer.Video`, `OpenWithProgids`, `OpenWithList`, and `RegisteredApplications`).
2. **Superfast Media Mode (`_try_superfast_media_mode`):**
   - Enabled unless `VIBE_SUPERFAST_MEDIA` is `0`/`false`/`no`/`off`. If argv contains one existing supported file, launches a minimal `ctk.CTk()` viewer without loading `Database`, grid, or plugins:
     - Image -> `_run_superfast_image` (`create_image_viewer` with `image_viewer_use_pyglet`).
     - Video -> `_run_superfast_video` (`_FastVideoController` + `PlaylistManager` + `VideoPlayer`, delaying `show_and_play()` by `180 ms` so the HWND is mapped). `open_library()` spawns the full app with `VIBE_SUPERFAST_MEDIA=0` and `VIBE_START_DIRECTORY=<dir>`.
3. **Full app (`run_application()`):**
   - `_prepare_lightweight_env()` sets `pyglet.options["garbage_collect"] = False` (if Pyglet importable) and prepends `tools/ffmpeg/bin` to `PATH`.
   - `os.chdir(APP_DIR)`, re-runs `setup_logging()`, installs `tk_font_gc_fix.install()`.
   - Importing `video_thumbnail_player` spawns detached splash subprocess (`vibe_player_final.png`), disables tqdm/HF progress bars, enables `faulthandler` on `<install_root>/crash.log`, calls `SetProcessDpiAwareness(2)`, and installs `SIGINT`.
   - `VideoThumbnailPlayer` MRO:
     `VtpVirtualGridMixin`, `VtpGridMixin`, `VtpDndMixin`, `VtpWindowLayoutMixin`, `VtpLegacyDragMixin`, `VtpTaggingMixin`, `VtpUpscaleMixin`, `VtpBirefnetMixin`, `VtpPreferencesMixin`, `dnd.TkinterDnD.Tk`.
   - `__init__`: spawns daemon thread for `plugin_manager.load_plugins()`; resolves DPI & scaling (`update_all_scaling`); sets `AppUserModelID("vibe.player.app")` & 64 px capped icon; installs dark messagebox; creates queues, `StatusBar`, `update_thread`, `executor`, `io_executor`, `Database("catalog.db")`, `FileOperations`, `DebugOverlay`, favorites/scroll managers; builds menu/toolbar/`tk.PanedWindow` tree + info panel + virtual grid canvas + bottom panel (`TimelineBarWidget`, `CaptionEditorWidget`, `PromptPreviewWidget`); terminates splash; calls `init_virtual_grid()` (starts `folder-preview-worker`); starts `ui_hang_watchdog`; binds hotkeys, loads virtual libraries & `settings.json`, registers DnD targets/sources.
   - **Post-init `after()` schedule:** `after_idle` dark titlebar; `80 ms` & `400 ms` `_sync_window_dpi_from_hwnd`; `400 ms` two-phase `initialize_gui_content()` (`populate_tree()` -> `refresh_virtual_libraries()`, `restore_tree_state()`, open `VIBE_START_DIRECTORY` or last recent dir, `_init_catalog_panel()`); `500 ms` `toggle_fullscreen()` (`state('zoomed')`); `1000 ms` `set_initial_split_heights()` (+ `_repair_main_horizontal_panes`); `2000 ms` dormant `_demo_toast`; `3500 ms` `VLCPrewarm` daemon thread.
4. **Shutdown (`on_closing` -> `_proceed_close_after_confirm` -> `_teardown_and_destroy`):**
   - Prompts if any batch flag (`_batch_convert_running`, `_birefnet_batch_running`, `_upscale_batch_running`, `_fast_upscale_batch_running`, `_rife_batch_running`) is active; calls `caption_editor.commit_before_leave()`.
   - Stops `ui_hang_watchdog`, signals `stop_directory_watcher()` (join runs on detached daemon thread, 2 s timeout), saves scroll state, recent dirs, favorites, and `settings.json`, sets `stop_requested = True`, calls `shutdown_spandrel_worker_host()` and `shutdown_seedvr2_worker_host()`, then `self.destroy()`.
   - **Not explicitly closed here:** `current_video_window` / `info_panel.preview_player`, `current_image_window`, `bookmark_manager` / `folder_favorites_manager` / `playlist_manager`, `executor` / `io_executor`, `self.database`, or `birefnet_pipeline.unload_model()`.

### 3.2 Folder scan, FFmpeg probing, thumbnail generation & SQLite writes

1. `display_thumbnails(path)` (`app/vtp_mixin_grid.py:863`) submits `_worker_prepare_and_display` to `io_executor`.
2. `_prepare_thumbnail_data()` runs `os.scandir` and `sort_thumbnails`, then posts `finalize_on_main_thread()` -> `activate_virtual_grid(list(self.video_files))`.
3. `_vg_warm_item_metadata()` executes one bulk DB query (`database.get_entries_bulk(paths)`) with `allow_disk_probe=False` (no PIL/MediaInfo I/O on the UI thread).
4. `_vg_start_async_metadata_probe()` spawns `vg-meta-probe` (guarded by `_vg_meta_probe_gen` + `_render_id`) to probe missing/stale image dims (`get_pil_image_size`) and video durations (`get_video_duration_mediainfo`), persists to SQLite, and posts `_vg_apply_probed_metadata()` via `after(0)`.
5. `_vg_start_async_generation()` queues uncached items into `_vg_gen_queue` / `_vg_pending_gen`; `_vg_pump_async_generation()` keeps at most `_vg_gen_limit = 6` tasks in flight on `self.executor`:
   - **Images:** `create_image_thumbnail()` checks memory `thumbnail_cache` and `.src` disk validity, decodes via `load_pil_image()` + `ImageOps.exif_transpose()`, fits onto `(71, 71, 71)` JPEG + `.src` sidecar, and stores original `(width, height)` in `files`.
   - **Videos:** `create_video_thumbnail()` forces `FFmpeg` for `_OPENCV_FRAGILE_VIDEO_EXTS` (`.wmv`, `.avi`, `.mpg`, `.mpeg`, `.vob`, `.m2v`, `.m1v`, `.ts`, `.mts`, `.m2ts`), otherwise uses OpenCV/imageio with FFmpeg fallback (`captureFrameFFmpeg` retries `-ss` after `-i` for `.wmv`/`.asf`), writes JPEG + `.src`, and records `(0, 0)` + duration in `files`.
   - Results apply via `after(0, _vg_apply_generated_thumb)`. When `_vg_pending_gen` empties, `_vg_mark_current_directory_cached()` verifies media presence and marks the folder green in DB/tree.
6. **Folder composites:** Standard folder cells schedule a 2x2 preview after `650 ms` idle (`_folder_preview_queue` -> single daemon thread `folder-preview-worker`, bounded BFS: `max_depth=5`, `max_dirs=250`, `max_entries=3000`, `0.75 s` budget, atomic `.tmp` + `os.replace`). Wide-folder filmstrips build via `create_wide_folder_thumbnail()` with PNG metadata chunks `vtp_sources` and `vtp_mtime`.
7. **Legacy grid path:** Search results (`search_database`) and subtree scans (`scan_subtree`) still use `clear_thumbnails()` -> `queue_thumbnail()` -> `process_thumbnail_batch()` -> `create_file_thumbnail()` -> `run_thumbnail_to_grid()`.

### 3.3 Virtual grid rendering, playback & image viewing

- **Virtual grid (`app/vtp_virtual_grid.py`):**
  - Hides `scrollable_frame_window_id` and mounts fixed widget pools (`_vg_std_pool`, `_vg_wide_pool`) directly via `canvas.create_window(0, -10000, ...)` to stay clear of Win32's 32,767 px child-frame limit.
  - Pool sizes: `(visible_rows + 2 * 3 + 1) * cols` (standard) and `(vis_wide + 7) * wide_cols` (wide).
  - Native C-level `canvas.yview` drives `_vg_on_scroll_changed()` -> `_vg_check_visible()`, recycling slots via modulo mapping `(row % pool_rows) * cols + col` only when the top visible row tuple changes; unused slots park at `_OFFSCREEN_Y = -10000`.
  - Wide-folder cards flatten RGBA strips onto card RGB (`_vg_flatten_rgba_for_tk`) and display DB stats from `_wide_folder_stats_cache`. Renames/deletes patch in place via `_vg_rename_path()` / `_vg_remove_paths()`.
- **Single-video playback (`app/video_operations.py`, `VideoPlayer`):**
  - Lazy creation via `_ensure_vlc_player()` serialized by `_VLC_INSTANCE_INIT_LOCK`.
  - `_build_vlc_options()` always passes `--file-logging --logfile=vlc-log.txt`. On Windows: legacy MPEG extensions force `--vout=direct3d9 --avcodec-hw=none` with filters off; GPU upscale mode queries `get_gpu_vendor()` (`wmic`) and tries `--vout=direct3d11 --avcodec-hw=d3d11va` with standard fallback; audio defaults to `--aout=waveout` (or `directsound` + device). Non-Windows strips Windows-only `vout`/`hw`/`aout` values.
  - `_create_media()` uses `media_new_path(os.path.normpath(mrl))` for all non-URL paths (preventing colon-in-filename misparsing) and `media_new(mrl)` only for remote URL schemes.
  - `embed_vlc_window()` binds `set_hwnd` / `set_nsobject` / `set_xwindow` to `video_label.winfo_id()`. Because the native child HWND swallows Tk mouse events, a `pynput.mouse.Listener` pushes events into `_pynput_queue` (`maxsize=256`), drained every `20 ms` by `_pynput_queue_pump` and hit-tested via `WindowFromPoint` + `GetAncestor(..., GA_ROOT)`.
  - No VLC event callbacks (`event_attach` is disabled). `update_time_slider()` polls every `50 ms` for the first 3 s after load, then `300 ms`, driving A/B loop (`_handle_loop_if_needed`) and playlist auto-advance (`_playback_has_ended` -> `_maybe_handle_media_ended` -> `after(50, _advance_playlist_to_index)`). Repeat spawns daemon `monitor_video()` polling every `50 ms`.
  - `frame_step()` pauses and calls `next_frame()` (+1) or `set_time(max(0, ms - frame_ms))` (-1). Speed steps are `[0.2..1.0]` with `:audio-time-stretch`.
  - Embedded muted previews (`InfoPanelFrame`) pass `:no-audio`, call `audio_set_mute(True)`/`audio_set_volume(0)`, and schedule mute retries at `50`/`150`/`400 ms`.
  - Teardown detaches HWND (`embed_vlc_window(player, 0)`), stops VLC off-thread via `_vlc_stop_with_timeout()` (skipping `stop()` if already `Ended`/`Stopped`/`Error`/`NothingSpecial`), and calls `set_media(None)` + `media.release()`. On window close, `_vlc_release_chain_in_background()` runs the entire stop/media/player/instance release on daemon thread `vlc-release-chain`.
- **Timeline, bookmarks, multi-timeline & OpenCV/FFmpeg workflows:**
  - `TimelineBarWidget` manages `self.segments` (`start`/`end`), adaptive zoom (`0.2..2000.0`), snapping/magnet (`tick`/`thumb`/`cut`/`bookmark`), overview minimap, and a daemon worker feeding `thumb_queue` (drained 8 items / `30 ms` tick). `_periodic_update()` polls at `100 ms` when expanded (`300 ms` collapsed).
  - `BookmarkManager` tracks active video via `_BookmarkSeekProxy` and polls every `500 ms`; `MultiTimelineViewer` spawns `_render_strips_thread` gated by `_current_load_id` and syncs horizontal `xview` across strip canvases.
  - `VideoCompareDialog` uses two `OpenCvClip` instances, wall-clock `_tick()`, and a 2-worker `_paint_pool` (2-pass resize during playback). `VideoCropDialog` mounts `CropModeController` over `OpenCvClip` and re-encodes via `video_convert._convert_custom`.
  - `VideoExportDialog` / `VideoConvertDialog` share `VideoEncodeSettingsPanel`; FFmpeg execution drains `stderr` on a daemon thread, parses `-progress pipe:1` `out_time_ms`, verifies output size and `probe_first_video_stream()`. Timeline export supports optional RIFE interpolation (single segment or merged temp file).
- **Still-image viewers (`app/image_operations.py`, `app/image_loader.py`, `app/image_crop_hud.py`):**
  - `ImageViewerLegacy` (default, Tk `Canvas`): decodes on `_image_worker_pool` (`io_executor` or 2-worker fallback), caches 5 frames (`_decode_cache`) with ±1 neighbor prefetch, builds power-of-2 mipmaps off-thread (`_MIP_MIN_SIDE=512`, `BOX`), switches to viewport tiling above `max(3.5M px, 3 * cw * ch)`, settles HQ (`LANCZOS` <= 4096 px else `BILINEAR`) after `500 ms`, supports animated GIF/WebP/PNG and inline `CropModeController`.
  - `ImageViewerGPU` (optional Pyglet 2.x / OpenGL): spawns one permanent daemon `pyglet-worker` thread importing `pyglet` on that thread (binds Win32 event loop ID), sets `shadow_window=False`, `win32_gdi_font=True`, `garbage_collect=False`, patches `Win32EventLoop.start` to invoke `timeBeginPeriod` once, runs a ~60 Hz command/draw loop (`_pyglet_cmd_queue`, `_pyglet_active`), caps textures at `8192 px`, closes GL windows strictly on the worker thread, and falls back to `ImageViewerLegacy` on 3 s Windows startup timeout. Static images only (no animation, no crop).
  - `image_loader.py` has no internal cache; loads PSD/PSB via `psd-tools`, Affinity docs by scanning `mmap` for embedded PNGs (`IHDR`..`IEND`), keeps animation only for `GIF`/`WEBP`/`PNG`, and selects largest frame for MPO.

### 3.4 Background concurrency model & local AI pipelines

- **Thread pools:** `self.executor` (`ThumbnailWorker`, `min(32, cpu+4)` — VGrid capped at 6 in-flight), `self.io_executor` (`DirLoader`, 2), `UiSpawn` (`tk_font_gc_fix`, 2), `_image_worker_pool` (fallback 2), `VideoCompareDialog._paint_pool` (2), and ephemeral `batch-convert` pool (1 for AI, `min(4, cpu, n)` for Pillow).
- **Persistent daemon threads:** `_update_status` (1 s loop), `PanelInfoIO` (`maxsize=8`), `PreviewIO` (`maxsize=8`), `folder-preview-worker`, `pyglet-worker` (lazy), `UIHangWatchdog`, and optional `watchdog.observers.Observer` (default off, 15 s debounce).
- **Queues & locks:** Queues: `status_queue`, `_panel_info_io_queue`, `_preview_io_queue`, `_preview_ready_queue`, `thumb_queue`, `gui_render_queue` (unused), `_folder_preview_queue`, `gui_update_queue`, `_pynput_queue`, `_pyglet_cmd_queue`. Locks exist for local/subsystem guards (`_VLC_INSTANCE_INIT_LOCK`, `_image_worker_pool_lock`, `_decode_cache_lock`, `_cache_lock`, `ThumbnailCache._lock`, `_pyglet_worker_lock`, `_model_lock`, `_convert_batch_lock`, `_fault_file_lock`, `_hb_lock`, and local `conflict_lock`/`state_lock` in `start_batch_image_process`). Shared `selected_thumbnails`, `_entry_cache`, `_cached_paths_set`, and `_vg_pending_gen` have no locks.
- **Recurring `after()` loops:** `check_status_queue` (`100 ms`), `_catalog_idle_tick` (`4000 ms`), `UIHangWatchdog` heartbeat (`500 ms`), `tk_font_gc_fix._pump` (`500 ms`), `VideoPlayer.update_time_slider` (`50`/`300 ms`), `_pynput_queue_pump` (`20 ms`), `TimelineBarWidget._periodic_update` (`100`/`300 ms`), `TimelineBarWidget._process_thumb_queue` (`30 ms`), `BookmarkManager._poll_playback_time` (`500 ms`), `FileOpProgressDialog._poll_preview` (`500 ms`), `DebugOverlay.update_text` (`1000 ms`).
- **Local AI autotagging:** `VtpTaggingMixin` -> `_ensure_autotag_runtime()` -> `PluginManager.get_plugin("clip_yolo_plugin")` -> `ClipYoloPlugin.run()` -> `generate_tags_ilektra.run_tagging_pipeline()`. Always loads `YOLO(yolo_model_path)` (plus any `.pt` under `app/models/extra/`). For `engine="CLIP"`, loads Hugging Face `CLIPModel`/`CLIPProcessor` (`openai/clip-vit-base-patch32`, FP16 on CUDA) and tokenizes cache tags with `open_clip.tokenize()`. For `engine="VIT"`, loads local `ViT-H-14` weights + `open_clip` `laion2b_s32b_b79k` transforms. Runs 3-pass tiling (`1x1`, `2x2`, `3x3` = 14 tiles), weighted voting, global fallback, `infer_human()`, `guess_class_from_description()`, and `smart_gender_cleanup()`. Video autotagging unions 3 frames from `TimelineManager.get_timeline_thumbnails(video_path, 3)`. Writes via `Database.update_keywords()`.
- **Offline AI processing backends:**
  - **SeedVR2 (`seedvr2`):** One-shot subprocess (`inference_cli.py` or `seedvr2_cli_bootstrap.py` with `CREATE_NO_WINDOW`) or persistent `SeedVR2WorkerHost` <-> `seedvr2_persistent_worker.py` (JSON-lines stdin/stdout: `upscale`/`ping`/`unload`/`shutdown` <-> `ready`/`progress`/`preview`/`result`/`fatal`). Runs in `<runner>/.venv` (`torch==2.9.1` `cu130`). Remuxes source audio via FFmpeg; supports optional SeedVR2 -> FFV1 -> RIFE chain.
  - **Spandrel (`spandrel`):** Batch/full upscales run via `SpandrelWorkerHost`, spawning a fresh `spandrel_worker.py` subprocess per image (frozen: `VibePlayer.exe --vibe-spandrel-job <job.json>`, JSON-lines stdout) for instant `kill_process_tree()`. `SpandrelPreviewWindow` runs `spandrel_pipeline.get_engine()` in-process.
  - **BiRefNet (`birefnet`):** In-process daemon thread (`birefnet-batch` or Batch Convert worker) calling `birefnet_pipeline.remove_background_from_file()` under `_model_lock`, forced FP32.
  - **RIFE (`rife`):** In-process worker chaining FFmpeg extract -> 1-/2-pass `rife-ncnn-vulkan` (auto `-u` when max dim >= 1440) -> FFmpeg encode.
  - **Topaz Photo AI (`topaz`):** One-shot `subprocess.Popen` of external `tpai.exe` into temp dir, patching HKCU scale keys around invocation.

### 3.5 Plugin architecture (`app/plugin_manager.py`, `app/plugins/`)

- **Discovery:** Scans `app/plugins/*.py` and `app/plugins/upscalers/*.py` (skips `__*` and `*_base.py`) via `importlib.util.spec_from_file_location` + `exec_module` on a daemon thread started during `VideoThumbnailPlayer.__init__`. Works frozen because `VibePlayer.spec` sets `contents_directory='.'` and copies `app/plugins` to `_datas`.
- **Contracts:** Resolves module attribute `plugin_class` or subclasses of:
  - `TaggingPlugin` (`app/plugins/plugin_base.py`) -> stored in `self.plugins` (`ClipYoloPlugin`, `TimelineBarPlugin`).
  - `UpscaleBackend` (`app/plugins/processing_base.py`) -> stored in `self.upscale_plugins` (`BirefnetRemoveBgPlugin`, `RifeInterpolatePlugin`, `SeedVR2UpscalePlugin`, `SpandrelUpscalePlugin`, `TopazPhotoAiPlugin`).
- **Lazy loading & lifecycle:** Modules matching `_LAZY_NAME_MARKERS` or `UpscaleBackend.lazy_load=True` keep classes uninstantiated until first access, though top-level module imports still execute during `load_plugins()`. There are no `on_load`, `on_unload`, `shutdown`, or enable/disable persistence hooks; core boots and functions with 0 plugins.

### 3.6 Build, distribution, Pinokio & profiling pipeline

1. **PyInstaller build:** `build_exe.bat` / `build_release.bat` activate `venv` and run `python -m PyInstaller VibePlayer.spec --clean` -> `dist\VibePlayer` (`contents_directory='.'`).
2. **Bundle verify:** `build_release.bat` runs `scripts/verify_release_bundle.py --dist-root dist\VibePlayer` checking `VibePlayer.exe`, 10 AI modules, `kornia_rs/*.pyd`, on-disk `kornia/` & `einops/` `.py` files, `torch/`, `transformers/`, `ultralytics/`, and `torch/lib/torch_cuda.dll`.
3. **Split release:** `scripts/split_release.py` strips `_polars_runtime_32/` / `_polars_runtime.pyd` and writes archives under common prefix `VibePlayer/`: `VibePlayer-base.zip`, `VibePlayer-autotag-gpu-pack.zip` (or `.partNN.zip`, 1500 MB uncompressed cap), and optional `VibePlayer-rife-pack.zip` (`tools/rife/`).
4. **Optional RIFE pack:** Built independently via `scripts/fetch_rife_ncnn.py` -> `scripts/pack_rife_optional.py`.
5. **Hygiene audit (manual):** `check_build.py` walks `dist/VibePlayer` but is not invoked by `build_release.bat`.
6. **Source & Pinokio:** `install.bat` (`run install.bat`) builds Python 3.11 `venv` + FFmpeg; `run.bat` launches `pythonw.exe main.py` from `app/`. Pinokio (`pinokio.js`, `install.js`, `start.js`, `update.js`) manages root `env` venv, runs `install_ffmpeg.ps1` on `win32`, and runs `python main.py` from `app/`.
7. **Profiling:** `profiling/*.bat` -> `_run_single_profile.bat` -> `_profile_wrapper.py` (outer `cProfile` + `os._exit()`) -> `app/run_profiling.py`; paths come from env vars or gitignored `profiling/local/profile_paths_*.txt`; `convertprofile_summary.py` exports top-40 `tottime`/`cumtime` text reports.
