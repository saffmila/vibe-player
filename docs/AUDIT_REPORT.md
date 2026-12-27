# Vibe Player — Desktop Systems & Performance Audit Report (Windows)

- **Audit Target:** Vibe Player (Windows desktop media manager & player — Python 3.11 `venv`, CustomTkinter, `python-vlc`, optional Pyglet/OpenGL still-image viewer, SQLite via `dataset`, FFmpeg, local CLIP/OpenCLIP/YOLOv8 autotagging, dynamic `app/plugins/`).
- **Measured Environment:** Windows HiDPI display (`scale_factor=2.5`, `240 DPI`), non-interactive profiling via `NOPAUSE=1` against the unmodified `profiling/*.bat` harness (`profiling/_run_single_profile.bat` -> `profiling/_profile_wrapper.py` -> `app/run_profiling.py`).
- **Methodology:** All 12 baseline `cProfile` runs were executed and analyzed directly via Python's `pstats` (`tottime`, `cumtime`, `print_callers`, `print_callees`), combined with line-level static inspection of hot-path `.py` modules, `python-vlc` refcount inspection, and SQLite `EXPLAIN QUERY PLAN` verification. Every recommendation honors `AGENTS.md` Hard Rules #1–#6 and `docs/PROBLEMS_AND_FIXES.md` #1–#15.

---

## Resolution Status (Wave 1 & Wave 2)

Wave 1 and Wave 2 on branch `perf/wave-1-fixes` completed all 10 Tier 1 items (`T1-01`–`T1-10`) plus the runtime-bug and lazy-plugin fixes in `T2-05`. Re-running the profiling harness against the updated branch verified the following Before vs. After metrics:

| Scenario / Metric | Before (Baseline) | After (Wave 1 & 2) | Delta / Notes |
| --- | --- | --- | --- |
| Startup (`--startup`) total | `8.781s` | `5.252s` | `-3.529s` (`-40.2%`) |
| `VideoThumbnailPlayer.__init__` (`--startup`) | `3.938s` | `2.333s` | `-1.605s` |
| `PluginManager` scan (`--startup`) | `5.192s` (eager `torch`) | `39 ms` (no `torch`) | Lazy `generate_tags_ilektra` import |
| `_sync_window_dpi_from_hwnd` (`--startup`) | `0.534s` | `0.000s` | Skips redundant `update_idletasks()` |
| `_apply_windows_immersive_dark_titlebar` (`--startup`) | `0.369s` | `0.001s` | Cached styled root HWND |
| `_thread.lock.acquire` (`--startup`) | `0.320s` | `0.003s` | Eliminated background `torch` import contention |
| `Database.__init__` (`--startup`) | `2 calls` | `1 call` | Removed unused `info_panel.db` |
| Folder Tree (`--tree`) total | `13.041s` | `11.834s` | `-1.207s` |
| `win32api.GetVolumeInformation` (`--tree`) | `12 calls` (`0.074s`) | `6 calls` (`0.026s`) | Single drive-label pass shared with Google Drive lookup |
| Tree Stress (`--treestress`) total | `12.321s` | `10.522s` | `-1.799s` |
| `_apply_windows_immersive_dark_titlebar` (`--treestress`) | `0.594s` | `0.001s` | `-0.593s` |

---

### 1. Profiling Summary Table

| Scenario | Output .prof | Total Runtime | Top 2 Hotspots (file:func + cumtime/tottime) | Key Observation |
| --- | --- | --- | --- | --- |
| Startup (`--startup`) | `profiling/profile_startup.prof` | `8.781s` (`1,191,167` calls) | 1. `{method 'call' of '_tkinter.tkapp'}` (`4.328s` cum / `4.119s` tot, `28,339/18,703` calls)<br>2. `app/video_thumbnail_player.py:268(__init__)` (`3.938s` cum / `0.003s` tot) & `app/video_thumbnail_player.py:1(<module>)` (`2.959s` cum; `nt.stat` `0.823s` tot / `4,253` calls, `io.open_code` `0.698s` tot / `811` calls) | Cold boot pays `2.959s` in top-level imports (`file_operations.py` `1.694s`, `database.py`->`dataset`/`alembic` `0.960s`, `info_panel.py` `0.274s`, `video_operations.py` `0.223s`) + `3.938s` in `__init__` (`setup_gui` `0.589s`, hidden `TimelineBarWidget.__init__` `0.508s`, `InfoPanelFrame.__init__` `0.334s`) + redundant `update_idletasks()` passes (`_sync_window_dpi_from_hwnd` `0.534s`, `_apply_geometry_fix` `0.442s`, `_apply_windows_immersive_dark_titlebar` `0.369s`). Concurrently, `PluginManager.load_plugins()` eagerly imports `generate_tags_ilektra.py` -> `torch` + CUDA probe over **5.192s** wall-clock (`_thread.lock.acquire` `0.320s` tot on main thread). |
| Visible Thumbnails (`--visiblethumbnails`) | `profiling/profile_visiblethumbnails.prof` | `2.664s` (`731,145` calls) | 1. `app/video_thumbnail_player.py:1(<module>)` (`2.572s` cum / `0.001s` tot)<br>2. `nt.stat` (`0.660s` tot, `3,998` calls) & `io.open_code` (`0.588s` tot, `797` calls) via `app/file_operations.py:1(<module>)` (`1.426s` cum) | Exited cleanly (`RC=0`) before GUI init because `profiling/local/profile_paths_single.txt` / `VIBE_PLAYER_PROFILE_VISIBLE_FOLDERS` is unconfigured. Isolates pure cold-import cost (`2.572s`) and proves `sqlite3.Connection.execute` (`0.008s`) runs at import time via `app/info_panel.py:18` (`db = Database()`, `0.053s` cum). |
| Grid Sweep Conservative (`--grid --workers 4 --batch 12`) | `profiling/prof_w4_b12.prof` | `6.245s` (`1,124,027` calls) | 1. `app/video_thumbnail_player.py:268(__init__)` (`3.398s` cum; `_tkinter.tkapp.call` `2.136s` cum / `2.043s` tot, `23,582/17,851` calls)<br>2. `app/video_thumbnail_player.py:1(<module>)` (`2.753s` cum; `nt.stat` `0.760s` tot / `4,237` calls, `io.open_code` `0.640s` tot) | Exited cleanly (`RC=0`) prior to `mainloop()` due to unconfigured `VIBE_PLAYER_PROFILE_GRID_FOLDERS`. `_thread.lock.acquire` took `0.293s` tot (`38` calls). |
| Grid Sweep Balanced (`--grid --workers 8 --batch 24`) | `profiling/prof_w8_b24.prof` | `6.715s` (`1,124,039` calls) | 1. `app/video_thumbnail_player.py:268(__init__)` (`3.544s` cum; `_tkinter.tkapp.call` `2.249s` cum / `2.149s` tot, `23,582/17,851` calls)<br>2. `app/video_thumbnail_player.py:1(<module>)` (`3.008s` cum; `nt.stat` `0.851s` tot / `4,237` calls, `io.open_code` `0.732s` tot) | Same clean early-exit baseline (`+0.470s` vs `4/12` from import/DLL load jitter; `_ctypes.LoadLibrary` `0.291s` tot across `9` calls; `_apply_windows_immersive_dark_titlebar` `0.557s` cum). |
| Grid Sweep Aggressive (`--grid --workers 16 --batch 48`) | `profiling/prof_w16_b48.prof` | `6.615s` (`1,124,043` calls) | 1. `app/video_thumbnail_player.py:268(__init__)` (`3.653s` cum; `_tkinter.tkapp.call` `2.318s` cum / `2.223s` tot, `23,582/17,851` calls)<br>2. `app/video_thumbnail_player.py:1(<module>)` (`2.834s` cum; `nt.stat` `0.800s` tot, `_thread.lock.acquire` `0.385s` tot / `38` calls) | Same clean early-exit baseline (`+0.370s` vs `4/12`, `-0.100s` vs `8/24`); call count increases by only `+16` calls from `4/12` to `16/48`. Exposes that `VtpVirtualGridMixin` ignores `thumb_batch_size` and clamps active workers at `_vg_gen_limit = 6`. |
| Folder Switching (`--cprofile-switching`) | `profiling/profile_switching.prof` | `2.883s` (`731,169` calls) | 1. `app/video_thumbnail_player.py:1(<module>)` (`2.803s` cum) -> `app/file_operations.py:1(<module>)` (`1.745s` cum)<br>2. `app/database.py:1(<module>)` (`0.956s` cum -> `dataset`/`alembic` `0.924s`, `setuptools` `0.563s`, `sqlalchemy` `0.507s`; `nt.stat` `0.715s` tot) | Exited cleanly (`RC=0`) due to unconfigured `VIBE_PLAYER_PROFILE_SWITCH_FOLDERS`. Code inspection also confirmed that when folders *are* configured, inner `cProfile.Profile().enable()` at `app/run_profiling.py:1009` hijacks `_profile_wrapper.py`'s outer `sys.setprofile` hook, leaving `profiling/profile_switching.prof` truncated to startup while writing actual switching stats to `app/switching_cprofile.prof`. |
| Wide Folders (`--widefolders`) | `profiling/profile_widefolders.prof` | `7.992s` (`1,136,956` calls) | 1. `app/video_thumbnail_player.py:268(__init__)` (`4.076s` cum; `_tkinter.tkapp.call` `3.039s` cum / `2.928s` tot, `24,577/18,520` calls)<br>2. `app/video_thumbnail_player.py:1(<module>)` (`3.411s` cum; `nt.stat` `0.929s` tot / `4,241` calls, `io.open_code` `0.844s` tot, `_thread.lock.acquire` `0.412s` tot) | Runs full `__init__`, sets `folder_view_mode` to `"Wide"`, and closes cleanly via `_close_profile_app` (`0.398s` cum) when `VIBE_PLAYER_PROFILE_WIDE_FOLDERS` is unconfigured. |
| Folder Tree (`--tree`) | `profiling/profile_tree.prof` | `13.041s` (`1,421,746` calls) | 1. `_tkinter.tkapp.mainloop` (`7.005s` cum / `4.461s` tot) & `_tkinter.tkapp.call` (`4.064s` cum / `3.880s` tot, `39,675/30,486` calls)<br>2. `app/video_thumbnail_player.py:268(__init__)` (`3.433s` cum), `app/vtp_mixin_grid.py:4604(_apply_geometry_fix)` (`0.674s` cum, `2` calls), & `app/video_thumbnail_player.py:4979(process_directory)` (`0.337s` cum, `119` calls) | Full live workload: `populate_tree` (`2` calls, `0.105s` cum) executes `12` synchronous `win32api.GetVolumeInformation` calls (`0.074s` tot); **`51.6%`** (`0.174s` of `0.337s` cum, `232` calls) of `process_directory` is spent in `logging.debug()` disk writes rather than `nt.scandir` (`0.025s` tot). Also exercises `activate_virtual_grid` (`0.056s` cum) via startup folder restore. |
| Tree Stress (`--treestress`) | `profiling/profile_tree_stress.prof` | `12.321s` (`1,470,137` calls) | 1. `_tkinter.tkapp.call` (`3.900s` cum / `3.735s` tot, `43,399/34,281` calls) & `_tkinter.tkapp.mainloop` (`5.879s` cum / `3.545s` tot)<br>2. `app/video_thumbnail_player.py:268(__init__)` (`3.463s` cum), `app/video_thumbnail_player.py:187(_apply_windows_immersive_dark_titlebar)` (`0.594s` cum, `2` calls), & `app/video_thumbnail_player.py:4979(process_directory)` (`0.299s` cum, `125` calls) | Full live tree-expansion stress: `open_node` (`6` calls, `0.040s` cum) spends `60%` (`0.024s`) in `_heal_open_tree_dummy_rows` (`1,302` calls to `_populate_open_tree_node_if_dummy`); across all `125` `process_directory` calls, `logging.debug` (`241` calls, `0.150s` cum) consumes **`50.2%`** of total directory-expansion time vs `0.021s` for `nt.scandir`. |
| Selection Stress (`--selection`) | `profiling/profile_selection.prof` | `7.669s` (`1,198,240` calls) | 1. `app/video_thumbnail_player.py:268(__init__)` (`3.158s` cum; `_tkinter.tkapp.call` `3.227s` cum / `3.080s` tot, `28,571/19,560` calls)<br>2. `app/vtp_mixin_window_layout.py:340(set_initial_split_heights)` (`1.054s` cum, `3` calls -> `update_sash_safely` `0.640s` cum) | Enters `mainloop()` (`1.779s` cum) through the `1000 ms` sash layout timer, then exits cleanly (`RC=0`) at `start_test()` (`0.218s` cum) due to unconfigured `VIBE_PLAYER_PROFILE_SELECTION_DIR`. |
| Timeline Performance (`--timeline`) | `profiling/profile_timeline.prof` | `7.059s` (`1,198,214` calls) | 1. `app/video_thumbnail_player.py:268(__init__)` (`2.909s` cum; `_tkinter.tkapp.call` `3.056s` cum / `2.918s` tot, `28,567/19,556` calls)<br>2. `app/vtp_mixin_window_layout.py:340(set_initial_split_heights)` (`0.948s` cum, `3` calls) & `_apply_windows_immersive_dark_titlebar` (`0.519s` cum, `2` calls) | Enters `mainloop()` (`1.570s` cum), then exits cleanly (`RC=0`) at `start_test()` (`0.209s` cum) due to unconfigured `VIBE_PLAYER_PROFILE_VIDEO_DIR`. |
| Timeline Thumb Pipeline (`--thumbpipeline`) | `profiling/profile_timeline_thumbs.prof` | `8.100s` (`1,196,243` calls) | 1. `app/video_thumbnail_player.py:268(__init__)` (`3.466s` cum; `_tkinter.tkapp.call` `3.755s` cum / `3.590s` tot, `28,526/19,515` calls)<br>2. `app/vtp_mixin_grid.py:4604(_apply_geometry_fix)` (`0.557s` cum, `2` calls) & `_apply_windows_immersive_dark_titlebar` (`0.555s` cum, `2` calls) | Enters `mainloop()` (`1.835s` cum), then exits cleanly (`RC=0`) at `start_test()` (`0.468s` cum) due to unconfigured `VIBE_PLAYER_PROFILE_VIDEO_DIR`. |

