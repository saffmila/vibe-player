# Problems and Fixes — Institutional Memory & Landmines

Non-obvious platform quirks, concurrency deadlocks, file-lock traps, and packaging constraints evidenced directly in Vibe Player's source code, comments, and git history. Every entry lists the symptom/risk, exact code location, and why a naive refactor will reintroduce the failure.

---

### 1. Tk/PIL `__del__` (`Font`, `ImageTk`, `Image`, `Variable`) + `Thread.start()` permanent UI deadlock

- **Symptom / Risk:** Complete, unrecoverable UI freeze when a worker thread triggers garbage collection of a `tkinter.font.Font`, `PIL.ImageTk.PhotoImage`/`BitmapImage`, `tkinter.Image`, or `tkinter.Variable` during `threading.Thread.start()` bootstrap. The worker waits on the Tk main thread to run Tcl `font delete` / `image delete` / `globalunsetvar`, while the Tk main thread blocks on `Thread._started` (confirmed in `[UI-HANG]` thread dumps for both `font.py` in git commit `4886a48` and `PIL/ImageTk.py:135` during `VideoPlayer.play_video()` subtitle thread startup).
- **Where it lives in code:** `app/tk_font_gc_fix.py` (`_safe_font_del`, `_safe_tk_image_del`, `_safe_pil_photo_del`, `_safe_pil_bitmap_del`, `_safe_var_del`, `drain_pending_font_deletes`, `spawn`, `spawn_daemon`, `install`), `app/main.py` (`run_application`, `_run_superfast_image`, `_run_superfast_video`), `app/info_panel.py:225-231` (eager `PreviewIO` thread), `app/image_operations.py:209-231, 2238-2249` (`_image_worker_executor`, `draw_info_hud`), `app/vtp_mixin_grid.py:4864-4877` (`update_treeview_scaling`), `app/video_operations.py` (`_spawn_daemon_thread` for subtitle loading, repeat monitor, and VLC async stop/release; `pynput` listener via `tk_font_gc_fix.spawn`), `app/video_thumbnail_player.py:5577`.
- **Why it must not be naively "simplified":** Removing `tk_font_gc_fix.install()` or any of its four Tk/PIL `__del__` patches, replacing the eagerly pre-warmed `UiSpawn` daemon workers with a lazy `ThreadPoolExecutor` (which calls `Thread.start()` on the calling UI thread), reverting `spawn()`/`spawn_daemon()` to raw `Thread.start()` on UI click/playback handlers, or dropping manual `mf._call("font", "delete", mf.name)` + `mf.delete_font = False` reintroduces intermittent deadlocks that cannot be recovered without killing the process.

### 2. `faulthandler` `WinError 32` rollover, `SafeStreamHandler` `WinError 1`, `StreamToLogger.fileno()`, and watchdog LMB check

- **Symptom / Risk:** Keeping `faulthandler` open on `app.log` makes `RotatingFileHandler` rename fail with `WinError 32` on Windows. Writing to `sys.__stderr__` from a worker thread in console-less `pythonw.exe` / frozen builds raises `WinError 1`. Passing `StreamToLogger` (`fileno() == -1`) to `faulthandler.dump_traceback_later()` fails. Holding LMB during OLE drag intentionally parks the Tk loop and would trigger false `[UI-HANG]` dumps.
- **Where it lives in code:** `app/main.py` (`FAULT_LOG_PATH = app.fault.log`), `app/logging_setup.py` (`StreamToLogger`, `SafeStreamHandler`, `SafeRotatingFileHandler`), `app/ui_hang_watchdog.py` (`fault_log_file`, `_lmb_held`, `_watch_loop`).
- **Why it must not be naively "simplified":** Merging `app.fault.log` back into `app.log`, replacing `SafeRotatingFileHandler`/`SafeStreamHandler` with stdlib handlers, or removing `_lmb_held()` breaks crash logging, spams stderr stacks, or produces false hang dumps during normal drag-and-drop.

### 3. VLC HWND mapping timing, mouse-event swallowing, Acrylic AV crash, and async teardown / file locks

- **Symptom / Risk:** Starting VLC before the Tk HWND is mapped leaves a black surface. Native VLC child HWNDs swallow Tk `<Button-1>`, `<Button-3>`, and `<Motion>` events. Enabling `pywinstyles` `"acrylic"` over an embedded VLC HWND causes Windows access violations. Calling `player.stop()` synchronously on the Tk thread (or pumping `Tk.update()`) deadlocks against `TimelineBarWidget._periodic_update` / `BookmarkManager._poll_playback_time` calling `player.get_time()`. Calling `player.stop()` on an already-`Ended` player hangs on Windows. Because `vlc.Media.__del__ is None` in `python-vlc`, every `set_media(media)` must be followed by `media.release()` (and teardown must call `set_media(None)` + `media.release()`) or native `libvlc_media_t` refs and Windows file handles leak. Calling `set_media()` on a still-playing instance crashes or breaks WMV duration parsing (git commit `2a9d027`). Renaming or trashing a previewed video without first calling `release_handles_for_path()` fails with `WinError 32`.
- **Where it lives in code:** `app/main.py:742` (`180 ms` delay before `show_and_play`), `app/video_operations.py` (`_vlc_stop_with_timeout`, `_vlc_release_chain_in_background`, `_shutdown_vlc_player`, `cleanup`, `_pynput_queue` / `_pynput_queue_pump`, `_screen_click_hits_player_window`, `_begin_popup_menu_guard`, `VIBE_PLAYER_ACRYLIC` opt-in guard at L3122-3126, `_schedule_decode_placeholder_checks`, `display_first_frame` play-then-pause), `app/timeline_bar_widget.py:4911`, `app/bookmark_manager.py`.
- **Why it must not be naively "simplified":** Replacing the `pynput` queue pump with Tk bindings breaks clicks/context menus over video; enabling acrylic by default crashes Windows; making `stop()`/`release()` synchronous or dropping `embed_vlc_window(player, 0)` / `media.release()` reintroduces hangs, AV crashes, and locked video files; removing `_saw_playing_since_media_load` breaks short ~1 s clips with false `Ended` cascades.

### 4. Local filenames containing colons misclassified as URLs by `python-vlc`

- **Symptom / Risk:** Valid local paths with `:` after index 1 (e.g., `clip (9:16).mp4`) fail playback and falsely trigger the "broken video" overlay because `vlc.Instance.media_new()` parses the prefix before `:` as a URI scheme (git commit `b920630`).
- **Where it lives in code:** `app/video_operations.py:1900-1917` (`_is_remote_media_mrl`, `_create_media`).
- **Why it must not be naively "simplified":** Calling `media_new(mrl)` unconditionally breaks all local files with colons in their name; only strings matching explicit remote schemes (`http://`, `rtsp://`, `file://`, etc.) may use `media_new()`.

### 5. Pyglet/OpenGL thread ownership, GC access violations, `timeBeginPeriod` stacking, and DirectWrite stall

- **Symptom / Risk:** Running Python GC on the Tk thread frees Pyglet OpenGL buffers and triggers native access violations. Importing `pyglet.app` on the Tk thread instead of `pyglet-worker` fails Pyglet's Win32 thread-ID check. Pyglet 2.x `dispatch_events()` calls `Win32EventLoop.start()` every frame, stacking `timeBeginPeriod` calls. DirectWrite font loading stalls on hybrid-GPU laptops. Because `pyglet.options["garbage_collect"] = False` disables automatic GL resource cleanup, `ImageViewerGPU` must explicitly call `.delete()` on replaced textures (`_upload_texture`) and on the sprite/texture during window teardown strictly on `pyglet-worker`, or each image switch leaks `33–268 MB` of VRAM.
- **Where it lives in code:** `app/main.py` (`_prepare_lightweight_env`: `pyglet.options["garbage_collect"] = False`), `app/image_operations.py:2643-2706` (`_run_pyglet_worker`, `shadow_window=False`, `win32_gdi_font=True`, `_win32_time_period_done` monkey-patch on `Win32EventLoop.start`, `_GPU_STARTUP_TIMEOUT_S = 3.0`, worker-thread-only `window.close()`).
- **Why it must not be naively "simplified":** Re-enabling Pyglet GC, hoisting `import pyglet` to module top level, removing the `Win32EventLoop.start` patch, or closing `pyglet.window.Window` from the Tk thread causes native crashes, hangs, or timer corruption.

### 6. CustomTkinter & Win32 DPI scaling traps