#### Git Hygiene Verification
Running `git status --short` after executing all 12 profiling scripts confirmed zero tracked or untracked `.prof` files appear in git status: all `profiling/*.prof` outputs are ignored by `.gitignore:73` (`*.prof`), alongside `profiling/*_tottime.txt`, `profiling/*_cumtime.txt`, and `app/*_cprofile.txt` (`.gitignore:74-75, 98`). Note that `--cprofile-grid` and `--cprofile-switching` write inner profiles into `app/thumbnail_grid_cprofile.prof` and `app/switching_cprofile.prof` (also covered by global `*.prof`, though lingering in `app/` during local runs).

#### Grid Worker/Batch Sweep Comparison (`4/12` vs `8/24` vs `16/48`)

| Config | Output .prof | Total Runtime | Total Calls | `_tkinter.tkapp.call` (tot / cum) | `VideoThumbnailPlayer.__init__` (cum) | `_thread.lock.acquire` (tot) |
| --- | --- | --- | --- | --- | --- | --- |
| Workers `4`, Batch `12` | `prof_w4_b12.prof` | `6.245s` | `1,124,027` | `2.043s` / `2.136s` | `3.398s` | `0.293s` (`38` calls) |
| Workers `8`, Batch `24` | `prof_w8_b24.prof` | `6.715s` | `1,124,039` | `2.149s` / `2.249s` | `3.544s` | `<0.060s` (`_ctypes.LoadLibrary` `0.291s`) |
| Workers `16`, Batch `48` | `prof_w16_b48.prof` | `6.615s` | `1,124,043` | `2.223s` / `2.318s` | `3.653s` | `0.385s` (`38` calls) |

- **Empirical takeaway (unconfigured checkout):** Because `profiling/local/profile_paths_single.txt` and `VIBE_PLAYER_PROFILE_GRID_FOLDERS` are absent, `profile_grid_render()` (`app/run_profiling.py:184-200`) schedules `app.after(1000, ...)` and immediately `return`s **without entering `app.mainloop()`**. The `+0.470s` (`4/12 -> 8/24`) and `+0.370s` (`4/12 -> 16/48`) deltas reflect cold import/DLL load jitter and main-thread lock contention against the background `PluginManager` `torch` import thread (`+16` total function calls across the sweep).
- **Architectural bottleneck regime (live Virtual Grid with folders configured):** Even when folders are supplied, `apply_overrides()` (`app/run_profiling.py:77-83`) mutates `app.executor._max_workers = workers` and `app.thumb_batch_size = batch`, **neither of which scales the active Virtual Grid** (`VtpVirtualGridMixin`, `app/vtp_virtual_grid.py`):
  1. `self.thumb_batch_size` is **never read** by `VtpVirtualGridMixin` (it is used only by the legacy widget-per-thumbnail `process_thumbnail_batch()` path in `app/vtp_mixin_grid.py`).
  2. `_vg_pump_async_generation()` (`app/vtp_virtual_grid.py:85, 2581-2598`) hard-caps concurrent `self.executor.submit()` jobs at `self._vg_gen_limit = 6`. Effective concurrency therefore saturates at `min(workers, 6)` (`4 -> 6 -> 6`, zero scaling from `8/24` to `16/48`).
  3. Under real media loads, cold thumbnail decoding is **artificial-queue-cap + I/O- and subprocess-bound** (FFmpeg subprocess spawns and Pillow disk reads release the GIL but are throttled to 6 in-flight jobs), whereas warm-cache folder opens and scrolling are **UI-thread-bound** (Tcl/Tk canvas/widget `call`s, `ImageTk.PhotoImage` uploads via `after(0, _vg_apply_generated_thumb)`, and synchronous `os.stat()` calls inside `ThumbnailCache.get()`).

---

### 2. Executive Triage Matrix