- **Symptom / Risk:**
  - Classic `tk.PanedWindow` detaches `left_frame`/`right_frame` on CTk DPI/scaling updates, leaving `panes()` empty (gray strip); during repair `canvas.winfo_width()` briefly collapses, making the grid flash 1 column.
  - Child `tk.Frame` taller than Win32's 32,767 px GDI limit clips large folders.
  - `iconphoto()` with bitmaps larger than 64 px corrupts Windows non-client caption metrics under per-monitor DPI.
  - CTk `geometry()` expects **logical** (unscaled) pixels while Tk `winfo_reqheight()` / `winfo_screenheight()` return physical/scaled pixels, producing oversized dialogs on HiDPI/4K (git commits `606eb62`, `45c0f7a`, `9d9d9a9`).
  - Combining `state("zoomed")` and `attributes("-fullscreen", True)` breaks multi-monitor fullscreen.
  - Calling `pack_configure()` on `CTkScrollableFrame` detaches `create_window` and destroys `scrollregion`.
  - Unmapped/1x1 canvas renders 8K images tiny in the top-left on HiDPI.
- **Where it lives in code:** `app/vtp_mixin_window_layout.py:279-331` (`_repair_main_horizontal_panes`, `set_initial_split_heights`), `app/vtp_virtual_grid.py:842-867` (`_vg_recalc`, `_vg_last_good_cols`, `canvas.create_window` pooling), `app/vtp_mixin_grid.py:4463-4510` (`update_all_scaling`), `app/video_thumbnail_player.py:194, 419-435` (`_WIN_ICONPHOTO_MAX_PX = 64`), `app/fast_upscale_dialog.py:157-166, 773-847` (`_fit_and_center`, `_hold_hidden`), `app/batch_processing_dialog.py:1947-1975`, `app/timeline_bar_widget.py:298-362` (`_get_dialog_work_area`), `app/upscale_dialog.py:79-82, 1188-1260, 1412-1455` (`_sections_gutter`, `_parent_canvas`), `app/file_operations.py:182-254` (folder 2x2 preview `dpi_k` curve), `app/image_operations.py:553-655` (`_settle_open_fit`), `app/image_compare_dialog.py:201-210, 466-515`, `app/video_operations.py:4037`.
- **Why it must not be naively "simplified":** Replacing pooled `create_window` with a scrolling `Frame` breaks large folders; removing logical-vs-physical scaling math clips HiDPI dialogs; removing `_repair_main_horizontal_panes` or `update_all_scaling`'s explicit `tk scaling` leaves blank/mis-scaled panes on monitor moves.

### 7. Windows dark titlebar, `overrideredirect` dialog occlusion, menu grab freeze, `PhotoImage` RGBA holes, Treeview quirks & panel remount

- **Symptom / Risk:**
  - Tk windows render white titlebars unless DWM attribute `20` (`DWMWA_USE_IMMERSIVE_DARK_MODE`) is set via `GetAncestor(winfo_id(), GA_ROOT=2)`.
  - `overrideredirect(True)` + `-topmost` hides native `filedialog`/`messagebox` behind the viewer.
  - Launching `display_thumbnails()` or dialogs synchronously inside a Tk menu command freezes the UI on Windows before grab release.
  - `tk.PhotoImage` renders transparent RGBA holes as solid black in Tk canvases.
  - Packing `self.tree` before `tree_vsb` collapses the scrollbar to 0 px; programmatic `tree.item(open=True)` skips `<<TreeviewOpen>>`, leaving placeholder dummy rows.
  - `TogglePanelFrame` with `pack_propagate(False)` leaves newly packed CTk textboxes at 0 height until remounted after expand.
  - Clicking an item in a `CTkComboBox` dropdown passes a stray click through to underlying controls.
  - `tk.Canvas.create_arc` renders nothing at `extent=±360`.
  - Plain `TkinterDnD.Tk` stays white without explicit `bg=self.BackroundColor`.
- **Where it lives in code:** `app/dark_dialogs.py:21`, `app/video_operations.py:3179-3257`, `app/image_operations.py:72-104`, `app/image_crop_hud.py:424-480, 1572-1607` (`_with_native_dialogs`), `app/folder_favorites.py:160, 211, 229` (`after(1, ...)` / `after_idle`), `app/vtp_virtual_grid.py:604` (`_vg_flatten_rgba_for_tk`), `app/video_thumbnail_player.py:298, 854, 4592` (`tree_vsb` pack order, `_guard_against_dropdown_clickthrough`, `_ensure_open_tree_branch_populated`, `_heal_open_tree_dummy_rows`, `_remount_bottom_panel_content`), `app/info_panel.py:424-427` (`create_oval` fallback), `app/image_edit_guard.py:152-161` (`after_idle` key binds).
- **Why it must not be naively "simplified":** Dropping any of these guards causes invisible dialogs, frozen menus, black card corners, unscrollable trees, blank Captions/Prompt panels, or accidental clicks behind dropdowns.

### 8. Windows OLE / `tkinterdnd2` drag traps & worker `Event.wait()` modal deadlocks

- **Symptom / Risk:**
  - `<<DragInitCmd>>` fires on micro-shakes during normal clicks or tree expander toggles.
  - Windows OLE drag blocks Tk `after()` timers, breaking timer-based edge autoscroll.
  - `DragEnd` can fire before `Drop`, misclassifying internal drags as external Explorer drops.
  - Starting a progress dialog/worker for a no-op drop races with `tkdnd` OLE teardown and causes native access violations.
  - Windows `ButtonRelease-1` strips Ctrl/Shift modifier state, collapsing multi-selections.
  - Calling `Event.wait()` on a background thread while scheduling a modal Tk dialog (`wait_window()`) via `self.after(0, ...)` deadlocks the UI on Windows (fixed for clipboard paste in `vtp_mixin_legacy_drag.py:1027-1033`, still present in 6 conflict-prompt sites — see `docs/ROADMAP.md`).
- **Where it lives in code:** `app/vtp_mixin_dnd.py` (`_dnd_hold_elapsed_ok`, `_dnd_movement_exceeds_threshold`, `_dnd_maybe_autoscroll_tree`, `_dnd_drag_end`, `_dnd_is_internal_drag_active`, `_dnd_filter_noop_fs_sources`, `_dnd_confirm_and_execute`), `app/vtp_mixin_legacy_drag.py:32-47, 1027-1033`, `app/video_thumbnail_player.py:5460` (`_thumb_last_press_shift` / `_thumb_last_press_ctrl`).
- **Why it must not be naively "simplified":** Removing the hold/distance gates, moving tree autoscroll back to `after()`, removing the no-op filter, or clearing `_dnd_internal_drag` immediately on `DragEnd` causes accidental moves, broken autoscroll, misclassified drops, or native crashes.

### 9. `watchdog.Observer.join()` deadlock & app-directory feedback loop

- **Symptom / Risk:** Joining `watchdog.observers.Observer` on the Tk main thread deadlocks when the emitter thread is blocked inside `self.after(0, ...)` waiting for Tcl. Watching the app directory causes `app.log` writes to trigger an infinite folder-refresh loop.
- **Where it lives in code:** `app/vtp_mixin_window_layout.py:782-785, 911, 954-974` (`_watchdog_stopping`, `_is_watch_forbidden_directory`, detached daemon join thread with `timeout=2.0`, 15 s debounce).
- **Why it must not be naively "simplified":** Making `stop_directory_watcher()` join synchronously or allowing `watchdog` to watch `default_directory` / `thumbnail_cache_path` freezes shutdown or pegs the CPU on continuous refreshes.

### 10. Status-bar `after(100)` loop stacking freeze

- **Symptom / Risk:** Calling `check_status_queue()` from `update_status_bar()` spawned an extra parallel `after(100)` loop on every click/render until the event loop froze (git commit `b251b62`).
- **Where it lives in code:** `app/video_thumbnail_player.py:2456-2474` (`_status_queue_after_id`, inline drain inside `update_status_bar()`).
- **Why it must not be naively "simplified":** Always guard the recurring loop with `_status_queue_after_id is None`; drain synchronously instead of re-arming `after()`.

### 11. SQLite + `dataset` `QueuePool` starvation under multi-threaded workers

- **Symptom / Risk:** SQLAlchemy's default bounded `QueuePool` caused checkout timeouts when ~32 thumbnail workers, DnD workers, and preview threads hit `catalog.db` concurrently. Mixed path casing/Unicode composition caused duplicate rows and cache misses on Windows.
- **Where it lives in code:** `app/database.py:23-26` (`_SQLITE_ENGINE_KWARGS = {"poolclass": NullPool, "connect_args": {"timeout": 60}}`), `Database.normalize_path()` (`abspath` + `normcase` + `NFC`).
- **Why it must not be naively "simplified":** Reverting to default `QueuePool` or lowering the 60 s busy timeout brings back pool-timeout errors during large folder scans. Dropping `NFC` / `normcase` splits catalog entries across equivalent Windows paths.