| ID | Source (cProfile / Static) | Category | Location | Impact (Perf / Stability / Maint) | Regression Risk | Touched Files | Tier |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `T1-01` | cProfile + Startup Log | Cold Startup / GIL & CUDA | `app/plugins/clip_yolo_plugin.py`, `app/generate_tags_ilektra.py` | **Perf [HIGH] / Stability [HIGH]** — Eliminates `5.192s` background `import torch` + CUDA init on every cold boot, removing `0.293s–0.412s` main-thread `_thread.lock` contention & idle CUDA context | Low | 2 | `[DONE]` Tier 1 — Quick Win |
| `T1-02` | cProfile | Tree / Production I/O | `app/logging_setup.py` | **Perf [HIGH]** — Cuts `process_directory` tree-expansion time by `50.2%–51.6%` (`0.150s–0.174s` of `0.299s–0.337s` spent in `logging.debug` disk writes) in non-`--debug` runs | Low | 1 | `[DONE]` Tier 1 — Quick Win |
| `T1-03` | cProfile | Cold Startup / SQLite | `app/info_panel.py` | **Perf [MEDIUM] / Stability [MEDIUM]** — Deletes unused import-time `db = Database()` (`0.047s–0.053s` cum), eliminating duplicate SQLAlchemy engine, duplicate `is_cached` scan, and duplicate `_cached_paths_set` RAM | Very Low | 1 | `[DONE]` Tier 1 — Quick Win |
| `T1-04` | Static | Windows File Locks & Data Safety | `app/video_thumbnail_player.py`, `app/info_panel.py` | **Stability [HIGH]** — Fixes `[WinError 32]` on `.mp4` rename, stops Recycle Bin delete from failing on VLC lock and silently falling back to permanent `os.remove()`, fixes `vlc.Media` refcount leak & double VLC instance leak in `ensure_preview_player()` | Low | 2 | `[DONE]` Tier 1 — Quick Win |
| `T1-05` | Static | GPU / OpenGL VRAM Leak | `app/image_operations.py` | **Stability [HIGH] / Perf [HIGH]** — Eliminates `33–268 MB`/image OpenGL `Texture` VRAM leak on every `ImageViewerGPU` navigation/rotate/flip/resize under `pyglet.options['garbage_collect'] = False` | Low | 1 | `[DONE]` Tier 1 — Quick Win |
| `T1-06` | Static + `EXPLAIN QUERY PLAN` | SQLite Indexing, Integrity & Fsync | `app/database.py`, `app/video_thumbnail_player.py` | **Perf [HIGH] / Stability [HIGH]** — Eliminates `SCAN files` full-table scans on wide-folder prefix `LIKE` & startup `is_cached=1`, fixes silent keyword loss (`WHERE id IS NULL` after `add_entry`), and replaces `O(N)` UI-thread `remove_entry` fsync commits with 1 bulk `DELETE` | Low | 2 | `[DONE]` Tier 1 — Quick Win |
| `T1-07` | cProfile | Cold Startup / Tk Layout | `app/video_thumbnail_player.py`, `app/timeline_bar_widget.py` | **Perf [HIGH]** — Saves `0.89s+` of redundant startup `update_idletasks()` passes (`_sync_window_dpi_from_hwnd` `0.533s`, duplicate `_apply_windows_immersive_dark_titlebar` `0.366s`) and stops spawning a dummy `TimelineBarWidget` worker thread for `video_path=None` | Low | 2 | `[DONE]` Tier 1 — Quick Win |
| `T1-08` | Static | File Handles, Cache & UI Stalls | `app/file_operations.py`, `app/utils.py` | **Stability [HIGH] / Perf [MEDIUM]** — Closes leaked Pillow file handle on cached video `.jpg` (`Image.open` without `with`/`.load()`), removes `O(N)` UI-thread `os.stat()` from `ThumbnailCache.get()`, adds lock/size-key/LRU cap | Low | 2 | `[DONE]` Tier 1 — Quick Win |
| `T1-09` | cProfile | Folder Tree / Win32 I/O | `app/video_thumbnail_player.py` | **Perf [MEDIUM]** — Halves synchronous `win32api.GetVolumeInformation` calls (`12 -> 6`, `0.074s -> ~0.037s` on SSD; avoids multi-second double-hangs on sleeping USB/SMB drives) and prevents duplicate root nodes | Low | 1 | `[DONE]` Tier 1 — Quick Win |
| `T1-10` | Static | Frozen Build / Packaging | `VibePlayer.spec`, `scripts/split_release.py` | **Stability [HIGH (Frozen)]** — Prevents guaranteed `ModuleNotFoundError: No module named 'topaz_pipeline'` in PyInstaller builds and routes `spandrel` consistently in split releases | Low | 2 | `[DONE]` Tier 1 — Quick Win |
| `T2-01` | Static | Concurrency / UI Deadlock | `app/vtp_mixin_dnd.py`, `app/vtp_mixin_legacy_drag.py`, `app/vtp_mixin_grid.py`, `app/vtp_mixin_upscale.py`, `app/vtp_mixin_birefnet.py` | **Stability [HIGH]** — Eliminates 6 worker `threading.Event.wait()` + `after(0, open_conflict_dialog)` Windows UI deadlocks | Medium | 5 | **Tier 2 — Structural** |
| `T2-02` | Static | Subprocess Pipes & Thread Leaks | `app/rife_pipeline.py`, `app/seedvr2_worker_host.py` | **Stability [HIGH]** — Prevents RIFE/FFmpeg pipe-buffer deadlocks (`stdout/stderr=PIPE` undrained) + orphan GPU child processes, and stops `SeedVR2WorkerHost._read_event` from leaking a competing `stdout.readline()` daemon thread every `0.75s` | Medium | 2 | **Tier 2 — Structural** |
| `T2-03` | cProfile | Cold Startup Imports & Lazy Bottom Panel | `app/video_thumbnail_player.py`, `app/gui_elements.py`, `app/utils.py`, `app/video_operations.py` | **Perf [MEDIUM-HIGH]** — Cuts `2.959s` module-import tax (`cv2`, `pymediainfo`, `vlc`, `pynput`, unused `chardet`/`sqlite3`) and defers `0.833s` of collapsed bottom-panel widgets (`TimelineBarWidget` `0.508s`, `PromptPreviewWidget` `0.172s`, `CaptionEditorWidget` `0.153s`) until first expand | Medium | 4 | **Tier 2 — Structural** |
| `T2-04` | cProfile + Static | VGrid Scaling, Thread Safety, Teardown & Harness | `app/vtp_virtual_grid.py`, `app/video_thumbnail_player.py`, `app/database.py`, `app/run_profiling.py` | **Perf [MEDIUM] / Stability [MEDIUM]** — Wires `_vg_gen_limit` to worker overrides, moves Wide-folder N+1 DB stats off UI thread, synchronizes `selected_thumbnails` / `_entry_cache` / `_cached_paths_set`, completes `_teardown_and_destroy()`, and fixes nested `cProfile` hijack in `--cprofile-grid`/`--cprofile-switching` | Medium | 4 | **Tier 2 — Structural** |
| `T2-05` | Static | Runtime Bugs, Plugin Lazy-Load & Dead Code | `app/vtp_mixin_grid.py`, `app/video_thumbnail_player.py`, `app/plugin_manager.py`, `app/image_operations_legacy.py`, `app/demo_tools.py` | **Stability [MEDIUM] / Maint [LOW]** — Fixes `_format_thumb_duration` missing `@staticmethod`, `self.memory_cache.clear()` `AttributeError` on `bool`, `run_plugin_by_name` prefix mismatch, `sort_thumbnails` rating N+1, linear eager instantiation in `get_upscale_plugin()`, and removes dead hardcoded harnesses/shims | Low-Medium | 5 | `[DONE]` Tier 2 — Structural *(dead files `image_operations_legacy.py`/`demo_tools.py`, dead harnesses, and `sort_thumbnails` rating N+1 intentionally left untouched)* |
| `T3-01` | cProfile + Landmine #1 | Tcl/Tk Font GC Patch | `app/tk_font_gc_fix.py`, `app/info_panel.py` | Negligible cost (`<0.002s` tot); prevents unrecoverable `Font.__del__` + `Thread.start()` deadlock | **Critical** | — | **Tier 3 — Leave Alone** |
| `T3-02` | cProfile + Landmine #6 | Pooled Canvas VGrid & PanedWindow Repair | `app/vtp_virtual_grid.py`, `app/vtp_mixin_window_layout.py` | `set_initial_split_heights` (`0.443s–1.054s` cum) runs once post-init; avoids Win32 `32,767 px` GDI clip and blank detached CTk HiDPI panes | **High** | — | **Tier 3 — Leave Alone** |
| `T3-03` | Static + Landmines #3, #4 | VLC Async Stop, `pynput` Pump & `media_new_path` | `app/video_operations.py` | Required because VLC child HWNDs swallow Tk mouse events, sync `stop()` deadlocks against `get_time()`, `stop()` on `Ended` hangs, and `media_new` misparses `:` in local filenames | **Critical** | — | **Tier 3 — Leave Alone** |
| `T3-04` | Static + Landmine #5 | `pyglet-worker` Thread, `garbage_collect=False` & Win32 Timer Patch | `app/image_operations.py`, `app/main.py` | Prevents cross-thread GL buffer access violations, Win32 thread-ID crashes, `timeBeginPeriod` stacking, and DirectWrite stalls | **Critical** | — | **Tier 3 — Leave Alone** |
| `T3-05` | Static + Landmine #11 | SQLAlchemy `NullPool`, 60s Busy Timeout & `dataset` Schema Sync | `app/database.py` | Prevents `QueuePool` checkout timeouts across 32+ workers; manual `alembic.ini` scaffolding adds complexity for zero runtime gain on a single-table DB | **High** | — | **Tier 3 — Leave Alone** |
| `T3-06` | Static + Landmine #14 | `vtp_mixin_legacy_drag.py` & Flat PyInstaller Layout (`contents_directory='.'`) | `app/vtp_mixin_legacy_drag.py`, `VibePlayer.spec` | Owns active `Ctrl+C/X/V` `CF_HDROP` clipboard & tree scroll; flat layout + on-disk `kornia`/`einops`/SeedVR2 scripts are required by TorchScript `inspect.getsource()` and external runner `.venv` | **Critical** | — | **Tier 3 — Leave Alone** |

---

### 3. Detailed Findings (`[HIGH]`, `[MEDIUM]`, `[LOW]`)

#### 3A. Measured Hotspots (cProfile)

##### `[HIGH]` `T1-01` (Tier 1) — Eager `torch` & CUDA Initialization During Background Plugin Discovery at Startup
- **Exact location:** `app/plugins/clip_yolo_plugin.py` (module top-level L10–14, `ClipYoloPlugin.run` L44–57) and `app/generate_tags_ilektra.py` (`get_device` L31–43, `configure_ssl_certificates` L90–105).
- **Evidence / Mechanism:**
  - `VideoThumbnailPlayer.__init__` (`app/video_thumbnail_player.py:279`) spawns a daemon thread calling `PluginManager.load_plugins()` (`app/plugin_manager.py:114-141`).
  - `load_plugins()` calls `spec.loader.exec_module(module)` **before** checking `_should_lazy_load()`.
  - `app/plugins/clip_yolo_plugin.py:14` eagerly executes `from generate_tags_ilektra import run_tagging_pipeline` at module import time (and line 10 appends a non-existent `../../tag_engine` path).
  - `app/generate_tags_ilektra.py:43` executes `device = get_device()` at module top level, which runs `import torch; torch.cuda.is_available(); torch.cuda.device_count()`, alongside top-level `from tqdm import tqdm` (L25) and `configure_ssl_certificates()` -> `import certifi` (L105).
  - In the `profile_startup.prof` run log, `[PluginManager] plugins.birefnet_plugin registered (lazy load)` logged at `14:41:17.876`, followed by a **5.192s** stall until `Loaded generate_tags_ilektra` at `14:41:23.060` and `plugins.clip_yolo_plugin registered (lazy load)` at `14:41:23.068`. While `torch` loads in the background, the main Tk thread spends `0.293s–0.412s` `tottime` in `{method 'acquire' of '_thread.lock' objects}` (`profile_startup.prof`: `0.320s` across `41` calls; `prof_w16_b48.prof`: `0.385s` across `38` calls; `profile_widefolders.prof`: `0.412s` across `38` calls) and allocates a CUDA context even when the user never invokes autotagging.
- **Proposed minimal fix:** Move `from generate_tags_ilektra import run_tagging_pipeline` inside `ClipYoloPlugin.run()` and delete the stale `sys.path.append(... "../../tag_engine")` line. In `app/generate_tags_ilektra.py`, replace module-level `device = get_device()` and `configure_ssl_certificates()` with a lazy `_ensure_runtime_initialized()` helper called from `run_tagging_pipeline()` and `load_vit_extra_model()`.
- **Landmine check:** Directly enforces `AGENTS.md` Hard Rule #3 (*"Heavy ML/CUDA imports stay lazy"*). Does not touch `TAGS_DIR` (`sys._MEIPASS`) resolution, `VibePlayer.spec`, or `tk_font_gc_fix`.