### 12. FFmpeg stderr pipe deadlock, fragile MPEG/WMV containers, double-rotation & `-fps_mode`

- **Symptom / Risk:** Leaving FFmpeg `stderr=PIPE` un-drained fills the Windows pipe buffer, stalls FFmpeg mid-write, and leaves MP4 files without a `moov` atom. OpenCV hangs or returns bad frames on `.wmv`/`.avi`/`.mpg`/`.mpeg`/`.vob`/`.m2v`/`.m1v`/`.ts`/`.mts`/`.m2ts`. Legacy MPEG-PS/VOB/TS lack PTS (Matroska muxer error `-22`). FFmpeg auto-rotates displaymatrix metadata by default, causing double rotation when combined with manual `transpose`. FFmpeg 5.1+ renamed `-vsync` to `-fps_mode` and FFmpeg 9 dropped `-vsync`.
- **Where it lives in code:** `app/timeline_bar_widget.py:2784, 2833` (`-fflags +genpts+igndts`, `-avoid_negative_ts make_zero`, `_drain_stderr`), `app/video_merge.py:387-430, 579` (`transform_input_args` `-noautorotate`, `baked_video_output_args` `-map_metadata -1 -metadata:s:v:0 rotate=0`, `_drain_stderr`), `app/file_operations.py:476-481, 830-833` (`_OPENCV_FRAGILE_VIDEO_EXTS`, `.wmv`/`.asf` post-`-i` `-ss` retry), `app/timeline_manager.py`, `app/utils.py`, `app/rife_pipeline.py:159` (`-fps_mode passthrough`).
- **Why it must not be naively "simplified":** Dropping the stderr drain thread causes intermittent hangs on long encodes; removing `_OPENCV_FRAGILE_VIDEO_EXTS` causes OpenCV stalls on legacy containers; removing `-noautorotate` + `rotate=0` double-rotates phone videos; switching `-fps_mode` back to `-vsync` breaks modern FFmpeg builds. (Note: `timeline_bar_widget.py` currently omits `transform_input_args` / `baked_video_output_args` — tracked in `docs/ROADMAP.md`.)

### 13. Windows file locks on image/media operations & Pillow performance traps

- **Symptom / Risk:**
  - Unclosed Pillow handles block `os.remove` / `shutil.move` on Windows; VLC teardown needs a brief release window before deleting videos.
  - Pillow PNG `optimize=True` ignores `compress_level` and forces level 9, stalling multi-seconds on 4K images.
  - DJI/MPO multi-resolution JPEGs report `is_animated=True` with `n_frames > 1`.
  - `LANCZOS` takes ~1.5 s on ~9.5k images, and `Image.rotate()` rejects `LANCZOS`.
- **Where it lives in code:** `app/image_loader.py:29-32, 85-86, 111, 189` (`with Image.open` + `.load()` + `.copy()`, `_ANIMATION_FORMATS = {"GIF", "WEBP", "PNG"}`), `app/video_thumbnail_player.py` (`prepare_file_deletion_release_handles`: stop VLC + `0.35 s` sleep, wait up to `22 s` for pending VGrid workers, 28x `0.2 s` delete retries, `MoveFileExW(..., MOVEFILE_DELAY_UNTIL_REBOOT=4)` fallback), `app/batch_processing_dialog.py:396-405` (no `optimize=True` for PNG), `app/image_operations.py:56, 1007`, `app/image_compare_dialog.py:47-48, 1272` (`_HQ_LANCZOS_MAX_SIDE = 4096`), `app/image_crop_hud.py:1395-1404` (`NEAREST` drag -> `BILINEAR` release -> `BICUBIC` apply).
- **Why it must not be naively "simplified":** Dropping `.load()`/`.copy()` reintroduces Windows file-lock errors; adding `optimize=True` to batch PNGs tanks throughput; dropping `_ANIMATION_FORMATS` treats DJI stills as animations.

### 14. PyInstaller frozen-build traps & Windows DLL locks

- **Symptom / Risk:**
  - PyInstaller 6 defaults to `_internal/`, breaking `VibePlayer.exe`'s flat layout expectations for `plugins/`, `tools/`, `catalog.db`, and on-disk SeedVR2 scripts (git commit `0b845ec`).
  - TorchScript inside `kornia` / `einops` (required by BiRefNet `trust_remote_code`) calls `inspect.getsource()`, which fails if packages are PYZ-only.
  - External SeedVR2 runner `.venv` Python cannot read modules inside PyInstaller's `PYZ`.
  - In frozen builds, `sys.executable` is `VibePlayer.exe`, which cannot run `pip` or `venv` directly.
  - Importing freshly pip-upgraded PyTorch inside the running process hits Windows DLL lock `WinError 127` (`c10_cuda.dll`).
  - `ultralytics` pulls in `polars` native runtime junk (`_polars_runtime_32/`, `_polars_runtime.pyd`) that bloats releases.
- **Where it lives in code:** `VibePlayer.spec` (`contents_directory='.'`, `_AI_SOURCE_ON_DISK_PACKAGES = ("kornia", "einops")` via `collect_all`, on-disk `seedvr2_progress.py` / `seedvr2_persistent_worker.py` / `seedvr2_cli_bootstrap.py` / `seedvr2_preview_hook.py`, `open_clip` datas), `app/main.py:12-22` (`--vibe-spandrel-job` self-re-exec), `app/spandrel_worker_host.py:30`, `app/seedvr2_runner_setup.py` (`find_venv_base_python` rejects frozen `sys.executable`), `app/birefnet_weights_setup.py:345-366` (`resolve_birefnet_pip_python`, `_probe_torch_cuda_subprocess`), `app/vtp_mixin_birefnet.py:356` (relaunch offer), `scripts/verify_release_bundle.py`, `scripts/split_release.py` (`JUNK_PREFIXES`/`JUNK_FILENAMES`).
- **Why it must not be naively "simplified":** Removing `contents_directory='.'`, changing `collect_all` to `hiddenimports`, removing the 4 on-disk SeedVR2 scripts, or verifying newly installed Torch in-process breaks portable builds and live upgrades.

### 15. GPU / AI runtime traps & PortAudio startup crash

- **Symptom / Risk:**
  - `proc.terminate()` leaves child CUDA processes holding VRAM on Windows.
  - BiRefNet FP16 produces all-NaN masks on `torch 2.9` / `cu130`.
  - SeedVR2 `sageattn_2` crashes under `keep_vram=True` (`"Pointer argument cannot be accessed from Triton (cpu tensor?)"`); ComfyUI-native `int8_convrot`/`nvfp4`/`mxfp8`/`_int8.` safetensors fail with meta-tensor/gradient errors.
  - ComfyUI-SeedVR2 logs contain emoji characters that crash Windows `cp1250` consoles.
  - Topaz Photo AI `tpai.exe` crashes on numeric CLI override flags and can exit with `0xC0000409` even after writing a valid output image.
  - Probing audio devices via `sounddevice` (PortAudio) during startup or heavy UI/DPI moves caused hard crashes.
- **Where it lives in code:** `app/seedvr2_worker_host.py` (`kill_process_tree` using `taskkill /F /T /PID` with `CREATE_NO_WINDOW`), `app/birefnet_pipeline.py:154-158, 232-246` (forced `model.float()`, NaN/Inf/empty-mask guards), `app/plugins/upscalers/seedvr2_plugin.py:55-86, 157-177, 1097-1102` (`PYTHONIOENCODING=utf-8`, `PYTHONUTF8=1`, attention & quant guards), `app/topaz_pipeline.py:62-108, 293-301` (HKCU `autopilotUpscalingFactor` / `autopilotUpscalingType` patch, output-file check on crash exit), `app/video_operations.py` (`get_audio_devices` lazy import), `app/video_thumbnail_player.py:534` (deferred to Preferences open).
- **Why it must not be naively "simplified":** Replacing `taskkill /F /T` with `terminate()` leaks VRAM; switching BiRefNet back to FP16 on Torch 2.9/cu130 outputs empty masks; dropping `PYTHONUTF8=1` breaks non-ASCII Windows locales; removing Topaz's HKCU patch triggers CLI crashes; probing `sounddevice` at startup reintroduces PortAudio crashes.