##### `[HIGH]` `T1-02` (Tier 1) — Unconditional `logging.DEBUG` File Logging Consuming >50% of Tree Expansion Time
- **Exact location:** `app/logging_setup.py` (`setup_logging`, L86–114; specifically `logger.setLevel(logging.DEBUG)` at L92).
- **Evidence / Mechanism:**
  - `setup_logging(debug: bool = False)` sets the root logger to `logging.DEBUG` unconditionally, routing every `logging.debug(...)` call in production through `SafeRotatingFileHandler` (acquiring global logging locks, formatting, checking rollover bytes, and writing/flushing UTF-8 to `app/app.log` synchronously on the Tk UI thread).
  - Verified `pstats` callee breakdown of `app/video_thumbnail_player.py:4979(process_directory)`:
    - `profile_tree.prof`: `119` calls, `0.337s` `cumtime` — **`logging.debug` (`232` calls) consumes `0.174s` `cumtime` (`51.6%`)**, compared to `nt.scandir` (`119` calls) at `0.025s` `tottime` and `isdir` (`119` calls) at `0.042s` `cumtime`.
    - `profile_tree_stress.prof`: `125` calls, `0.299s` `cumtime` — **`logging.debug` (`241` calls) consumes `0.150s` `cumtime` (`50.2%`)**, compared to `nt.scandir` (`125` calls) at `0.021s` `tottime`.
- **Proposed minimal fix:** Change `app/logging_setup.py:92` to `logger.setLevel(logging.DEBUG if debug else logging.INFO)` (optionally honoring `os.environ.get("VIBE_LOG_LEVEL")` when explicitly set).
- **Landmine check:** Preserves `SafeRotatingFileHandler` (`WinError 32` rollover guard), `SafeStreamHandler` (`WinError 1` console-less guard), `StreamToLogger.fileno() == -1`, and `app.fault.log` separation (`docs/PROBLEMS_AND_FIXES.md` #2).

##### `[MEDIUM]` `T1-03` (Tier 1) — Unused Module-Level `db = Database()` in `app/info_panel.py` Doubles Startup SQLite Init
- **Exact location:** `app/info_panel.py` (L8 `from database import Database`, L18 `db = Database()`).
- **Evidence / Mechanism:**
  - Repository-wide search confirmed **0 references** to `info_panel.db` anywhere in `app/`.
  - In `profile_startup.prof`, `app/database.py:30(__init__)` executes **`ncalls=2`** (`0.065s` total `cumtime`): first at import time inside `app/info_panel.py:1(<module>)` (`0.047s` cumtime out of `0.274s`; `0.053s` in `profile_visiblethumbnails.prof`, proving SQLite executes even before `VideoThumbnailPlayer` is instantiated), and a second time inside `VideoThumbnailPlayer.__init__` (`app/video_thumbnail_player.py:598`, `0.018s` cumtime).
  - Leaks a second SQLAlchemy `Engine`, runs `PRAGMA table_info`, `CREATE INDEX IF NOT EXISTS`, and `SELECT * FROM files WHERE is_cached=1` twice on every launch, and keeps an unused duplicate `_cached_paths_set` in RAM.
- **Proposed minimal fix:** Remove `from database import Database` (L8) and `db = Database()` (L18) from `app/info_panel.py`.
- **Landmine check:** No interaction with `docs/PROBLEMS_AND_FIXES.md`. Zero callers affected.

##### `[HIGH]` `T1-07` (Tier 1) — Redundant Startup `update_idletasks()` Full-Tree Geometry Passes & Dummy `TimelineBarWidget` Worker
- **Exact location:** `app/video_thumbnail_player.py` (`_apply_windows_immersive_dark_titlebar` L187–205, `__init__` L589–591, `_sync_window_dpi_from_hwnd` L1085) and `app/timeline_bar_widget.py` (`__init__` L514, `load_thumbnails` L3017).
- **Evidence / Mechanism:**
  - In `profile_startup.prof` (`8.781s` total; `__init__` = `3.938s` `cumtime`):
    - `_sync_window_dpi_from_hwnd` (`1` call) spends **`0.533s` of `0.534s` `cumtime`** inside `self.update_idletasks()` solely to fetch `self.winfo_id()`.
    - `_apply_windows_immersive_dark_titlebar` (`2` calls: once synchronously at `L590` immediately after `self.update_idletasks()` at `L589`, and again via `after_idle` at `L591`) spends **`0.366s` of `0.369s` `cumtime`** (`0.594s` in `profile_tree_stress.prof`, `0.557s` in `prof_w8_b24.prof`) inside `widget.update_idletasks()`.
    - `TimelineBarWidget.__init__` (`0.508s` `cumtime`) unconditionally invokes `load_thumbnails()` (`0.029s` `cumtime`) with `video_path=None` even when `self.ShowTWidget = False` (collapsed), spawning a `WorkerThread` on every startup that immediately logs `[WARNING] [TimelineManager] get_timeline_thumbnails: video_path is None, skipping.`
- **Proposed minimal fix:** In `_apply_windows_immersive_dark_titlebar` and `_sync_window_dpi_from_hwnd`, call `widget.update_idletasks()` **only** when `int(widget.winfo_id() or 0) == 0`, and skip re-calling `DwmSetWindowAttribute` when already applied to the same root HWND. In `TimelineBarWidget.load_thumbnails()`, return early before spawning `WorkerThread` when `not video_path`.
- **Landmine check:** Keeps `DWMWA_USE_IMMERSIVE_DARK_MODE = 20` via `GetAncestor(wid, GA_ROOT=2)` intact (`docs/PROBLEMS_AND_FIXES.md` #7) and leaves `_repair_main_horizontal_panes` / `set_initial_split_heights` untouched (#6).

##### `[MEDIUM]` `T1-09` (Tier 1) — Duplicate Synchronous `win32api.GetVolumeInformation` Syscalls on the Tk UI Thread
- **Exact location:** `app/video_thumbnail_player.py` (`populate_tree` L4888–4953, `find_google_drive_path` L4955–4975).
- **Evidence / Mechanism:**
  - In `profile_tree.prof`, `populate_tree` (`2` calls, `0.105s` `cumtime`) triggers **`12` synchronous `win32api.GetVolumeInformation` calls (`0.074s` `tottime`)** on the Tk UI thread: `6` calls inside `find_google_drive_path` (`0.023s` `tottime`) and `6` identical calls immediately afterward inside `populate_tree`'s drive loop (`0.051s` `tottime`).
  - On sleeping external USB drives, optical drives, or disconnected SMB/WebDAV drive letters on Windows, synchronous `GetVolumeInformation` blocks the UI thread for multiple seconds per drive — doubled by the duplicate loop. Additionally, calling `populate_tree()` twice appends duplicate root nodes.
- **Proposed minimal fix:** Query drive volume labels once into a `{drive: volume_name}` map (or resolve volume labels asynchronously on `io_executor` and apply via `after(0)`), share the result between Google Drive detection and drive insertion, and guard `populate_tree()` against inserting duplicate root entries.
- **Landmine check:** No conflict with `docs/PROBLEMS_AND_FIXES.md`; respects Hard Rule #1 (keep blocking Win32 I/O off the Tk thread).

##### `[MEDIUM]` `T2-03` (Tier 2) — Cold Startup Module-Import Tax (`2.959s`) & Eager Construction of Collapsed Bottom-Panel Widgets (`0.833s`)
- **Exact location:** `app/video_thumbnail_player.py` (top-level imports L64–156, `__init__` bottom-panel creation), `app/utils.py` (L19–20 `import cv2`, `from pymediainfo import MediaInfo`), `app/video_operations.py` (L15–18 `import chardet`, `import vlc`, `from pynput import mouse`), `app/gui_elements.py:2457(setup_gui)`.
- **Evidence / Mechanism:**
  - In `profile_startup.prof`, `app/video_thumbnail_player.py:1(<module>)` takes **`2.959s` `cumtime`** before `__init__` begins (`2.572s` in `profile_visiblethumbnails.prof`, `2.803s` in `profile_switching.prof`). Verified module `cumtime` breakdown:
    - `app/database.py` -> `dataset` -> `alembic` -> `setuptools` + `sqlalchemy`: **`0.960s`** (`alembic` `0.931s`, `setuptools` `0.522s`, `sqlalchemy` `0.487s`).
    - `customtkinter`: **`0.676s`**.
    - `PIL.Image`: **`0.421s`** (`PIL._typing` `0.344s`).
    - `numpy` (pulled by eager `import cv2` in `video_thumbnail_player.py:72` & `utils.py:19`): **`0.333s`+**.
    - `app/video_operations.py` (`vlc`, `pynput`, dead `chardet`): **`0.223s`**.
  - Inside `__init__` (`3.938s` `cumtime`), collapsed bottom-panel widgets (`self.ShowTWidget = False` at startup) consume **`0.833s` `cumtime`**: `TimelineBarWidget.__init__` (`0.508s` -> `create_widgets` `0.500s`), `PromptPreviewWidget.__init__` (`0.172s`), `CaptionEditorWidget.__init__` (`0.153s`, incl. `2` `TextFindReplaceBar.__init__` calls totaling `0.198s`), plus `3` calls to `_remount_bottom_panel_content` (`0.368s`).
- **Proposed minimal fix:** Remove unused top-level `import chardet` (`video_operations.py:15`) and `import sqlite3` (`video_thumbnail_player.py:98`); move `cv2`, `pymediainfo`, `vlc`, and `pynput` imports inside their first-use helpers; lazily construct `TimelineBarWidget`, `CaptionEditorWidget`, and `PromptPreviewWidget` on first bottom-panel expand.
- **Landmine check:** Must preserve `_remount_bottom_panel_content` height re-assertion (`docs/PROBLEMS_AND_FIXES.md` #7) and keep `pynput` spawned via `tk_font_gc_fix.spawn()` (#1). Keep `VibePlayer.spec` `hiddenimports` verified when turning top-level imports into lazy imports (`AGENTS.md` Hard Rule #5).

##### `[MEDIUM]` `T2-04` (Tier 2) — Virtual Grid Concurrency Cap Disconnect, Shared-State Races, Incomplete Shutdown & Profiling Harness Nested-`cProfile` Bug
- **Exact location:** `app/vtp_virtual_grid.py` (`_vg_gen_limit = 6` L85, `_vg_pump_async_generation` L2581–2598, `activate_virtual_grid` L3153–3165), `app/video_thumbnail_player.py` (`_update_status` L2396–2441, `_teardown_and_destroy` L4821–4865), `app/database.py` (`_entry_cache` / `_cached_paths_set`), and `app/run_profiling.py` (`apply_overrides` L77–83, `profile_cprofile_grid` L928, `profile_cprofile_switching` L1009).
- **Evidence / Mechanism:**
  1. `apply_overrides()` modifies `app.executor._max_workers` and `app.thumb_batch_size`, but `_vg_pump_async_generation` ignores `thumb_batch_size` and hard-caps in-flight tasks at `_vg_gen_limit = 6`.
  2. `profile_cprofile_grid()` (`L928`) and `profile_cprofile_switching()` (`L1009`) call `cProfile.Profile().enable()` inside `_profile_wrapper.py`'s already-active outer `cProfile.Profile()`, silently hijacking CPython's single per-thread `sys.setprofile` hook and leaving `profiling/profile_grid.prof` / `profiling/profile_switching.prof` with startup-only data.
  3. `_update_status()` (`video_thumbnail_player.py:2405-2425`) runs on a daemon thread and reassigns `self.selected_thumbnails = cleaned_thumbnails` without a lock while the Tk UI thread mutates selection; `Database._entry_cache` and `_cached_paths_set` are likewise unsynchronized across worker threads.
  4. `_teardown_and_destroy()` (`video_thumbnail_player.py:4821`) never closes `current_video_window`, `info_panel.preview_player`, `current_image_window`, `executor`/`io_executor`, or `self.database`.
- **Proposed minimal fix:** Allow `_vg_gen_limit` to track `min(workers, max_cap)` in `apply_overrides()`; guard `profile_cprofile_*` against nesting when `sys.getprofile()` is already active (or dump directly to the target `.prof`); synchronize `selected_thumbnails` via a snapshot copied on the UI thread (do not mutate `self.selected_thumbnails` from `_update_status`); add `RLock` around `Database._entry_cache` / `_cached_paths_set`; call `info_panel.stop_video_preview()`, `current_video_window.cleanup()`, `current_image_window._do_close()`, `executor.shutdown(wait=False, cancel_futures=True)`, and `database.db.executable.close()` in `_teardown_and_destroy()`.
- **Landmine check:** Teardown must keep VLC release off the Tk thread via `_vlc_release_chain_in_background` (`docs/PROBLEMS_AND_FIXES.md` #3), Pyglet close via `_do_close()` flag (#5), and `watchdog` join on a detached daemon thread (#9).

---

#### 3B. Static Findings (Leaks / Concurrency / SQLite / Maintainability)

##### `[HIGH]` `T1-04` (Tier 1) — Windows `.mp4` File Locks on Rename & Recycle-Bin Delete, Silent Permanent-Delete Fallback & `vlc.Media` / Preview Instance Leaks
- **Exact location:** `app/video_thumbnail_player.py` (`rename_item` L1329–1420, `confirm_delete_item` -> `_delete_path` L2174–2222, `ensure_preview_player` L5666–5703), `app/info_panel.py` (`_preview_load_media_and_embed` L770–835), `app/video_operations.py` (`play_video` L4634–4650, `safe_switch_video` L4826–4828, `apply_preferences` L2011–2018, `convert_subtitle_to_utf8_no_bom` L4510–4517), `app/vtp_mixin_dnd.py` (`_dnd_release_preview_handles` L1085–1114).
- **Evidence / Mechanism:**
  1. **Rename `[WinError 32]` right after previewing an `.mp4`:** In `rename_item()` (`video_thumbnail_player.py:1354`), `os.rename(old_path, new_path)` executes **24 lines before** `self.stop_preview()` (`L1378`). If the user clicks an `.mp4` (starting `info_panel.preview_player`) and presses `F2` to rename it, Windows rejects `os.rename` with `PermissionError: [WinError 32]` while libVLC holds the open file handle.
  2. **Recycle Bin delete (`delete_to_trash=True`, default) bypasses handle release and silently permanently deletes files:** In `_delete_path()` (`video_thumbnail_player.py:2180-2217`), `_delete_via_recycle_bin(path)` (`send2trash`) and `shutil.rmtree(path)` execute **before** `self.prepare_file_deletion_release_handles(path)` (`L2217`). When VLC holds an `.mp4` open, `send2trash` fails on the Windows sharing violation, logs `"Recycle Bin unavailable, falling back to permanent delete"`, and **permanently deletes the file via `os.remove()`** even though the user configured Recycle Bin deletion.
  3. **`python-vlc` `Media` native refcount leak:** Direct inspection of `vlc.py` confirmed `vlc.Media.__del__ is None` and `MediaPlayer.set_media` docstring states `"Afterwards the p_md can be safely destroyed"`. `media_new_path()` creates a `libvlc_media_t` with `refcount = 1`; `player.set_media(media)` increments it to `2`; none of `play_video` (`L4645`), `safe_switch_video` (`L4827`), `refresh_subtitles` (`L4544`), or `InfoPanelFrame._preview_load_media_and_embed` (`info_panel.py:813`) calls `media.release()` afterward. Later, `_shutdown_vlc_player` (`video_operations.py:5380-5393`) calls `m = player.get_media()` (`+1 -> 3`), `set_media(None)` (`-1 -> 2`), `m.release()` (`-1 -> 1`), leaving every `libvlc_media_t` leaked at `refcount = 1` permanently.
  4. **Preview switch without stop + forbidden `frame.update()` + double VLC instance leak:** `_preview_load_media_and_embed` (`info_panel.py:813-814`) calls `player.set_media(media)` on a still-playing preview player without releasing the previous media and calls `frame.update()` (pumping the Tk event loop synchronously). Meanwhile, `ensure_preview_player()` (`video_thumbnail_player.py:5696-5701`) calls `apply_preferences()` (creating VLC instance #1 + player #1) and immediately overwrites `.instance` and `.player` with a second `create_vlc_instance()` + `media_player_new()` without releasing instance #1. `VideoPlayer.apply_preferences()` (`video_operations.py:2011`) also overwrites existing `.instance`/`.player` without release, and `convert_subtitle_to_utf8_no_bom()` (`L4510`) leaks `NamedTemporaryFile(delete=False)` `.srt` files never unlinked in `cleanup()`.
- **Proposed minimal fix:** Release handles (`prepare_file_deletion_release_handles` / `stop_preview` + matching `current_video_window` close) **before** `os.rename`, `send2trash`, and `shutil.rmtree`, and refuse to silently downgrade a Recycle Bin lock failure into permanent `os.remove`. In `_preview_load_media_and_embed`, release prior media (`_release_current_media(detach_hwnd=False, wait_stop=False)`), call `media.release()` immediately after `set_media(media)` (same in `VideoPlayer.play_video` / `safe_switch_video`), replace `frame.update()` with `frame.update_idletasks()`, and remove the duplicate `create_vlc_instance()` call in `ensure_preview_player()`.
- **Landmine check:** Strictly preserves `embed_vlc_window(player, 0)` + off-thread `_vlc_stop_with_timeout` / `_vlc_release_chain_in_background` and avoids `Tk.update()` (`docs/PROBLEMS_AND_FIXES.md` #3; `AGENTS.md` Hard Rule #2).

##### `[HIGH]` `T1-05` (Tier 1) — Unbounded OpenGL Texture VRAM Leak in `ImageViewerGPU`
- **Exact location:** `app/image_operations.py` (`_run_pyglet_worker` L2667, L2746–2753; `ImageViewerGPU._upload_texture` L3171–3194; cross-thread reads at L3546, L3593, L3632, L3645).
- **Evidence / Mechanism:**
  - `pyglet.options['garbage_collect'] = False` (`app/image_operations.py:2667`, `app/main.py`) disables Pyglet 2.x automatic `glDeleteTextures` / `glDeleteBuffers` during Python GC (required by `docs/PROBLEMS_AND_FIXES.md` #5).
  - In `ImageViewerGPU._upload_texture()` (`L3191`), every image navigation (`Space`/`Left`/`Right` -> `_do_load_image`), rotation (`_do_rotate_left/right`), flip (`_do_flip_h/v`), or resize (`_do_resize`) uploads a new `RGBA` texture (`img_data.get_texture()`) and overwrites `self._sprite.image = texture` **without calling `old_tex.delete()`**.
  - At `4K` (`3840x2160x4`) each switch leaks **33.2 MB** of VRAM; at `_MAX_GPU_TEX = 8192` (`8192x8192x4`) each switch leaks **268.4 MB** of VRAM until `GL_OUT_OF_MEMORY` or window destruction.
  - Additionally, `open_resize_dialog` (`L3546`), `copy_image_to_clipboard` (`L3593`), and `save_image_to_folder` (`L3632`) read `self.original_image` on the Tk thread while `pyglet-worker` mutates it, and `_after_save_as` (`L3645`) calls `self.window.set_caption()` directly from the Tk thread instead of via `_schedule_pyglet`.
- **Proposed minimal fix:** Inside `_upload_texture()` (which runs exclusively on `pyglet-worker` with the GL context active):
  ```python
  old_tex = self._sprite.image if self._sprite is not None else None
  if self._sprite is None:
      self._sprite = pyglet.sprite.Sprite(texture, x=0, y=0, batch=self._batch, group=pyglet.graphics.Group(order=0))
  else:
      self._sprite.image = texture
      if old_tex is not None and old_tex is not texture and hasattr(old_tex, "delete"):
          old_tex.delete()
  ```
  In `_run_pyglet_worker` `dead` cleanup (`L2746`), delete `v._sprite` and its texture before `v.window.close()`. Dispatch `set_caption` in `_after_save_as` through `self._schedule_pyglet(...)`.
- **Landmine check:** Keeps `pyglet.options['garbage_collect'] = False` and keeps all GL calls strictly on `pyglet-worker` (`docs/PROBLEMS_AND_FIXES.md` #5; `AGENTS.md` Hard Rule #1).

##### `[HIGH]` `T1-06` (Tier 1) — SQLite Full-Table Scans (`LIKE` / `is_cached`), Silent Keyword Loss (`WHERE id IS NULL`) & `O(N)` UI-Thread Delete Fsync Storm
- **Exact location:** `app/database.py` (`__init__` L42–60, `add_entry` L147–182, `update_rating` L247–257, `update_folder_path` L279–307, `update_keywords` L309–358, `get_folder_descendant_media_stats` L553–616, `_path_prefix_sql` L820–831) and `app/video_thumbnail_player.py` (`remove_database_entries_for_folder` L2548–2564).
- **Evidence / Mechanism:**
  1. **Verified `EXPLAIN QUERY PLAN` full-table scans:** `idx_file_path` (`CREATE INDEX IF NOT EXISTS idx_file_path ON files (file_path)`) uses `COLLATE BINARY`, whereas SQLite `LIKE` is case-insensitive (`case_sensitive_like=OFF`). Running `EXPLAIN QUERY PLAN` against the exact schema proved:
     - `SELECT file_path, rating, keywords FROM files WHERE file_path LIKE ?` -> **`SCAN files`** (full table scan on every single subfolder inside `activate_virtual_grid`'s N+1 loop at `vtp_virtual_grid.py:3162`, plus `update_folder_path` and scoped searches).
     - `SELECT * FROM files WHERE is_cached = 1` (`Database.__init__` L58) -> **`SCAN files`**.
     - Replacing prefix `LIKE` with binary range bounds (`WHERE file_path >= ? AND file_path < ?`) uses **`SEARCH files USING INDEX idx_file_path (file_path>? AND file_path<?)`** (valid because `Database.normalize_path()` already normalizes all rows via `os.path.normcase` + `NFC`), and adding partial covering index `CREATE INDEX IF NOT EXISTS idx_files_is_cached_true ON files (file_path) WHERE is_cached = 1` turns startup cache load into **`SCAN files USING COVERING INDEX idx_files_is_cached_true`**.
  2. **Silent keyword data loss:** `add_entry()` (`database.py:167-180`) calls `self.table.insert(new_row)` without capturing the returned `id`, and stores the `id`-less `new_row` dict in `self._entry_cache`. Any subsequent `update_keywords()` (`L321, 331`) executes `self.table.update(record, ["id"])`, generating `WHERE id IS NULL` (updating **0 rows** in SQLite while mutating the in-memory cache so the loss is invisible until restart).
  3. **`O(N)` UI-thread SQLite WAL fsync storm:** `remove_database_entries_for_folder()` (`video_thumbnail_player.py:2548`) runs `os.walk(folder_path)` on the Tk UI thread and calls `self.database.remove_entry()` (`BEGIN` + `DELETE` + `COMMIT` under default `PRAGMA synchronous=FULL`) once per file and subfolder.
  4. **Concurrent schema-sync risk (`dataset` / Alembic `op.add_column`):** Only `file_path`, `is_cached`, and `duration` are created in `Database.__init__`; the other 7 columns (`filename`, `width`, `height`, `keywords`, `rating`, `thumbnail_timestamp`) rely on lazy `dataset` `Table._sync_table` -> `alembic.op.add_column()` on first write, which can race if two background workers insert a new column simultaneously on a fresh DB.
- **Proposed minimal fix:** Declare all 10 columns + `idx_files_is_cached_true` in `Database.__init__`; capture `new_row["id"] = self.table.insert(new_row)` in `add_entry()` and guard `update_keywords()` with `["file_path"]` fallback; switch prefix `LIKE` queries in `get_folder_descendant_media_stats`, `update_folder_path`, and `_path_prefix_sql` to normalized binary range bounds `>= :p_lo AND < :p_hi` (and update `_cached_paths_set` in `update_folder_path`); replace `remove_database_entries_for_folder`'s `os.walk` loop with one transactional bulk `DELETE` in `Database.remove_entries_under_folder()`.
- **Landmine check:** Preserves `NullPool`, `timeout=60`, WAL mode, and `Database.normalize_path()` (`docs/PROBLEMS_AND_FIXES.md` #11).

##### `[HIGH]` `T1-08` (Tier 1) — `ThumbnailCache` Main-Thread `os.stat()` Storm, Missing Size Key, Unlocked Dicts & Disk-Cache PIL Handle Leak
- **Exact location:** `app/file_operations.py` (`create_video_thumbnail` L816–821), `app/vtp_virtual_grid.py` (`_vg_worker_file` L2659), and `app/utils.py` (`ThumbnailCache` L197–275).
- **Evidence / Mechanism:**
  1. **Windows file-handle leak on cached video thumbnails:** `create_video_thumbnail()` (`file_operations.py:817`) executes `image = Image.open(cache_path)` without `with`, `.load()`, or `.copy()`, storing the lazily-opened `PIL.Image` inside `ctk.CTkImage` in the unbounded `thumbnail_cache`. On Windows, `cache_path` stays file-locked (`WinError 32`) until GC, breaking cache deletion/overwrite. (`vtp_virtual_grid.py:2659` similarly calls `Image.open("image_icon.png")` without `with`/`.copy()`.)
  2. **Synchronous `os.stat()` on every RAM cache hit on the Tk UI thread:** `ThumbnailCache.get()` (`utils.py:209-225`) invokes `file_fingerprint(base_path)` -> `os.stat()` on every hit. Because `_vg_start_async_generation()` iterates `for item in self._vg_data:` on the UI thread and `_vg_get_item_photo()` calls `get()` on every scroll row bind, a 5,000-file warm folder performs 5,000+ synchronous `os.stat()` calls on the Tk main thread.
  3. **Missing size key, no thread lock, unbounded RAM:** `ThumbnailCache.cache` is keyed only by raw `path` (serving wrong-size thumbnails after changing Preferences), is mutated concurrently by `ThumbnailWorker` threads and the Tk main thread without a `threading.Lock` (risking `KeyError` between `if path in self.cache:` and `return self.cache[path]`), and never evicts entries (10,000 cached `480x360` RGB thumbnails hold ~5 GB RAM).
- **Proposed minimal fix:** Load cached video JPEGs via `with Image.open(cache_path) as im: im.load(); image = im.copy()`. Wrap `ThumbnailCache` with `threading.RLock()`, bounded `OrderedDict` LRU eviction (e.g., `maxsize=2500`), size-aware invalidation, and a `verify_stat: bool = False` option for UI-thread render/scroll lookups (retaining fingerprint checks on worker-thread generation and explicit refresh).
- **Landmine check:** Directly enforces `AGENTS.md` Hard Rule #2 and `docs/PROBLEMS_AND_FIXES.md` #13.

##### `[HIGH]` `T1-10` (Tier 1) — PyInstaller Frozen-Build `topaz_pipeline` Crash & `spandrel` Split-Release Gap
- **Exact location:** `VibePlayer.spec` (`hiddenimports`) and `scripts/split_release.py` / `scripts/verify_release_bundle.py`.
- **Evidence / Mechanism:** `app/plugins/upscalers/topaz_plugin.py` is copied as raw data via `_datas` (not analyzed by PyInstaller's AST scanner) and is the **only** module that imports `topaz_pipeline.py`. Because `topaz_pipeline` is omitted from `VibePlayer.spec` `hiddenimports`, invoking Topaz Photo AI in `VibePlayer.exe` raises `ModuleNotFoundError`. Similarly, `spandrel` is absent from `hiddenimports`, `scripts/verify_release_bundle.py`, and `scripts/split_release.py` (contradicting `spandrel_config.py:32`'s GPU-pack assumption).
- **Proposed minimal fix:** Add `"topaz_pipeline"` (and `"spandrel"` / `spandrel_*` helpers) to `VibePlayer.spec` `hiddenimports`, and add `spandrel` routing to `scripts/split_release.py` + `scripts/verify_release_bundle.py`.
- **Landmine check:** Preserves `contents_directory='.'`, `collect_all` for `kornia`/`einops`, and on-disk SeedVR2 scripts (`AGENTS.md` Hard Rule #5; `docs/PROBLEMS_AND_FIXES.md` #14).

##### `[HIGH]` `T2-01` (Tier 2) — Six Worker-Thread `Event.wait()` + `after(0, open_conflict_dialog)` Windows UI Deadlocks
- **Exact location:** `app/vtp_mixin_dnd.py:1324-1356`, `app/vtp_mixin_legacy_drag.py:32-47`, `app/vtp_mixin_grid.py:3416-3442`, `app/vtp_mixin_upscale.py:661-687`, `app/vtp_mixin_upscale.py:1078-1102`, `app/vtp_mixin_birefnet.py:568-595`.
- **Evidence / Mechanism:** Each site blocks a background worker thread on `done.wait()` while scheduling a modal `open_conflict_dialog()` (`wait_window()`) on the Tk main thread via `self.after(0, ...)`. This violates `AGENTS.md` Hard Rule #1 and reproduces the exact Windows modal-dialog deadlock already fixed for clipboard paste in `app/vtp_mixin_legacy_drag.py:1027-1033`.
- **Proposed minimal fix:** Pre-scan destination collisions on the UI thread before launching batch workers (mirroring `vtp_mixin_legacy_drag.py:1027-1125`) or convert conflict resolution into an async UI-thread continuation callback without blocking workers on `Event.wait()`.
- **Landmine check:** Directly resolves `docs/PROBLEMS_AND_FIXES.md` #8 without altering OLE drag hold/distance gates or synchronous tree autoscroll.

##### `[HIGH]` `T2-02` (Tier 2) — Undrained Subprocess `PIPE` Deadlock in `rife_pipeline.py` & Thread-Leaking `readline()` Race in `seedvr2_worker_host.py`
- **Exact location:** `app/rife_pipeline.py` (`_run` L44–89, `_run_rife_pass` L194–260) and `app/seedvr2_worker_host.py` (`_read_event` L153–190, `upscale` L257–281).
- **Evidence / Mechanism:**
  1. `rife_pipeline._run()` and `_run_rife_pass()` spawn FFmpeg and `rife-ncnn-vulkan.exe` with `stdout=subprocess.PIPE, stderr=subprocess.PIPE` and loop on `proc.wait(timeout=0.4/0.5)` **without draining either pipe** until exit. Verbose output exceeding the Windows pipe buffer deadlocks the child process permanently. On cancel, they call `proc.terminate()` instead of `kill_process_tree()`, risking orphaned GPU processes.
  2. `SeedVR2WorkerHost.upscale()` (`L281`) calls `_read_event(timeout_s=0.75)` in a `while True` loop while SeedVR2 is running inference. On Windows (`L163-174`), each call spawns a brand-new daemon `threading.Thread` calling `proc.stdout.readline()`. Whenever inference takes >0.75s without emitting a line, the old thread stays blocked on `proc.stdout.readline()` while the next iteration spawns another thread reading the **exact same `BufferedReader`** — leaking ~80 threads/minute and racing on JSON stdout lines.
- **Proposed minimal fix:** In `rife_pipeline.py`, drain `stdout`/`stderr` on daemon reader threads (matching `app/video_merge.py:579`) and terminate via `seedvr2_worker_host.kill_process_tree()`. In `SeedVR2WorkerHost`, spawn **one** persistent stdout reader daemon thread per worker process pushing lines into a `queue.Queue`, and have `_read_event(timeout_s)` call `q.get(timeout=timeout_s)`.
- **Landmine check:** Enforces `AGENTS.md` Hard Rule #2 and `docs/PROBLEMS_AND_FIXES.md` #12 & #15.

##### `[LOW]` `T2-05` (Tier 2) — Confirmed Runtime `TypeError`/`AttributeError` Bugs, Defeated Upscaler Lazy-Load & Dead Legacy Code
- **Exact location:** `app/vtp_mixin_grid.py` (`_format_thumb_duration` L5893, `set_wide_folder_preview_count` L1779, `_refresh_wide_folder_strips` L1826), `app/video_thumbnail_player.py` (`run_plugin_by_name` L3868/4068, `sort_thumbnails` L6661, dead harnesses L6795–6834), `app/plugin_manager.py` (`get_upscale_plugin` L165–175), `app/image_operations_legacy.py`, `app/demo_tools.py`.
- **Evidence / Mechanism:**
  - `_format_thumb_duration(seconds)` (`vtp_mixin_grid.py:5893`) lacks `@staticmethod`; calling `self._format_thumb_duration(duration)` raises `TypeError`, swallowed in VGrid `except Exception: parts = []`, silently dropping caption lines when Duration display is enabled.
  - `set_wide_folder_preview_count` (`L1779`) and `_refresh_wide_folder_strips` (`L1826`) call `self.memory_cache.clear()` where `self.memory_cache` is a `bool` (`AttributeError`).
  - `run_plugin_by_name("timelinebar_plugin")` (`video_thumbnail_player.py:3868, 4068`) looks up `"timelinebar_plugin"` against keys prefixed with `"plugins."`, always returning `None`.
  - `sort_thumbnails()` (`video_thumbnail_player.py:6659-6663`) calls `self.database.get_entry(f['path'])` per file when `selected_rating > 0` (N+1 DB query instead of reusing `get_entries_bulk`).
  - `PluginManager.get_upscale_plugin(name)` (`plugin_manager.py:165-175`) instantiates every earlier `UpscaleBackend` class linearly until `instance.id == name`, defeating lazy instantiation.
  - `app/image_operations_legacy.py` (0 callers), dormant `app/demo_tools.py`, and dead benchmark functions at `app/video_thumbnail_player.py:6795-6834` (containing hardcoded personal paths) remain unreferenced.
- **Proposed minimal fix:** Add `@staticmethod` to `_format_thumb_duration`; change `self.memory_cache.clear()` to `self.thumbnail_cache.clear()`; match `plugin_name` via `get_plugin(plugin_name)`; bulk-fetch ratings in `sort_thumbnails`; check class attribute `getattr(entry, "id", None) == name` before instantiating in `get_upscale_plugin()`; delete confirmed dead shims/benchmarks after verifying 0 callers.
- **Landmine check:** Do NOT touch `app/vtp_mixin_legacy_drag.py` or `app/video_merge.py` (`AGENTS.md` Hard Rule #4).

---

#### 3C. Tier 3 — Intentionally Leave Alone (High Regression Risk, Negligible Gain)

- **`T3-01` — `app/tk_font_gc_fix.py` (`Font.__del__` patch & `UiSpawn` pool) & eager `PreviewIO` (`app/info_panel.py:225`):** Measured overhead is `<0.002s` across all `.prof` runs. Reverting to lazy `Thread.start()` on UI click handlers or removing `Font.__del__` deferral reintroduces permanent Tcl/Python deadlocks (`docs/PROBLEMS_AND_FIXES.md` #1).
- **`T3-02` — Pooled `tk.Canvas.create_window` Virtual Grid (`app/vtp_virtual_grid.py`) & `_repair_main_horizontal_panes` / `set_initial_split_heights` (`app/vtp_mixin_window_layout.py:285, 340`):** Although `set_initial_split_heights` costs `0.443s–1.054s` `cumtime` once post-init, replacing pooled `create_window` slots with a scrolling `Frame` hits Win32's `32,767 px` GDI clip limit, and removing pane repair causes blank detached panes under HiDPI (`scale_factor=2.5`) scaling (`docs/PROBLEMS_AND_FIXES.md` #6).
- **`T3-03` — VLC Async Stop/Release, `pynput` Global Mouse Queue Pump & `media_new_path` Colon Guard (`app/video_operations.py`):** Native VLC child HWNDs swallow Tk mouse events; synchronous `player.stop()` on the Tk thread deadlocks against `TimelineBarWidget`/`BookmarkManager` `get_time()` timers; `stop()` on an already-`Ended` player hangs on Windows; `media_new()` misparses colons in local filenames (`docs/PROBLEMS_AND_FIXES.md` #3, #4).
- **`T3-04` — Dedicated `pyglet-worker` Thread, `garbage_collect=False` & `Win32EventLoop.start` Patch (`app/image_operations.py:2643-2706`, `app/main.py`):** Hoisting `import pyglet` to module top level, re-enabling Pyglet GC, or moving GL calls to the Tk thread causes native GL access violations, Win32 thread-ID exceptions, `timeBeginPeriod` timer stacking, and DirectWrite stalls (`docs/PROBLEMS_AND_FIXES.md` #5). Fix VRAM leaks strictly via explicit `.delete()` *inside* `pyglet-worker` (`T1-05`).
- **`T3-05` — SQLAlchemy `NullPool`, 60s SQLite Busy Timeout & `dataset` Single-Table Auto-Sync (`app/database.py:23-26`):** Reverting to `QueuePool` causes connection starvation under 32+ thumbnail/DnD/preview workers (`docs/PROBLEMS_AND_FIXES.md` #11). Adding manual Alembic migration scaffolding (`alembic.ini` / `migrations/`) for a single 10-column `files` table adds operational fragility for zero runtime gain.
- **`T3-06` — `app/vtp_mixin_legacy_drag.py` Retention & Flat PyInstaller Layout (`VibePlayer.spec` `contents_directory='.'`):** `vtp_mixin_legacy_drag.py` owns all active `Ctrl+C`/`Ctrl+X`/`Ctrl+V` Windows `CF_HDROP` clipboard and tree-scroll handlers (`AGENTS.md` Hard Rule #4). Changing `contents_directory='.'` or moving `kornia`/`einops`/SeedVR2 scripts into `PYZ` breaks TorchScript `inspect.getsource()` and the external SeedVR2 `.venv` (`docs/PROBLEMS_AND_FIXES.md` #14).

---

### 4. Ready-to-Run Implementation Briefs (Top 5 Tier 1 Items)

#### Brief 1 (`T1-01`) — Defer Eager `torch` / CUDA Initialization Out of Startup Plugin Scan

```markdown
TASK: Eliminate eager `torch` + CUDA initialization during cold startup plugin discovery.

ALLOWED FILES (whitelist — edit ONLY these files):
- app/plugins/clip_yolo_plugin.py
- app/generate_tags_ilektra.py

REQUIRED CHANGES:
1. In `app/plugins/clip_yolo_plugin.py`:
   - Remove the stale `sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "tag_engine")))` line (L10).
   - Remove the top-level `from generate_tags_ilektra import run_tagging_pipeline` import (L14).
   - Import `run_tagging_pipeline` lazily inside `ClipYoloPlugin.run()` (within the existing `try:` block so missing `torch`/`ultralytics` still triggers `_is_gpu_pack_missing_error()` cleanly).
2. In `app/generate_tags_ilektra.py`:
   - Remove module-level execution of `device = get_device()` (L43) and `configure_ssl_certificates()` (L105); initialize `device: str | None = None` and `_ssl_configured = False`.
   - Move `from tqdm import tqdm` inside the functions that use it (or guard lazily).
   - Add a helper `_ensure_runtime_initialized() -> str` that calls `configure_ssl_certificates()` once and resolves `device = get_device()` once, and call it at the start of `run_tagging_pipeline()` and `load_vit_extra_model()`.

DO NOT TOUCH:
- Do NOT edit `app/plugin_manager.py`, `VibePlayer.spec`, `app/tk_font_gc_fix.py`, or any other plugin file.
- Do NOT alter `TAGS_DIR` frozen bundle resolution (`sys._MEIPASS`), tag voting thresholds, or `gpu_pack_missing` error return structure.

VERIFICATION COMMAND & TARGET METRIC:
1. Run (PowerShell):
   $env:NOPAUSE = "1"; cmd /c "profiling\run_profile_startup.bat"
2. Verify via pstats:
   venv\Scripts\python.exe -c "import pstats; st=pstats.Stats(r'profiling\profile_startup.prof'); st.sort_stats('tottime').print_stats('_thread.lock'); print('torch_in_startup:', any('torch' in f for f,_,_ in st.stats))"
3. Target (Before -> After):
   - `Loaded generate_tags_ilektra` must NOT appear in `app/app.log` during `--startup`.
   - `PluginManager` scan wall-clock drops from `5,192 ms` (`14:41:17.876 -> 14:41:23.068`) to `<50 ms`.
   - Main-thread `_thread.lock.acquire` `tottime` drops from `0.320s` and total `profile_startup.prof` runtime improves from `8.781s`.
```

---

#### Brief 2 (`T1-02`) — Gate Root `DEBUG` File Logging Behind `--debug` Flag

```markdown
TASK: Stop unconditional `logging.DEBUG` disk logging on the Tk UI thread in non-`--debug` runs.

ALLOWED FILES (whitelist — edit ONLY this file):
- app/logging_setup.py

REQUIRED CHANGES:
1. In `setup_logging(debug: bool = False)` (`app/logging_setup.py:86-114`):
   - Replace unconditional `logger.setLevel(logging.DEBUG)` (L92) with:
     - Check optional environment override `VIBE_LOG_LEVEL` (`DEBUG`/`INFO`/`WARNING`/`ERROR`) if set;
     - Otherwise default to `logging.DEBUG if debug else logging.INFO`.
   - Keep `file_handler` (`SafeRotatingFileHandler`) and `console_handler` (`SafeStreamHandler` when `debug=True`) unchanged.

DO NOT TOUCH:
- Do NOT modify `SafeRotatingFileHandler` (`WinError 32` rollover guard), `SafeStreamHandler` (`WinError 1` guard), `StreamToLogger.fileno()` (must return `-1`), or `app.fault.log` handling (`docs/PROBLEMS_AND_FIXES.md` #2).
- Do NOT edit `app/run_profiling.py` or `app/video_thumbnail_player.py`.

VERIFICATION COMMAND & TARGET METRIC:
1. Run (PowerShell):
   $env:NOPAUSE = "1"; $env:VIBE_LOG_LEVEL = "INFO"; cmd /c "profiling\run_profile_treestress.bat"
2. Verify via pstats:
   venv\Scripts\python.exe -c "import pstats; st=pstats.Stats(r'profiling\profile_tree_stress.prof'); st.print_callees('process_directory')"
3. Target (Before -> After):
   - `process_directory` `cumtime` drops by ~50% (from `0.299s` across `125` calls in `profile_tree_stress.prof` / `0.337s` across `119` calls in `profile_tree.prof` down to `~0.14s–0.16s`).
   - `logging.debug` `cumtime` inside `process_directory` drops from `0.150s–0.174s` to `<0.005s`.
```

---

#### Brief 3 (`T1-03` + `T1-07`) — Remove Unused Import-Time `Database()` Instance & Redundant Startup `update_idletasks()` Calls

```markdown
TASK: Eliminate duplicate import-time SQLite `Database()` instantiation and redundant `update_idletasks()` passes during cold startup.

ALLOWED FILES (whitelist — edit ONLY these files):
- app/info_panel.py
- app/video_thumbnail_player.py

REQUIRED CHANGES:
1. In `app/info_panel.py`:
   - Delete unused `from database import Database` (L8) and unused module-level `db = Database()` (L18).
2. In `app/video_thumbnail_player.py`:
   - In `_apply_windows_immersive_dark_titlebar(widget)` (L187-205): only call `widget.update_idletasks()` if `int(widget.winfo_id() or 0) == 0`; cache the last styled root HWND on `widget` (`_dark_titlebar_hwnd`) so repeated calls on the same root HWND are O(1) no-ops.
   - In `_sync_window_dpi_from_hwnd()` (L1085): only call `self.update_idletasks()` if `int(self.winfo_id() or 0) == 0`.

DO NOT TOUCH:
- Do NOT remove `DWMWA_USE_IMMERSIVE_DARK_MODE = 20` or `GetAncestor(wid, GA_ROOT=2)` (`docs/PROBLEMS_AND_FIXES.md` #7).
- Do NOT touch `_repair_main_horizontal_panes()`, `set_initial_split_heights()`, `update_all_scaling()` explicit `tk scaling`, or `_WIN_ICONPHOTO_MAX_PX = 64` (`docs/PROBLEMS_AND_FIXES.md` #6).

VERIFICATION COMMAND & TARGET METRIC:
1. Run (PowerShell):
   $env:NOPAUSE = "1"; cmd /c "profiling\run_profile_startup.bat"
2. Verify via pstats:
   venv\Scripts\python.exe -c "import pstats; st=pstats.Stats(r'profiling\profile_startup.prof'); st.print_stats(r'(database\.py:30|info_panel\.py:1|_apply_windows_immersive_dark_titlebar|_sync_window_dpi_from_hwnd)')"
3. Target (Before -> After):
   - `app/database.py:30(__init__)` drops from `ncalls=2` (`0.065s` cum) to `ncalls=1` (`~0.018s` cum).
   - `_sync_window_dpi_from_hwnd` drops from `0.534s` cum to `<0.010s`.
   - `_apply_windows_immersive_dark_titlebar` drops from `0.369s` cum (`0.594s` in `profile_tree_stress.prof`) to `<0.010s` (~0.95s combined main-thread startup reduction).
```

---

#### Brief 4 (`T1-04`) — Release VLC Handles Before Rename & Recycle-Bin Delete and Fix Preview `vlc.Media` / Double-Instance Leaks

```markdown
TASK: Guarantee deterministic Windows file-handle release before renaming or trashing previewed videos, stop silent Recycle-Bin-to-permanent-delete fallback on lock errors, and fix preview VLC `Media` refcount and double-instance leaks.

ALLOWED FILES (whitelist — edit ONLY these files):
- app/video_thumbnail_player.py
- app/info_panel.py

REQUIRED CHANGES:
1. In `app/video_thumbnail_player.py`:
   - `rename_item()` (L1329-1420): before `os.rename(old_path, new_path)` (L1354), release handles — call `self.prepare_file_deletion_release_handles(old_path)` for files, or `self.stop_preview()` plus closing `current_video_window` / `current_image_window` if their open file lies under `old_path` for directories.
   - `confirm_delete_item()` -> `_delete_path()` (L2174-2222): call `self.prepare_file_deletion_release_handles(path)` (or `stop_preview()` + matching player/viewer teardown for directories) BEFORE `_delete_via_recycle_bin(path)` and `shutil.rmtree(path)`. If `use_trash=True` and `send2trash` fails due to a file-lock `PermissionError` / `WinError 32`, retry briefly after handle release and surface the error — do NOT silently fall back to permanent `os.remove()`.
   - `ensure_preview_player()` (L5694-5703): remove the duplicate `create_vlc_instance()` + `media_player_new()` calls that immediately overwrite the instance/player created by `apply_preferences()` on the previous line (use `_ensure_vlc_player()` once).
2. In `app/info_panel.py`:
   - `_preview_load_media_and_embed()` (L770-835): before `self.preview_player.player.set_media(media)` (L813), release any previously loaded preview media via `self.preview_player._release_current_media(detach_hwnd=False, wait_stop=False)`. Immediately after `set_media(media)`, call `media.release()` (because `vlc.Media.__del__ is None` and `set_media` retains its own reference). Replace `frame.update()` (L814) with `frame.update_idletasks()`.

DO NOT TOUCH:
- Do NOT alter `_vlc_stop_with_timeout`, `_vlc_release_chain_in_background`, `embed_vlc_window(player, 0)` teardown order, `pynput` queue pump, or `_create_media` `media_new_path` colon handling (`docs/PROBLEMS_AND_FIXES.md` #3, #4).
- Do NOT introduce `Tk.update()` anywhere during VLC stop/switch (`AGENTS.md` Hard Rule #2).

VERIFICATION COMMAND & TARGET METRIC:
1. Run (PowerShell):
   $env:NOPAUSE = "1"; cmd /c "profiling\run_profile_timeline_thumbs.bat"
2. Verify clean `RC=0` with no regression in `profiling/profile_timeline_thumbs.prof`, and manually verify on a test `.mp4`: single-click to start Info Panel preview -> press `F2` rename (succeeds with 0 `WinError 32`) -> press `Delete` with `delete_to_trash=True` (lands in Windows Recycle Bin, not permanently deleted).
```

---

#### Brief 5 (`T1-06`) — Fix SQLite Full-Table Scans (`LIKE` / `is_cached`), Silent Keyword Loss (`WHERE id IS NULL`) & `O(N)` Folder-Delete Commits

```markdown
TASK: Eliminate SQLite full-table scans on prefix queries and startup cache load, fix silent keyword loss after `add_entry()`, and replace `O(N)` UI-thread `remove_entry()` loops with a single transactional bulk delete.

ALLOWED FILES (whitelist — edit ONLY these files):
- app/database.py
- app/video_thumbnail_player.py

REQUIRED CHANGES:
1. In `app/database.py`:
   - `__init__` (L42-60): ensure all 10 `files` columns exist up front (`file_path`, `is_cached`, `duration`, `filename`, `width`, `height`, `keywords`, `rating`, `thumbnail_timestamp`), create partial covering index `CREATE INDEX IF NOT EXISTS idx_files_is_cached_true ON files (file_path) WHERE is_cached = 1`, and load `_cached_paths_set` via `SELECT file_path FROM files WHERE is_cached = 1 AND file_path IS NOT NULL`.
   - `add_entry` (L167-180): capture `row_id = self.table.insert(new_row)` and set `new_row["id"] = row_id` before storing `new_row` in `self._entry_cache`.
   - `update_keywords` (L319-335): if `record.get("id") is not None`, update by `["id"]`, else update by `["file_path"]`.
   - Prefix queries (`get_folder_descendant_media_stats` L576, `update_folder_path` L295-300, `_path_prefix_sql` L820-831): replace unindexed `file_path LIKE :prefix` with binary range bounds `file_path >= :p_lo AND file_path < :p_hi` where `p_lo = norm_prefix` (ending in `os.sep`) and `p_hi = norm_prefix[:-1] + chr(ord(norm_prefix[-1]) + 1)` (also update `_cached_paths_set` inside `update_folder_path`).
   - Add `remove_entries_under_folder(self, folder_path: str)` running a single transactional `DELETE FROM files WHERE file_path = :root OR (file_path >= :p_lo AND file_path < :p_hi)` and pruning `_entry_cache` + `_cached_paths_set`.
2. In `app/video_thumbnail_player.py`:
   - Replace the `os.walk` + per-file `self.database.remove_entry()` loop in `remove_database_entries_for_folder()` (L2548-2564) with a single call to `self.database.remove_entries_under_folder(folder_path)`.

DO NOT TOUCH:
- Do NOT change `_SQLITE_ENGINE_KWARGS = {"poolclass": NullPool, "connect_args": {"timeout": 60}}` or `Database.normalize_path()` (`abspath` + `normcase` + `NFC`) (`docs/PROBLEMS_AND_FIXES.md` #11).
- Do NOT introduce `alembic.ini` or manual migration directories.

VERIFICATION COMMAND & TARGET METRIC:
1. Run (PowerShell):
   $env:NOPAUSE = "1"; cmd /c "profiling\run_profile_widefolders.bat"
2. Verify query plans & keyword persistence via Python:
   venv\Scripts\python.exe -c "import sqlite3, tempfile, os, sys; sys.path.insert(0, 'app'); from database import Database; d = Database(os.path.join(tempfile.gettempdir(), 'vp_audit_test.db')); d.add_entry('a.mp4', r'C:\tmp\a.mp4', 1920, 1080); d.update_keywords(r'C:\tmp\a.mp4', 'cat, dog'); d.clear_entry_cache(); assert d.get_keywords(r'C:\tmp\a.mp4') == 'cat, dog', 'keyword lost!'; print('OK keyword persisted'); con = sqlite3.connect(os.path.join(tempfile.gettempdir(), 'vp_audit_test.db')); print('range:', con.execute('EXPLAIN QUERY PLAN SELECT file_path, rating, keywords FROM files WHERE file_path >= ? AND file_path < ?', ('c:\\tmp\\', 'c:\\tmp]')).fetchall()); print('cached:', con.execute('EXPLAIN QUERY PLAN SELECT file_path FROM files WHERE is_cached = 1').fetchall()); con.close()"
3. Target (Before -> After):
   - Prefix queries change from `SCAN files` to `SEARCH files USING INDEX idx_file_path (file_path>? AND file_path<?)`.
   - Startup `is_cached=1` load changes from `SCAN files` to `SCAN files USING COVERING INDEX idx_files_is_cached_true`.
   - `add_entry()` -> `update_keywords()` -> `clear_entry_cache()` -> `get_keywords()` persists `'cat, dog'` instead of losing keywords on `WHERE id IS NULL`.
   - Folder-cache DB cleanup drops from `O(N)` SQLite WAL fsync commits to `1` transaction.
```
