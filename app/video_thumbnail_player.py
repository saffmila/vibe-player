"""
Main Vibe Player window: folder tree, thumbnail grid, playback, search, and plugins.

``VideoThumbnailPlayer`` hosts the tree, grid, timeline, playlist, preferences,
hotkeys, tagging plugins, and folder watchers.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import math
from pathlib import Path

from PIL import Image, ImageTk, ImageOps, ImageDraw

_APP_DIR = Path(__file__).resolve().parent
_INSTALL_ROOT = _APP_DIR.parent

splash_proc = None
_DETACHED_PROCESS = 0x00000008
_splash_script = _APP_DIR / "splash_image.py"
_splash_image_primary = _APP_DIR / "assets" / "vibe_player_final.png"
_splash_image_legacy = _INSTALL_ROOT / "assets" / "vibe_player_final.png"


def _splash_image_to_show() -> Path | None:
    if getattr(sys, "frozen", False):
        base = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
        bundled = base / "assets" / "vibe_player_final.png"
        if bundled.is_file():
            return bundled
        return None
    if _splash_image_primary.is_file():
        return _splash_image_primary
    if _splash_image_legacy.is_file():
        return _splash_image_legacy
    return None


_splash_img = _splash_image_to_show()
if _splash_img is not None:
    if getattr(sys, "frozen", False):
        splash_proc = subprocess.Popen(
            [sys.executable, "--vibe-splash", str(_splash_img)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            creationflags=_DETACHED_PROCESS,
        )
    elif _splash_script.is_file():
        splash_proc = subprocess.Popen(
            [sys.executable, str(_splash_script), str(_splash_img)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            creationflags=_DETACHED_PROCESS,
        )

from log_window import LogWindow

os.environ["TQDM_DISABLE"] = "1"
os.environ["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"
os.environ["TRANSFORMERS_VERBOSITY"] = "error"

import gc
import threading
import queue
from queue import Queue
import cv2
import tkinter as tk
from tkinter import filedialog, ttk, messagebox

from file_operations import *
from image_loader import load_pil_image, get_pil_image_size
from gui_elements import *
from playlist import PlaylistManager
from folder_favorites import (
    FAVORITES_FILE,
    FolderFavoritesManager,
    load_folder_favorites,
    save_folder_favorites,
)
from folder_scroll_state import (
    SCROLL_STATE_FILE,
    load_folder_scroll_state,
    remember_folder_scroll,
    save_folder_scroll_state,
)

from statusbar import StatusBar
from database import Database
from virtual_folders import load_virtual_folders, save_virtual_folders, add_to_virtual_folder, create_virtual_folder
from clipboard_file_list import (
    clipboard_has_pastable_paths,
    clipboard_paste_is_move,
    get_clipboard_file_paths,
)
import json
import sqlite3
import shutil
import customtkinter as ctk
try:
    from send2trash import send2trash
except Exception:  # pragma: no cover - optional dependency fallback
    send2trash = None
try:
    from demo_tools import DemoNotifier
except ImportError:
    DemoNotifier = None  # type: ignore[misc, assignment]
from gui_elements import setup_menu
from gui_elements import save_preferences
from tkinter import Menu
from utils import (
    ThumbnailCache,
    clear_video_header_cache,
    get_video_size,
    probe_video_header_fast,
    resolve_directory_path_info,
)
import tkinter.font as tkFont
from debug_overlay import DebugOverlay
import signal
import traceback
import functools
import hashlib
import mimetypes
import faulthandler
import logging
import ctypes
from customtkinter import CTkImage

from plugin_manager import PluginManager
from info_panel import InfoPanelFrame
from collections import deque
from concurrent.futures import ThreadPoolExecutor

from video_operations import VideoPlayer, get_audio_devices, prewarm_vlc_instance, embed_vlc_window
from timeline_manager import TimelineManager
from timeline_bar_widget import TimelineBarWidget
from caption_editor_widget import CaptionEditorWidget
from prompt_preview_widget import PromptPreviewWidget
from multi_timeline_viewer import MultiTimelineViewer
from utils import create_menu
if sys.platform == "win32":
    import win32api
else:
    win32api = None
import string

import tkinterdnd2 as dnd

from vtp_constants import IMAGE_FORMATS, VIDEO_FORMATS
from vtp_mixin_dnd import VtpDndMixin
from vtp_mixin_grid import VtpGridMixin
from vtp_mixin_legacy_drag import VtpLegacyDragMixin
from vtp_mixin_preferences import VtpPreferencesMixin
from vtp_mixin_tagging import VtpTaggingMixin
from vtp_mixin_upscale import VtpUpscaleMixin
from vtp_mixin_birefnet import VtpBirefnetMixin
from vtp_mixin_window_layout import VtpWindowLayoutMixin
from vtp_virtual_grid import VtpVirtualGridMixin

from screeninfo import get_monitors
from hotkeys import DEFAULT_HOTKEYS, menu_accel, rename_accelerators_label


# Set the logging level for PIL to WARNING to suppress debug logs
logging.getLogger("PIL").setLevel(logging.WARNING)

# Keep a process-lifetime handle — faulthandler needs an open file; a ``with``
# block would close it immediately and break crash dumps.
_crash_log_path = _INSTALL_ROOT / "crash.log"
try:
    _crash_log_file = open(_crash_log_path, "a", encoding="utf-8")
    faulthandler.enable(file=_crash_log_file, all_threads=True)
except Exception:
    _crash_log_file = None
    logging.debug("Could not enable module-level faulthandler on crash.log", exc_info=True)

# Enable DPI awareness for accurate resolution detection (Windows only).
if sys.platform == "win32":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        logging.debug("Could not set process DPI awareness", exc_info=True)


# Tk iconphoto() with very large bitmaps (e.g. 300×300) has been observed to throw off
# non-client (caption) metrics on some Windows + per-monitor DPI combinations.
_WIN_ICONPHOTO_MAX_PX = 64


def _apply_windows_immersive_dark_titlebar(widget):
    """
    Use DWM immersive dark mode for the native caption (minimize / maximize / close bar)
    on Windows 10 1809+ and Windows 11. No-op on other platforms or if the API fails.
    """
    if sys.platform != "win32":
        return
    try:
        # update_idletasks() is only needed to force HWND creation; running it
        # unconditionally flushes the whole idle queue on every call.
        if int(widget.winfo_id() or 0) == 0:
            widget.update_idletasks()
        wid = int(widget.winfo_id())
        GA_ROOT = 2
        hwnd = ctypes.windll.user32.GetAncestor(wid, GA_ROOT) or wid
        # DWM attribute is per-HWND and sticky; skip repeat calls for the same root.
        if getattr(widget, "_dark_titlebar_hwnd", None) == hwnd:
            return
        DWMWA_USE_IMMERSIVE_DARK_MODE = 20
        use_dark = ctypes.c_int(1)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            hwnd,
            DWMWA_USE_IMMERSIVE_DARK_MODE,
            ctypes.byref(use_dark),
            ctypes.sizeof(use_dark),
        )
        widget._dark_titlebar_hwnd = hwnd
    except Exception:
        logging.debug("Immersive dark title bar could not be applied.", exc_info=True)


def handle_signal(signum, frame):
    logging.info(f"Received signal: {signum}")

# Use SIGINT or skip signal handling entirely
signal.signal(signal.SIGINT, handle_signal)


def _resolve_paths():
    """
    Resolve install paths for icons/assets and writable cache.

    Returns:
        app_dir: ``app/`` in source; portable root when frozen
        install_root: repo root in source; portable root when frozen
        cache_dir: ``<install_root>/thumbnail_cache`` (inside the app folder)
    """
    from app_paths import default_thumbnail_cache_dir, install_root as portable_root

    root = portable_root()
    if getattr(sys, "frozen", False):
        # Flat onedir: assets/icons live next to VibePlayer.exe.
        app_dir = root
        install_root = root
    else:
        app_dir = Path(__file__).resolve().parent
        install_root = root
    cache_dir = default_thumbnail_cache_dir()
    return app_dir, install_root, cache_dir


# logging.basicConfig(level=logging.DEBUG, format='%(asctime)s - %(levelname)s - %(message)s')


class VideoThumbnailPlayer(
    VtpVirtualGridMixin,
    VtpGridMixin,
    VtpDndMixin,
    VtpWindowLayoutMixin,
    VtpLegacyDragMixin,
    VtpTaggingMixin,
    VtpUpscaleMixin,
    VtpBirefnetMixin,
    VtpPreferencesMixin,
    dnd.TkinterDnD.Tk,
):
    """
    Main application window: folder tree, thumbnail grid, playback, playlist,
    search, preferences, plugins, and DnD. Subclasses TkinterDnD root for drag-and-drop.
    """
    # Compatibility shim for CustomTkinter DPI tracker.
    # TkinterDnD root does not implement these CTk APIs.
    def block_update_dimensions_event(self):
        self._dimensions_update_blocked = True

    def unblock_update_dimensions_event(self):
        self._dimensions_update_blocked = False

    def __init__(self, log_path):
        super().__init__()  # Must be the first call in __init__ (Tk / DnD).
        
        start_time = time.time()  # ⬅ start timer

        # --- Performance tuning parameters for thumbnail loading ---
        self.max_immediate_items = 40  # Max thumbs loaded synchronously blocking the UI
        self.chunk_time_limit = 0.060  # Max time (in seconds) the background loop can freeze UI
        self.min_chunk_size = 20     # Minimum thumbnails to process per background chunk.
        
        _initial_layout_done = False
        self.plugin_manager = PluginManager()
        threading.Thread(target=self.plugin_manager.load_plugins, daemon=True).start()
        logging.info("[PERF] Plugin loading moved to background thread.")
        self._pending_dpi_scale = None
        self._dimensions_update_blocked = False
        self._preview_timer = None
        self._preview_blocked = False
        self.thumbSelColor = "#4f575f"       #3399ff#b0b0b0       # or "#3399ff" for blue selection
        self.thumbBorderColor = "#282828" #  "#282828"
        self.thumbBGColor = "#181a1d"
        self.BackroundColor = "#101215"
        # bottom thumbnail color - if you want unreal5 style change to darker
        self.labelBGColor  =  "#181a1d" #101215  
        #color of fonts in top menu
        self.thumb_TextColor = "#c4c4c4" 
        self.LTreeBGColor = "#181a1d" ##1f1f1f
        self.TreeCursorColor = "#365f8d"

        self.tree_TextColor = "#c4c4c4" 

        # TkinterDnD root is a plain Tk window (not CTk), so without an explicit bg it stays white.
        # That shows up as a light frame around the top toolbar (padding).
        self.configure(bg=self.BackroundColor, highlightthickness=0, bd=0)
        self._last_menu_interaction_time = 0
        # DnD debounce: drag starts only after intentional button hold
        self._dnd_hold_ms = 180
        # For multi-select (e.g. Ctrl+A) use a shorter hold so drag still works with fast gestures.
        self._dnd_hold_ms_multi = 35
        # Tree DragInit fires before thumbnail DragInit; a long hold would block tree DnD.
        self._dnd_hold_ms_tree = 30
        # Anti-accidental drag: tree DnD only starts after the cursor actually travels this far
        # from the press point. A click (or a small hand shake on a folder / expander) never
        # crosses it, while an intentional drag does. The timeout caps the busy-poll window.
        # 24px is deliberately above the OS ~4px OLE threshold and the previous 12px value —
        # tree clicks (esp. near expanders) were still starting drags too often.
        self._dnd_drag_min_distance_px_tree = 24
        # Same idea for thumbnails: without a distance gate, micro-moves during a click/double-click
        # start OLE drag after hold_ms and ButtonRelease is swallowed (_dnd_drag_happened).
        self._dnd_drag_min_distance_px_thumb = 16
        self._dnd_drag_distance_timeout_ms = 800
        self._dnd_press_ts = 0.0
        self._dnd_press_kind = None   # "thumb" | "tree" | None
        self._dnd_press_path = None
        # Drop target dwell guard (anti-accidental drop)
        self._dnd_target_dwell_ms = 220
        self._dnd_tree_hover_since = 0.0
        # True = drag started inside our app (thumb/tree); Explorer / other app = False
        self._dnd_internal_drag = False
        # Thumbnail drag-out actually began (avoids collapsing multi-select on LMB release).
        self._dnd_drag_happened = False
        # Set by real double-click open so the following ButtonRelease is not treated as a new click.
        self._thumb_double_click_consumed = False
        # Confirm dialogs before DnD copy/move (default on — can disable in preferences)
        self.dnd_confirm_dialogs = True
        # Include image/video caption sidecars (.txt) with copy/move (default on)
        self.copy_move_with_captions = True
        self.folder_title_font_base_size = 12
        self.folder_title_font = ctk.CTkFont(size=self.folder_title_font_base_size, weight="bold") # Or choose size/weight you prefer 
        self.thumb_BorderSize = 14
        self.thumb_Padding = 2
        self.outlinewidth=2 # deselected outline (+1px for better visibility)
        self.Select_outlinewidth=2 #selected outline (+1px for better visibility)
        self.load_time_history = []
        self.rows = 4
        self.columns = 4
        self.visible_range    = (0, 0)
        self.selected_thumbnail_path = None
        self.lastcolumns = 4
        self.thumbnail_chunk_size = 100
        self.thumbnail_size_option = ctk.StringVar(value="320x240")
        self.thumbnail_size = (320, 240)
        self.widefolder_size = (320, 160)  # New wide thumbnail size for folders  (320, 160)
        self.cache_enabled = True
        self.hud_enabled = True
        self.thumbFontSize = 7  # Default font size for RIGHT thumbs panel
        self.base_font_size = 11  # Default font size for LEFT  TREE panel
        
        self.row_height = 30
        
        self.current_dpi_scale = self.get_windows_scaling_factor()
        logging.info(f"Initial DPI scale detected: {self.current_dpi_scale}")

        self.update_all_scaling(self.current_dpi_scale)

        self.bind("<Configure>", self.on_window_resize)
        self.log_path = log_path
        self.log_window = None
        self.watchdog_observer = None
        self.watchdog_handler = None
        self._watchdog_suspended = False
        self._watchdog_stopping = False
        self._watchdog_debounce_id = None
        self._watchdog_debounce_ms = 15000  # 15s — less disruptive during normal work
        self._watchdog_load_retries = 0
        self._watched_directory = None
        # Off by default: full-grid reload flickers/freezes; use toolbar Refresh / F5 instead.
        self.auto_refresh_folder = False
        self.thumbnail_widgets = []  # Keep track of thumbnail widgets  
        
        
        # --- resolved, portable paths ---
        _app_dir, _install_root, _cache_dir = _resolve_paths()
        self.default_directory = str(_app_dir)
        
        
        self.thumbnail_cache_path = str(_cache_dir)
        os.makedirs(self.thumbnail_cache_path, exist_ok=True)

        self.thumbnail_cache = ThumbnailCache(cache_dir=self.thumbnail_cache_path)
        
        icon_png_path = os.path.join(self.default_directory, 'icons', 'vibe_player.png')
        icon_ico_path = os.path.join(self.default_directory, 'icons', 'vibe_player.ico')

        # Windows taskbar groups windows by AppUserModelID. Setting it helps preserve
        # the custom app icon instead of generic python icon in some environments.
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("vibe.player.app")
        except Exception:
            pass

        # Keep a strong reference to icon image; without it, Tk can revert to default icon.
        self._app_icon_image = None
        try:
            if os.path.exists(icon_png_path):
                _ico_img = Image.open(icon_png_path)
                if max(_ico_img.size) > _WIN_ICONPHOTO_MAX_PX:
                    _ico_img = ImageOps.contain(
                        _ico_img,
                        (_WIN_ICONPHOTO_MAX_PX, _WIN_ICONPHOTO_MAX_PX),
                        Image.LANCZOS,
                    )
                self._app_icon_image = ImageTk.PhotoImage(_ico_img.convert("RGBA"))
                self.iconphoto(True, self._app_icon_image)
                logging.info(f"[ICON] Loaded app icon from PNG: {icon_png_path}")
            elif os.path.exists(icon_ico_path):
                # Fallback to .ico for environments where PNG is missing.
                _ico_img = Image.open(icon_ico_path)
                if max(_ico_img.size) > _WIN_ICONPHOTO_MAX_PX:
                    _ico_img = ImageOps.contain(
                        _ico_img,
                        (_WIN_ICONPHOTO_MAX_PX, _WIN_ICONPHOTO_MAX_PX),
                        Image.LANCZOS,
                    )
                self._app_icon_image = ImageTk.PhotoImage(_ico_img.convert("RGBA"))
                self.iconphoto(True, self._app_icon_image)
                logging.info(f"[ICON] Loaded app icon from ICO: {icon_ico_path}")
            else:
                logging.warning(f"[ICON] Icon file not found: {icon_png_path}")
        except Exception as e:
            logging.warning(f"[ICON] Failed to set iconphoto: {e}")

        # iconbitmap can help taskbar icon on some Windows/Tk builds, so try it as best effort.
        try:
            if os.path.exists(icon_ico_path):
                self.iconbitmap(icon_ico_path)
        except Exception:
            pass
            

        self.settings_file = "recent_directories.json"
        self.memory_cache = True
        self.active_player = None
        self.total_files_to_process = 0
        self.processed_files_count = 0
        self.capture_method_var = tk.StringVar(value="OpenCV")
        self.current_directory = self.default_directory
        self.selected_thumbnails = []
        self.wide_folders = []  # Track wide folder paths for selection handling
        self._wide_folder_stats_cache = {}  # normalize_path(folder) -> aggregate stats dict
        self._wide_folder_left_gutter_px = None  # one left-column width per wide-folder batch
        self._folder_media_presence_cache = {}  # normalize_path(folder) -> bool
        # After "Remove thumbnails in tree", block VGrid/legacy auto update_cache_status(cd, True)
        # until the user runs subtree scan on that path (or a covering path).
        self._folder_cache_mark_blocked_roots: set[str] = set()
        # After Clear Thumbnails: show empty preview slots until user leaves folder or runs scan/refresh.
        self._thumb_grid_suppress_decode_until_nav = False
        self._last_tree_rename_scope_ts = 0.0
        self._last_thumb_rename_scope_ts = 0.0
        self._video_health_cache = {}  # normalize_path(file) -> {"k": (size, mtime_ns), "health": str}
        self.wide_folder_stats_font = ctk.CTkFont(size=10)
        self._tree_sync_after_id = None
        self.option_menu = None  # Initialize option_menu here
        self._thumb_click_after_id = None
        self.preview_on = True
        self.ShowTWidget = False
        self.setup_styles()
        self.status_queue = queue.Queue()
        self._panel_info_io_queue = queue.Queue(maxsize=8)
        self._panel_info_io_worker_started = False
        self.status_bar = StatusBar(self)
        # Initialize thumbnail time as a float representing percentage (default: 10% of video duration)
        self.thumbnail_time = 0.1  # Default value: 10% of video duration

        self.folder_view_mode = ctk.StringVar(value="Standard")  # default "Standard" (Wide mode via checkbox)
        # Block folder-view refresh until startup restore finishes — load_preferences
        # writes this var and would otherwise open default_directory before the last folder.
        self._initial_folder_loaded = False
        self.folder_view_mode.trace_add("write", self._on_folder_view_changed)
        
        self.wide_folders_check_var = tk.BooleanVar()
        self.wide_folders_check_var.trace_add("write", self._on_check_var_changed)
        # Compatibility-first default: keep trying suspect files unless user disables it.
        self.play_broken_videos_var = tk.BooleanVar(value=True)
        self.play_broken_videos = True
        # Wide folder styling variables
        self.wide_folder_cornerRadius = 12     # corner radius for wide-folder cards
        self.wide_folder_gap = 15              # filmstrip spacing between tiles
        self.wide_folder_borderWidth = 0       # idle card outline (0 = none)
        self.wide_folder_borderColor = "#555555"  # idle outline color
        self.wide_folder_sel_outline_width = 3    # selected card outline
        self.wide_folder_sel_outline_color = self.thumbSelColor  # same as standard folders
        self.wide_folder_innerThumbRadius = 10  # corner radius for thumbs inside wide strip
        # Fixed uniform slots (aligned across rows) + silent placeholders for empty slots
        self.wide_folder_cover_tiles = True
        self.wide_folder_tile_aspect = 1.35    # uniform W/H for every slot
        self.wide_folder_fill_slots = True     # pad missing thumbs with placeholders
        self.wide_folder_tile_inset_px = 8     # black frame: image inset inside tile
        self.wide_folder_min_tile_aspect = 0.62
        self.wide_folder_max_tile_aspect = 2.05
        self.wide_folder_hero_scale = 1.0
        # Filmstrip container chrome (Preferences → Debug, only with run_debug.bat / --debug)
        self.wide_folder_tile_bg = "#000000"   # gutters + tile frame color
        self.wide_folder_tile_bg_alpha = 255   # 0..255 (255 = opaque)
        self.wide_folder_strip_end_pad_px = 40  # cinematic pad past first/last thumb
        # Edge fade is applied at DISPLAY time on the preview edges (not baked into PNG)
        self.wide_folder_edge_fade_px = 56
        self.wide_folder_edge_fade_strength = 0.5  # 1.0 = full fade-to-transparent; 0.5 = softer
        self.wide_folder_show_divider = False  # title/filmstrip rule off by default
        self.wide_folder_divider_color = "#4a5056"
        self.wide_folder_divider_width = 1     # px
        self.vg_wide_show_divider = False      # keep in sync with wide_folder_show_divider
        self.vg_wide_preview_count = 5        # configurable slot count (also in View menu)
        self.wide_folder_left_frac = 0.27      # title column; divider sits just after it
        # Preferences → Debug section only when launched via run_debug.bat (--debug)
        self.debug_prefs_enabled = "--debug" in sys.argv
        # SeedVR / RIFE promo strip padding (Preferences → Debug)
        self.promo_strip_pad_x = 4
        self.promo_strip_pad_top = 4

        self.numwidefolders_in_col = 1
        # StringVar for controlling thumbnail time via slider
        self.thumbnail_time_var = tk.IntVar(value=int(self.thumbnail_time * 100))  # Convert to percentage for the slider
        self.showFolderImages = True
        self.thumb_queue = Queue()
        self.gui_render_queue = Queue()
        self.thumb_batch_size = 24
        self.thumb_queue_running = False
        self.autotag_settings = TaggingSettings()
        self.after_jobs = []
        self.autotag_settings.load_from_json()

        self._last_click_time = 0
        self._click_timer = None
        self._click_interval = 250  # ms
        

        # Filled on demand (Preferences / prefs default) — see ``ensure_audio_devices_loaded``.
        # Probing PortAudio via sounddevice during heavy UI (DPI move, big folder) has been seen to hard-crash.
        self.audio_devices = []
        self._audio_devices_probe_done = False
        
        self.status_bar.set_stop_callback(self.stop_scan)
        self.selected_rating = 0
        self.sort_reverse = False
        self.update_thread = threading.Thread(target=self._update_status)
        self.update_thread.daemon = True
        self.update_thread.start()
        
        # --- ADD THESE TWO LINES FOR FOLDER COLORS ---
        self.folder_color_media = "#242b33"  # A nice blue for folders with media
        self.folder_color_empty = "#8a795d"  # A subtle gold/brown for empty folders
        optimal_workers = min(32, (os.cpu_count() or 4) + 4)

        self.executor = ThreadPoolExecutor(max_workers=optimal_workers, thread_name_prefix='ThumbnailWorker')
        # Keep directory listing/sorting responsive even when thumbnail workers are saturated.
        self.io_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix='DirLoader')
        # Dedicated 1-worker pool for virtual-grid metadata probing so it never starves
        # DirLoader (io_executor); pre-warmed at startup so the UI thread never calls
        # Thread.start() during folder navigation.
        self._meta_probe_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='MetadataProbe')
        self._meta_probe_executor.submit(lambda: None)
        
        logging.info(f"[DEBUG INIT] Thread pool created: id={id(self.executor)}, shutdown={self.executor._shutdown}")

        def simple_test_task():
            import threading
            logging.info(f"[EXECUTOR TEST] >>> test task on thread {threading.current_thread().name} <<<")
        self.executor.submit(simple_test_task)

        self.img_cache = {}
        self._status_queue_after_id = None
        self.check_status_queue()
        self.recursive_tree_refresh = False
        self.get_vidsize = False
        self.get_imgsize = True
        self.autoplay_vid = True
        # Tree/grid PhotoImages: loaded from update_all_scaling() (startup + DPI changes).
        self.thumbnail_labels = {}
        self.current_volume = 100
        self.quick_acces_history = 15
        self.selected_file_path = None
        self.current_image_window = None
        # False = Tk legacy viewer (default); True = Pyglet/OpenGL (settings.json)
        self.image_viewer_use_pyglet = False
        # FastStone-style: open image viewer in fullscreen on double-click
        self.image_viewer_open_fullscreen = True
        self.search_window = None
        self.skip_generated = True
        self.search_param = ctk.StringVar(value="filename")  # Initialize with a default value
        self.thumbnail_format = "jpg"
        self.title("Vibe Player")
        self.previous_size = (self.winfo_width(), self.winfo_height())
        self.set_default_window_geometry()
        self.update_idletasks()  # needed for correct width/height
        _apply_windows_immersive_dark_titlebar(self)
        self.after_idle(_apply_windows_immersive_dark_titlebar, self)

        self.show_empty_strips_var = tk.BooleanVar(value=True)  # default on    
        self.thumbnail_rating_widgets = {}
        self.metadata_cache = {}
        self.db_name = "catalog.db"
        t0 = time.time()
        self.database = Database(self.db_name)
        _orig_db_update_keywords = self.database.update_keywords

        def _db_update_keywords_invalidate_wide_stats(file_path, keywords):
            _orig_db_update_keywords(file_path, keywords)
            self._wide_folder_stats_cache.clear()

        self.database.update_keywords = _db_update_keywords_invalidate_wide_stats
        logging.info(f"[TIMER] Database init: {time.time() - t0:.2f}s")
        self.file_ops = FileOperations(self, VIDEO_FORMATS, IMAGE_FORMATS)
        
        self.debug_overlay = DebugOverlay(self)

        self._previous_size = (self.winfo_width(), self.winfo_height())
        self.video_files      = []          # avoid AttributeError before first load
        # This variable acts as a lock to prevent duplicate loading processes.
        self._is_loading = False
        # Cancellation token: incremented on every new load; each async phase checks it.
        self._render_id = 0
        # Debounce job for TreeView folder selection
        self._debounce_job: str | None = None
        # CTkComboBox dropdown mouse-up can "fall through" to tree/thumbs below.
        self._ignore_pointer_navigation_until = 0.0
        # While syncing tree selection to current_directory, ignore folder loads from <<TreeviewSelect>>.
        self._suppress_tree_select_navigation = False
        # True: delete to Recycle Bin; False: permanent delete.
        self.delete_to_trash = True

       
        # Variable to hold the state of the checkbox (True/False)
        # We'll set the default to True, so clearing results is the initial behavior.
        self.clear_search_var = ctk.BooleanVar(value=True)
        # Limit DB search to a folder prefix (checkbox + optional explicit path from tree RMB).
        self.search_scope_only_var = ctk.BooleanVar(value=False)
        self.search_scope_path = None  # pinned folder from tree "Search folder"
        self.search_scope_pinned = False  # True only while scope comes from RMB Search folder
        # A list to store and accumulate search results
        self.current_search_results = []
        self.search_results_active = False
        self.search_results_query = ""
        self.search_results_count = 0
        self.search_results_page_size = 250
        self._search_all_results = []
        self._search_loaded_count = 0
        self._search_pending_results = []
        self.search_results_return_directory = self.current_directory

        # Folder icons for grid (yellow placeholders if load fails)
        icons_dir = os.path.join(self.default_directory, "icons")
        
        try:
            self.folder_icon = ctk.CTkImage(
                light_image=Image.open(os.path.join(icons_dir, "folder.png")), 
                dark_image=Image.open(os.path.join(icons_dir, "folder.png")),
                size=(96, 96)
            )
            self.folder_icon_green = ctk.CTkImage(
                light_image=Image.open(os.path.join(icons_dir, "folder_g.png")), 
                dark_image=Image.open(os.path.join(icons_dir, "folder_g.png")),
                size=(96, 96)
            )
        except Exception as e:
            logging.error(f"[GUI-ERROR] Failed to load folder icons from {icons_dir}: {e}")
 
        self.multiple_vid_instances = False
        self.auto_play = True
        self.subtitles_enabled=True
        self.recent_directories = []
        self.recent_directories = load_recent_directories(self.settings_file)
        logging.info(f"Loading recent directories from: {os.path.abspath(self.settings_file)}")
        self.folder_favorites = load_folder_favorites(FAVORITES_FILE)
        self.folder_favorites_manager = FolderFavoritesManager(self)
        self.folder_scroll_positions = load_folder_scroll_state(SCROLL_STATE_FILE)
        self.is_fullscreen = False
        self.processed_directories = set()

        self.video_output_var = ctk.StringVar()
        self.audio_output_var = ctk.StringVar()
        self.hardware_decoding_var = ctk.StringVar()
        self.audio_device_var = ctk.StringVar()

        setup_menu(self)
        self.setup_styles()
        self.thumbnail_images = []
        self.image_references = []
        t1 = time.time()
        self.setup_gui()
        logging.info(f"[TIMER] GUI setup: {time.time() - t1:.2f}s")

        self.paned_window = tk.PanedWindow(
            self,
            orient=tk.HORIZONTAL,
            bg="#2d2d2d",
            bd=0,
            sashwidth=10,
            showhandle=False,
            relief='flat'
        )

        
        self.paned_window.pack(fill=ctk.BOTH, expand=True, padx=0, pady=0)
        self.left_frame = ctk.CTkFrame(self, width=330, fg_color=self.LTreeBGColor, corner_radius=0)
        self.left_frame.pack(side=ctk.LEFT, fill=ctk.Y)
        self.left_frame.pack_propagate(False)
   
       
        # Tree + InfoPanel in PanedWindow for resizable split
        self.left_split = tk.PanedWindow(self.left_frame, orient=tk.VERTICAL, bg="#2d2d2d", sashwidth=10)
        self.left_split.pack(fill=ctk.BOTH, expand=True)

        self.tree_frame = ctk.CTkFrame(self.left_split, fg_color="#2d2d2d")
        self.left_split.add(self.tree_frame)

        self.info_panel_container = TogglePanelFrame(self.left_split, title="Info Panel", app=self)

        self.info_panel = InfoPanelFrame(self.info_panel_container)

        self.info_panel.pack(fill="both", expand=True)

        # Wire VIDEO/STRIPS switch (multi_viewer is lazy; callback must exist now)
        if hasattr(self.info_panel, "preview_mode_switch"):
            self.info_panel.preview_mode_switch.configure(command=self._on_preview_mode_change)

        # 3. Add the whole panel to the PanedWindow
        self.left_split.add(self.info_panel_container)
        self.left_split.paneconfig(self.info_panel_container, minsize=100, height=150)

        self.right_frame = ctk.CTkFrame(self)
        self.right_frame.pack(side=ctk.RIGHT, fill=ctk.BOTH, expand=True)

        video_path = None
        video_name = ""
        # Info panel height is adjusted after the window is shown
        self.timeline_manager = TimelineManager(
            thumbnail_size=(320, 240),
            thumbnail_format="jpg",
            cache_dir=self.thumbnail_cache_path  #  "thumbnail_cache"
        )
        self.multi_viewer = None          # lazy init – created on first multi-select
        self.timeline_strip_count = 20    # max strips (safety cap)
        self.preview_window_strip_limit = True
        # VLC quality/post-processing options (overridable from Preferences)
        self.vlc_enable_postproc = False
        self.vlc_postproc_quality = 6
        self.vlc_enable_gradfun = False
        self.vlc_enable_deinterlace = False
        self.vlc_skiploopfilter_disable = False
        
        
        # Right split: thumbnails + timeline
        self.right_split = tk.PanedWindow(self.right_frame, orient=tk.VERTICAL, bg="#2d2d2d", sashwidth=10)
        self.right_split.pack(fill=ctk.BOTH, expand=True)

        self.frame = ctk.CTkFrame(self.right_split, fg_color=self.BackroundColor, corner_radius=0)  # parent: right_split
        self.canvas = tk.Canvas(
            self.frame,
            bg=self.BackroundColor,
            bd=0,
            highlightthickness=0,
            relief="flat"
        )
        self.canvas.pack(side="left", fill=ctk.BOTH, expand=True)

        # Thumbnails panel in the split
        self.right_split.add(self.frame)

        self.timeline_container = TogglePanelFrame(self.right_split, title="Timeline", app=self)

        # Mode switch: Timeline | Captions | Prompt (opt-in via View menu)
        self.bottom_panel_mode = "Timeline"
        self.bottom_panel_mode_var = ctk.StringVar(value="Timeline")
        if not hasattr(self, "captions_mode_enabled_var"):
            self.captions_mode_enabled_var = ctk.BooleanVar(value=False)
        self.bottom_panel_switch = ctk.CTkSegmentedButton(
            self.timeline_container.header_frame,
            values=["Timeline", "Captions", "Prompt"],
            variable=self.bottom_panel_mode_var,
            width=240,
            height=18,
            font=ctk.CTkFont(size=10),
            command=self.set_bottom_panel_mode,
        )
        # Packed only when captions mode is enabled (see set_captions_mode_enabled)

        # Autosave — Captions mode only
        self.caption_autosave_var = ctk.BooleanVar(value=True)
        self.caption_autosave_check = ctk.CTkCheckBox(
            self.timeline_container.header_frame,
            text="Autosave",
            variable=self.caption_autosave_var,
            width=90,
            height=18,
            checkbox_width=16,
            checkbox_height=16,
            font=ctk.CTkFont(size=10),
            command=self._on_caption_autosave_toggled,
        )

        # Auto load prompt — Prompt mode only (default on)
        self.prompt_autoload_var = ctk.BooleanVar(value=True)
        self.prompt_autoload_check = ctk.CTkCheckBox(
            self.timeline_container.header_frame,
            text="Auto load",
            variable=self.prompt_autoload_var,
            width=100,
            height=18,
            checkbox_width=16,
            checkbox_height=16,
            font=ctk.CTkFont(size=10),
            command=self._on_prompt_autoload_toggled,
        )

        self.timeline_widget = TimelineBarWidget(
            parent=self.timeline_container,
            controller=self,
            video_path=video_path,
            timeline_manager=self.timeline_manager,
            on_seek=self.seek_video
        )
        self.timeline_widget.pack(fill="both", expand=True)

        self.caption_editor = CaptionEditorWidget(
            parent=self.timeline_container,
            controller=self,
        )
        # Packed only when Captions mode is active

        self.prompt_preview = PromptPreviewWidget(
            parent=self.timeline_container,
            controller=self,
        )
        # Packed only when Prompt mode is active

        self.timeline_container.content_widget = self.timeline_widget
        self.timeline_container.parent_paned = self.right_split
   
        self.right_split.add(self.timeline_container)
        self.right_split.paneconfig(self.timeline_container, minsize=100, height=150)

                    
        # Safe if no video is selected yet
        if self.selected_file_path:
            video_path = self.selected_file_path
            video_name = os.path.basename(self.selected_file_path)
        else:
            video_path = None
            video_name = ""
        
        # 4. Dismiss splash once GUI is up
        if splash_proc is not None:
            try:
                splash_proc.terminate()
            except Exception as e:
                logging.info(f"Could not terminate splash screen: {e}")
                

        # Add Left Frame (Folder Tree) to PanedWindow
        self.paned_window.add(self.left_frame)

        #folder tree
        self.tree_style = ttk.Style()
        self.tree_style.theme_use("clam")

        style = ttk.Style()
        style.theme_use("clam")

        # Remove tree border via custom ttk layout
        style.layout("NoBorder.Treeview", [('Treeview.treearea', {'sticky': 'nswe'})])
        style.map("Treeview", background=[("selected", self.TreeCursorColor)])  # soft dark gray
        style.map("Treeview", background=[("selected", "#2e2e2e")], foreground=[("selected", "#d0d0d0")])

        self.tree = ttk.Treeview(
            self.tree_frame,
            style="NoBorder.Treeview",
            show="tree",
            selectmode="extended",
        )
        self.tree["show"] = "tree"  # This hides the column header row
        self._node_path_cache: dict[str, str] = {}   # normalized_path → tree item_id
        self._node_missing_cache: set[str] = set()   # paths confirmed NOT in tree (negative cache)
        
     
        # styling scrollbar for left tree
        # IMPORTANT: pack scrollbar BEFORE tree. If tree packs first with fill=BOTH+expand,
        # it steals full width and CTkScrollbar often ends up 0 px wide (wheel scroll works, bar "vanishes").
        self.tree_vsb = ctk.CTkScrollbar(
            self.tree_frame,
            orientation="vertical",
            command=self.tree.yview,
            fg_color="#1e1e1e",             # background of scrollbar track
            button_color="#242b33",         # color of the handle
            button_hover_color="#244459",   # handle on hover
            width=14                         # adjust as needed
        )
 
        self.tree_vsb.configure(command=self.on_tree_scrollbar)
        self.tree.configure(takefocus=False)
        self.tree_vsb.pack(side=ctk.RIGHT, fill=ctk.Y)
        self.tree.pack(side=ctk.LEFT, fill=ctk.BOTH, expand=True, padx=0, pady=0)
        self.tree.configure(yscrollcommand=self.tree_vsb.set)

        self.tree["columns"] = ("path")
        self.tree.column("path", width=0, stretch=ctk.NO)

        self.tree.bind('<<TreeviewOpen>>', self.open_node)
        self.tree.bind('<ButtonPress-1>', self._on_tree_left_click)
        self.tree.bind('<ButtonPress-1>', self._dnd_mark_tree_press, add="+")

        self.tree.bind("<ButtonRelease-3>", lambda e: self.show_tree_context_menu(e, self.tree.identify_row(e.y)))

        self.tree.bind("<ButtonPress-2>", lambda e: self.start_drag(e, source_type="tree"))
        self.tree.bind("<ButtonRelease-2>", lambda e: [self.drop_item(e, copy_mode=False), self.end_drag(e)])
        self.tree.bind('<B2-Motion>', self.drag_motion_tree)
        self.tree.bind("<MouseWheel>", self.on_tree_scroll_event)
        self.tree.bind("<Shift-MouseWheel>", self.on_tree_scroll_event)
        self.tree.bind("<<TreeviewSelect>>", self.select_item)
    
        # Drag data placeholder
        self.drag_data = {"item_id": None, "path": None}
        self.bind("<MouseWheel>", self._on_mouse_wheel)
        self.bind("<Shift-MouseWheel>", self._on_shift_mouse_wheel)

        self.canvas.bind('<Button-1>', self.detect_canvas_click)
        self.canvas.bind("<Button-3>", self._on_thumbnail_canvas_empty_rmb, add="+")
        self.canvas.bind("<Enter>", self._focus_thumb_canvas_on_enter)
        self.canvas.bind("<Configure>", self._on_main_canvas_configure)

        self.canvas.bind("<Up>",   lambda e: self.move_selection("up", shift=(e.state & 0x0001), ctrl=(e.state & 0x0004)))
        self.canvas.bind("<Down>", lambda e: self.move_selection("down", shift=(e.state & 0x0001), ctrl=(e.state & 0x0004)))
        self.canvas.bind("<Left>", lambda e: self.move_selection("left", shift=(e.state & 0x0001), ctrl=(e.state & 0x0004)))
        self.canvas.bind("<Right>",lambda e: self.move_selection("right", shift=(e.state & 0x0001), ctrl=(e.state & 0x0004)))

        t2 = time.time()
        logging.info(f"[TIMER] Tree populate: {time.time() - t2:.2f}s")

        self.scrollbar = ctk.CTkScrollbar(
            self.frame,
            orientation="vertical",
            command=self.canvas.yview,
            fg_color="#1e1e1e",             # background of scrollbar track
            button_color="#242b33",         # color of the handle
            button_hover_color="#244459",   # handle on hover
            width=14                         # adjust as needed
        )

        self.scrollable_frame = ctk.CTkFrame(self.canvas, fg_color=self.BackroundColor) #self.BackroundColor
        self.search_results_banner = None
        self._create_search_results_banner()
        # nove prehoz z displ visibl
        self.wide_folders_frame = ctk.CTkFrame(self.scrollable_frame, fg_color=self.thumbBGColor)  # self.thumbBGColor Container for wide folders
        self.regular_thumbnails_frame = ctk.CTkFrame(self.scrollable_frame, fg_color=self.thumbBGColor)  # self.thumbBGColorContainer for regular thumbnails

        # 3. Keep this block: updates vertical scrollregion (width is handled separately)
        #    Skip when virtual grid is active — it manages scrollregion itself.
        self.scrollable_frame.bind(
            "<Configure>",
            lambda e: (
                self.canvas.configure(scrollregion=self.canvas.bbox("all"))
                if not getattr(self, '_vg_active', False) else None
            )
        )
             
     
     
        self.scrollable_frame.bind("<Button-1>", self.print_widget_info)

        # Filler at top of scrollable_frame for top alignment
        self.filler = tk.Frame(self.scrollable_frame, height=1 ,   bg=self.BackroundColor   ) # bg=self.BackroundColor 

        self.filler.pack(side="top", fill="x")
        
        # Allow mouse wheel events to pass through to the canvas
        # self.filler.bindtags((self.canvas,))
        # Pass mouse wheel events directly to the canvas
        self.filler.bind("<MouseWheel>", self._on_mouse_wheel)
        self.filler.bind("<Shift-MouseWheel>", self._on_shift_mouse_wheel)
        self.filler.bind("<Button-3>", self._on_thumb_container_empty_rmb)

        self.scrollable_frame.bind("<Button-3>", self._on_thumb_container_empty_rmb)
        self.wide_folders_frame.bind("<Button-3>", self._on_thumb_container_empty_rmb)
        self.regular_thumbnails_frame.bind("<Button-3>", self._on_thumb_container_empty_rmb)

        # self.filler .bind('<Button-1>', self.detect_canvas_click)
        self.scrollable_frame_window_id = self.canvas.create_window((0, 0), window=self.scrollable_frame, anchor="nw")
        
        # self.canvas.configure(yscrollcommand=self.scrollbar.set)
        self.canvas.configure(yscrollcommand="")

        self.paned_window.add(self.right_frame)

        self.canvas.pack(side="left", fill=ctk.BOTH, expand=True)
        self.scrollbar.pack(side="right", fill="y")

        self.init_virtual_grid()

        self.current_video_window = None
        logging.info("[DEBUG] current_video_window closed/set to None")
        self.selected_thumbnail = None
        self.cap = None
        self.hover_popup = None
        self.hover_label = None
        
     
        self.after(500, self.toggle_fullscreen)
        self.protocol("WM_DELETE_WINDOW", self.on_closing)
        # Auto-dump all thread stacks to app.fault.log if the UI thread stalls.
        try:
            from ui_hang_watchdog import start as _start_ui_hang_watchdog

            _start_ui_hang_watchdog(self)
        except Exception:
            logging.debug("UI hang watchdog failed to start", exc_info=True)

        self.playlist_manager = PlaylistManager(self, self)
        self.demo_notifier = (
            DemoNotifier(self, _APP_DIR / "demo_texts.json") if DemoNotifier else None
        )
        self.after(2000, lambda: self._demo_toast("demo_ui"))
        self.bind_global_keys()
        t3 = time.time()
        self.load_virtual_libraries()
        logging.info(f"[TIMER] Load virtual libraries: {time.time() - t3:.2f}s")
        
        t4 = time.time()
        self.load_preferences()
        logging.info(f"[TIMER] load preferences: {time.time() - t4:.2f}s")

        # Apply matching widget_scale to the tree
        if self.current_dpi_scale > 1.5:
            initial_widget_scale = 1.2
        else:
            initial_widget_scale = 0.9
        
        self.update_treeview_scaling(initial_widget_scale)
        end_time = time.time()  # ⬅ stop timer
        logging.info(f"[TIMER] Full __init__ took {end_time - start_time:.2f} seconds")

        self.filler.update_idletasks()
        logging.info("[DEBUG] Filler exists: %s", self.filler.winfo_exists())
        logging.info("[DEBUG] Filler size: %s x %s", self.filler.winfo_width(), self.filler.winfo_height())
        logging.info("[DEBUG] Filler position: %s, %s", self.filler.winfo_x(), self.filler.winfo_y())
        
        self.after(400, self.initialize_gui_content)  # defer heavy init        
        self.after(1000, self.set_initial_split_heights)

        self._setup_dnd()

        # Per-window DPI can differ from primary monitor (GetDC in get_windows_scaling_factor).
        # Re-sync once HWND exists so tk/CTk scaling matches the caption monitor.
        self.after(80, self._sync_window_dpi_from_hwnd)
        self.after(400, self._sync_window_dpi_from_hwnd)
        self.after(3500, self._start_vlc_prewarm)

    def _start_vlc_prewarm(self) -> None:
        if getattr(self, "_vlc_prewarm_started", False):
            return
        self._vlc_prewarm_started = True
        try:
            video_output = self.video_output_var.get()
            audio_output = self.audio_output_var.get()
            hardware_decoding = self.hardware_decoding_var.get()
            audio_device = self.audio_device_var.get()
            use_gpu_upscale = bool(getattr(self, "gpu_upscale", False))
        except Exception as exc:
            logging.debug("[VLC Warmup] Could not capture VLC preferences: %s", exc)
            return

        class _WarmupPrefs:
            pass

        prefs = _WarmupPrefs()
        prefs.vlc_enable_postproc = bool(getattr(self, "vlc_enable_postproc", False))
        prefs.vlc_postproc_quality = int(getattr(self, "vlc_postproc_quality", 6))
        prefs.vlc_enable_gradfun = bool(getattr(self, "vlc_enable_gradfun", False))
        prefs.vlc_enable_deinterlace = bool(getattr(self, "vlc_enable_deinterlace", False))
        prefs.vlc_skiploopfilter_disable = bool(getattr(self, "vlc_skiploopfilter_disable", False))

        def _worker() -> None:
            prewarm_vlc_instance(
                controller=prefs,
                video_output=video_output,
                audio_output=audio_output,
                hardware_decoding=hardware_decoding,
                audio_device=audio_device,
                use_gpu_upscale=use_gpu_upscale,
            )

        threading.Thread(target=_worker, name="VLCPrewarm", daemon=True).start()

    def _sync_window_dpi_from_hwnd(self, _attempt: int = 0) -> None:
        if sys.platform != "win32":
            return
        try:
            # Only force HWND creation when it does not exist yet (retry loop below).
            if int(self.winfo_id() or 0) == 0:
                self.update_idletasks()
            wid = int(self.winfo_id())
            if wid == 0:
                if _attempt < 10:
                    self.after(100, lambda: self._sync_window_dpi_from_hwnd(_attempt + 1))
                return
            detected = ctypes.windll.user32.GetDpiForWindow(wid) / 96.0
            prev = float(getattr(self, "current_dpi_scale", 1.0) or 1.0)
            if abs(detected - prev) <= 0.02:
                return
            logging.info(
                "[DPI] _sync_window_dpi_from_hwnd: scale %.4f -> %.4f (per-window HWND)",
                prev,
                detected,
            )
            self.current_dpi_scale = detected
            self.update_all_scaling(detected)
            _apply_windows_immersive_dark_titlebar(self)
        except Exception as exc:
            logging.debug("[DPI] _sync_window_dpi_from_hwnd: %s", exc)

    def _demo_toast(self, text_key: str) -> None:
        if getattr(self, "demo_notifier", None):
            self.demo_notifier.show(text_key)

    def auto_tag_selected_items(self, clicked_path=None, *args, **kwargs):
        """
        Processes all currently selected thumbnails (images and videos) sequentially.
        If no multiple selection exists, it falls back to the specifically right-clicked item.
        Runs in a single background thread to prevent resource clashes.
        Updates the UI strictly following status bar guidelines.
        """
        selected_paths = []

        # 1. Try to get globally selected items first (multiple selection)
        if hasattr(self, 'selected_thumbnails') and self.selected_thumbnails:
            selected_paths = [item[0] for item in self.selected_thumbnails if not os.path.isdir(item[0])]

        # 2. If nothing was explicitly selected, but we clicked on a specific file in the menu
        if not selected_paths and clicked_path and not os.path.isdir(clicked_path):
            selected_paths = [clicked_path]

        # 3. If STILL nothing, show the info box and abort
        if not selected_paths:
            messagebox.showinfo("Info", "No items selected to tag.")
            return

        plugin_name = self.get_plugin_name_for_engine()
        plugin = self.plugin_manager.get_plugin(plugin_name)
        if not plugin:
            messagebox.showerror("Error", f"Plugin '{plugin_name}' not found.")
            return

        def batch_worker():
            # --- UI UPDATE: Standard prefix ---
            self.after(0, lambda: self.status_bar.set_action_message("Processing selected files..."))
            runtime_blocked = False

            for idx, file_path in enumerate(selected_paths, start=1):
                if getattr(self, "stop_requested", False):
                    logging.info("STOP requested — exiting batch autotag")
                    # --- UI UPDATE: Abort message ---
                    self.after(0, lambda: self.status_bar.set_action_message("Tagging aborted."))
                    break

                # --- UI UPDATE: Concise progress message ---
                self.after(0, lambda i=idx, t=len(selected_paths): self.status_bar.set_action_message(f"Processing selected: {i}/{t}"))
                
                ext = os.path.splitext(file_path)[1].lower()
                
                try:
                    if ext in VIDEO_FORMATS:
                        # CRITICAL: Call video function synchronously (run_in_thread=False)
                        video_err = self.auto_tag_video_with_plugin(file_path, run_in_thread=False)
                        if video_err == "gpu_pack_missing":
                            runtime_blocked = True
                            break

                    elif ext in IMAGE_FORMATS:
                        err = self.tag_single_image(file_path, plugin, update_ui=True)
                        if err == "gpu_pack_missing":
                            runtime_blocked = True
                            break
                    else:
                        logging.warning(f"File type {ext} not supported: {file_path}")
                        
                except Exception as e:
                    logging.error(f"[AutoTag] Error processing {file_path}: {e}")

            # Finalize only if not aborted / not blocked by missing GPU pack
            if runtime_blocked:
                self.after(
                    0,
                    lambda: self.status_bar.set_action_message(
                        "Autotag blocked: GPU pack / PyTorch CUDA missing."
                    ),
                )
            elif not getattr(self, "stop_requested", False):
                self.after(0, lambda: self.status_bar.set_action_message("Tagging completely finished!"))
                
            # Clean up UI
            self.after(3000, self.status_bar.clear_action_message)
            self.after(0, self.status_bar.disable_stop)

        def _start() -> None:
            threading.Thread(target=batch_worker, daemon=True).start()

        ensure = getattr(self, "_ensure_autotag_runtime", None)
        if ensure is not None:
            ensure(_start)
        else:
            _start()

    def auto_tag_with_plugin(self, plugin_name):
        # Lazy import tagging engine (only when needed)
        if plugin_name == "generate_tags_ilektra":
            from generate_tags_ilektra import TaggingSettings

        folder = filedialog.askdirectory(title="Select Folder to Auto-Tag")
        if not folder:
            return

        plugin = self.plugin_manager.get_plugin(plugin_name)
        if not plugin:
            messagebox.showerror("Error", f"Plugin '{plugin_name}' not found.")
            return

        ignored_dirs = {"img_metadata", "__pycache__", ".git", "outputs", "metadata", "cache"}

        image_paths = []

        for root, dirs, files in os.walk(folder):
            dirs[:] = [d for d in dirs if d not in ignored_dirs]

            for file in files:
                if file.lower().endswith((".jpg", ".jpeg", ".png")):
                    image_paths.append(os.path.join(root, file))

        if not image_paths:
            messagebox.showinfo("Info", "No images found in folder.")
            return

        def tag_worker():
            logging.info(f"[{plugin_name}] Tagging {len(image_paths)} images...")
            for path in image_paths:
                result = plugin.run(path)
                tags = result.get("tags", [])
                if tags:
                    self.database.update_keywords(path, ", ".join(tags))
                    normalized_path = os.path.normcase(os.path.normpath(path))

                    self.after(0, lambda p=normalized_path: self.refresh_single_thumbnail(p))

                    logging.info("[OK] %s: %s", os.path.basename(path), tags)

            self.after(0, lambda: messagebox.showinfo("Done", f"{plugin_name} tagged {len(image_paths)} images."))

        threading.Thread(target=tag_worker, daemon=True).start()

    
    def update_tree_view(self, source_path, target_path):
        """
        Update the tree view after moving a folder.
        """
        # Find the source node
        source_node = self.find_node_by_path(source_path)
        logging.info(f"DEBUG: Source node for delete = {source_node}, Source path = {source_path}")

        if source_node:
            self.tree.delete(source_node)  # Remove the item from its original location
            logging.info(f"Removed source node: {source_path}")
        else:
            # Node not findable (closed ancestors / stale cache): re-scan the parent so
            # any open ghost row for the moved folder is pruned from disk state.
            parent = os.path.dirname(source_path) if source_path else None
            parent_node = self.find_node_by_path(parent) if parent else None
            if parent_node and parent and os.path.isdir(parent):
                self.process_directory(parent_node, parent)
                logging.info(f"Pruned source parent after miss: {parent}")
            else:
                logging.info(f"WARNING: Source node not found for {source_path}")

        # Refresh the target node
        target_node = self.find_node_by_path(target_path)
        logging.info(f"DEBUG: Target node for refresh = {target_node}, Target path = {target_path}")

        if target_node:
            self.process_directory(target_node, target_path)  # Refresh the target directory
            logging.info(f"Refreshed target node: {target_path}")
        else:
            logging.info(f"WARNING: Target node not found for {target_path}")
        

    
    
    def create_new_folder(self, parent_path=None):
        if not parent_path:
            parent_path = getattr(self, "current_directory", None)
            if not parent_path:
                self.show_error_message(title="Error", message="No parent path available to create the folder.")
                return

        def confirm_create(folder_name):
            if not folder_name.strip():
                self.show_error_message(title="Error", message="Folder name cannot be empty!")
                return False

            new_folder_path = os.path.join(parent_path, folder_name.strip())
            if os.path.exists(new_folder_path):
                self.show_error_message(title="Error", message="Folder already exists!")
                return False

            try:
                os.mkdir(new_folder_path)
                logging.info(f"Created new folder: {new_folder_path}")
                # display_thumbnails → clear_thumbnails wipes selection; restore after reload
                saved_paths = [
                    item[0]
                    for item in (getattr(self, "selected_thumbnails", None) or [])
                    if isinstance(item, (list, tuple)) and item
                ]
                self.update_tree_view(new_folder_path, parent_path)
                if saved_paths:
                    self._pending_select_paths = list(saved_paths)
                self.display_thumbnails(self.current_directory, preserve_scroll=True)
                if saved_paths:
                    self.after(200, lambda: self._try_restore_pending_selection(retries=20))
            except Exception as e:
                self.show_error_message(title="Error", message=f"Could not create folder: {e}")
                return False
            return True

        self.universal_dialog(
            title="Create New Folder",
            message="Enter folder name:",
            confirm_callback=confirm_create,
            input_field=True
        )


     
    def rename_item(self, old_path):
        def confirm_rename(new_name):
            new_name = new_name.strip()
            if not new_name:
                self.show_error_message(title="Error", message="Name cannot be empty.")
                return False
            if not old_path or not os.path.exists(old_path):
                self.show_error_message(
                    title="Rename failed",
                    message=f"The original item no longer exists:\n{old_path}",
                )
                return False
            if new_name == os.path.basename(old_path):
                return True

            new_path = os.path.join(os.path.dirname(old_path), new_name)
            if os.path.exists(new_path):
                self.show_error_message(
                    title="Error",
                    message=f"An item named '{new_name}' already exists.",
                )
                return False

            try:
                # Preview VLC / image viewers keep the file open; os.rename fails with
                # WinError 32 unless handles are dropped first.
                self.release_handles_for_path(old_path)
                os.rename(old_path, new_path)
                logging.info("Renamed: %s -> %s", old_path, new_path)

                try:
                    if os.path.isdir(new_path):
                        self.database.update_folder_path(old_path, new_path)
                    else:
                        self.database.update_folder_path(old_path, new_path)
                except Exception as db_err:
                    logging.warning("Rename: database update failed: %s", db_err)

                self.update_tree_view(old_path, os.path.dirname(new_path))

                # 1. Purge the physical disk cache for the old path
                try:
                    self.delete_thumbnail_cache(old_path)
                except Exception as cache_err:
                    logging.warning(f"Failed to clear disk cache for renamed item: {cache_err}")

                # 2. Update current directory if we are inside it
                if os.path.normcase(self.current_directory) == os.path.normcase(old_path):
                    self.current_directory = new_path

                # 3. Halt preview; avoid full grid rebuild when virtual grid can patch in place.
                self.stop_preview()

                surgical = False
                if getattr(self, "_vg_active", False):
                    try:
                        same_parent = (
                            os.path.normcase(os.path.dirname(old_path))
                            == os.path.normcase(os.path.dirname(new_path))
                        )
                        if same_parent:
                            surgical = bool(self._vg_rename_path(old_path, new_path))
                    except Exception:
                        logging.exception("[Rename] Surgical VGrid rename failed")
                        surgical = False

                if not surgical:
                    if hasattr(self, "thumb_queue") and not self.thumb_queue.empty():
                        self.thumb_queue.queue.clear()
                        self.thumb_queue_running = False
                    # preserve_scroll captures yview before clear inside display_thumbnails.
                    self.display_thumbnails(
                        self.current_directory, force_refresh=False, preserve_scroll=True
                    )
                else:
                    try:
                        sel = getattr(self, "selected_file_path", None)
                        if sel and os.path.normcase(sel) == os.path.normcase(new_path):
                            self.update_panel_info(new_path)
                    except Exception:
                        pass
                    try:
                        if getattr(self, "multi_viewer", None) and self.multi_viewer.winfo_exists():
                            self.multi_viewer.update_video_path(old_path, new_path)
                    except Exception:
                        logging.debug("[Rename] multi_viewer.update_video_path failed", exc_info=True)

            except Exception as e:
                logging.error("Rename failed: %s -> %s: %s", old_path, new_path, e)
                self.show_error_message(title="Rename failed", message=str(e))
                return False
            return True

        self.universal_dialog(
            title="Rename",
            message=f"New name for:\n{os.path.basename(old_path)}",
            confirm_callback=confirm_rename,
            input_field=True,
            default_input=os.path.basename(old_path)
        )


    
    def universal_dialog(
        self,
        title,
        message,
        confirm_callback=None,
        cancel_callback=None,
        third_button=None,
        third_callback=None,
        input_field=False,
        default_input="",
        confirm_text="Confirm",
        cancel_text="Cancel",
        show_cancel=True,
        modal=True,
        checkbox_text=None,
        checkbox_variable=None,
        parent=None,
        headline=None,
        dialog_width=None,
        secondary_cancel=False,
    ):
        """
        Create a universal dialog window for confirmation, error, or input.

        Args:
            title (str): The title of the dialog.
            message (str): The main message or question for the user.
            confirm_callback (function): The function to call when the user confirms (optional).
            cancel_callback (function): The function to call when the user cancels (optional).
            third_button (str): Label for the third button (optional).
            third_callback (function): The function to call when the third button is clicked (optional).
            input_field (bool): Whether the dialog requires an input field (default is False).
            default_input (str): The default value for the input field if enabled.
            modal (bool): Whether to grab all app input while the dialog is open.
            checkbox_text (str): Optional checkbox label below the message.
            checkbox_variable: Optional BooleanVar for the checkbox (created if missing).
            headline (str): Optional bold blue lead line above ``message``.
            dialog_width (int): Optional width override (px).
            secondary_cancel (bool): Style Cancel as muted secondary vs primary blue.
        """
        # Avoid stacking multiple universal dialogs (e.g. repeated DnD warnings).
        existing = getattr(self, "_active_universal_dialog", None)
        if existing is not None:
            try:
                if existing.winfo_exists():
                    existing.lift()
                    existing.focus_force()
                    logging.debug(
                        "universal_dialog: reused open dialog instead of creating '%s'",
                        title,
                    )
                    return
            except tk.TclError:
                self._active_universal_dialog = None

        dialog_window = ctk.CTkToplevel(parent if parent is not None else self)
        self._active_universal_dialog = dialog_window
        dialog_window.title(title)
        # Compact confirm size; wider only when an input field is shown.
        # Message-only: ~30% narrower than old 420; height tuned for breathing room.
        _dw, _dh = (560, 200) if input_field else (294, 130)
        if dialog_width is not None:
            try:
                _dw = max(240, int(dialog_width))
            except (TypeError, ValueError):
                pass
        if checkbox_text:
            _dh = max(_dh, 160)
        if headline:
            _dh = max(_dh, 168)
        line_count = (message or "").count("\n") + 1 + (1 if headline else 0)
        if line_count >= 4 and not input_field:
            _dh = max(_dh, 150 + min(line_count, 8) * 18)
        dialog_window.resizable(False, False)
        # CTkToplevel often inherits the parent's geometry. Pin a compact size
        # before packing so expand=True content cannot lock in a huge window.
        try:
            dialog_window.geometry(f"{_dw}x{_dh}")
        except Exception:
            pass
        _dialog_parent = parent if parent is not None else self
        try:
            dialog_window.transient(_dialog_parent.winfo_toplevel())
        except Exception:
            pass

        # Bring the dialog to the front
        dialog_window.attributes('-topmost', True)
        if modal:
            dialog_window.grab_set()
        # Match app dark chrome (native caption bar stays light otherwise on Windows).
        try:
            dialog_window.after_idle(_apply_windows_immersive_dark_titlebar, dialog_window)
        except Exception:
            pass

        def _clear_active_dialog(event):
            if event.widget is not dialog_window:
                return
            if getattr(self, "_active_universal_dialog", None) is dialog_window:
                self._active_universal_dialog = None

        dialog_window.bind("<Destroy>", _clear_active_dialog, add="+")

        # Buttons first (bottom). Centered pair with ~15px inset from edges.
        btn_row = ctk.CTkFrame(dialog_window, fg_color="transparent")
        btn_row.pack(side="bottom", padx=18, pady=(10, 16))
        btn_inner = ctk.CTkFrame(btn_row, fg_color="transparent")
        btn_inner.pack(anchor="center")

        _side_pad = 22 if (headline or dialog_width) else 16
        content = ctk.CTkFrame(dialog_window, fg_color="transparent")
        content.pack(
            side="top", fill="both", expand=True, padx=_side_pad, pady=(16, 8)
        )

        _msg_wrap = max(220, _dw - 48)
        if input_field:
            _msg_wrap = max(_msg_wrap, 500)

        if headline:
            ctk.CTkLabel(
                content,
                text=str(headline),
                wraplength=_msg_wrap,
                anchor="center",
                justify="center",
                font=ctk.CTkFont(size=13, weight="bold"),
                text_color=("#3a9ef0", "#3a9ef0"),
            ).pack(fill="x", pady=(0, 10))

        if input_field:
            label = ctk.CTkLabel(
                content, text=message, wraplength=_msg_wrap, anchor="w", justify="left"
            )
            label.pack(fill="x", anchor="w")
        else:
            # Confirm / info dialogs: centered message (no expand — keeps dialog short).
            label = ctk.CTkLabel(
                content,
                text=message,
                wraplength=_msg_wrap,
                anchor="center",
                justify="center",
            )
            label.pack(expand=True)

        # Add input field if required
        input_var = ctk.StringVar(value=default_input) if input_field else None
        if input_field:
            input_entry = ctk.CTkEntry(content, textvariable=input_var, height=32)
            # fill="x" only — expand=True vertically inflates the dialog on HiDPI/4K.
            input_entry.pack(fill="x", pady=(8, 0))

        if checkbox_text:
            if checkbox_variable is None:
                checkbox_variable = ctk.BooleanVar(value=True)
            ctk.CTkCheckBox(
                content,
                text=checkbox_text,
                variable=checkbox_variable,
            ).pack(anchor="w", pady=(10, 0))

        # Confirm button
        confirm_in_progress = False

        def on_confirm():
            nonlocal confirm_in_progress
            if confirm_in_progress:
                return "break"
            confirm_in_progress = True
            result = True
            if confirm_callback:
                if input_field:
                    result = confirm_callback(input_var.get())  # Pass the input value
                else:
                    result = confirm_callback()
            # False = validation failed; keep dialog open so the user can fix input.
            if result is False:
                confirm_in_progress = False
                return "break"
            if dialog_window.winfo_exists():
                dialog_window.destroy()
            return "break"

        btn_confirm = None
        if confirm_callback is not None:
            btn_confirm = ctk.CTkButton(
                btn_inner, text=confirm_text, width=108, height=32, command=on_confirm
            )
            btn_confirm.pack(side="left", padx=6)

        # Third button
        if third_button and third_callback:
            def on_third():
                third_callback()
                dialog_window.destroy()

            btn_third = ctk.CTkButton(
                btn_inner, text=third_button, width=108, height=32, command=on_third
            )
            btn_third.pack(side="left", padx=6)

        # Cancel button
        btn_cancel = None
        _cancel_kw = {"width": 108, "height": 32}
        if secondary_cancel:
            _cancel_kw.update(
                fg_color=("#3a3a3a", "#3a3a3a"),
                hover_color=("#4a4a4a", "#4a4a4a"),
                text_color=("#e8e8e8", "#e8e8e8"),
                border_width=1,
                border_color=("#555555", "#555555"),
            )
        if show_cancel:
            if cancel_callback:
                def on_cancel():
                    cancel_callback()
                    if dialog_window.winfo_exists():
                        dialog_window.destroy()
                btn_cancel = ctk.CTkButton(
                    btn_inner, text=cancel_text, command=on_cancel, **_cancel_kw
                )
                btn_cancel.pack(side="left", padx=6)
            else:
                btn_cancel = ctk.CTkButton(
                    btn_inner,
                    text=cancel_text,
                    command=lambda: dialog_window.winfo_exists() and dialog_window.destroy(),
                    **_cancel_kw,
                )
                btn_cancel.pack(side="left", padx=6)

        # Input prompts stay compact (Favorites/Rename). Message-only dialogs
        # stay near the pinned size — do not let reqheight balloon to 420+.
        try:
            dialog_window.update_idletasks()
            req_h = int(dialog_window.winfo_reqheight())
            req_w = int(dialog_window.winfo_reqwidth())
            if input_field:
                max_w = 620
                max_h = max(_dh + 20, min(420, int(dialog_window.winfo_screenheight()) - 120))
                w = max(_dw, min(max(req_w, _dw), max_w))
                h = max(_dh, min(req_h + 8, max_h))
            else:
                max_w = max(340, _dw + 24)
                # Short confirms stay tight; multi-line (delete / batch jobs) can grow a bit.
                max_h = min(320, max(_dh, 130 + max(0, line_count - 1) * 26))
                w = max(_dw, min(max(req_w, _dw), max_w))
                h = max(_dh, min(req_h + 8, max_h))
            if parent is not None:
                try:
                    px = parent.winfo_rootx() + max(0, (parent.winfo_width() - w) // 2)
                    py = parent.winfo_rooty() + max(0, (parent.winfo_height() - h) // 2)
                    dialog_window.geometry(f"{w}x{h}+{px}+{py}")
                except Exception:
                    self._center_toplevel_window(dialog_window, w, h)
            else:
                self._center_toplevel_window(dialog_window, w, h)
        except Exception:
            self._center_toplevel_window(dialog_window, _dw, _dh)

        # Keyboard shortcuts for all universal dialogs:
        # Enter = confirm, Escape = cancel
        def _confirm_from_key(_event=None):
            if btn_confirm is not None:
                return on_confirm()
            return "break"

        dialog_window.bind("<Return>", _confirm_from_key)
        dialog_window.bind("<KP_Enter>", _confirm_from_key)
        if input_field:
            input_entry.bind("<Return>", _confirm_from_key)
            input_entry.bind("<KP_Enter>", _confirm_from_key)
        if btn_cancel is not None:
            def _cancel_from_key(_event=None):
                btn_cancel.invoke()
                return "break"

            dialog_window.bind("<Escape>", _cancel_from_key)

        # Input dialogs: robust focus on Windows / CustomTkinter (parent can steal focus early).
        if input_field:
            def _safe_focus_input():
                try:
                    if not dialog_window.winfo_exists():
                        return
                    if not input_entry.winfo_exists():
                        return
                    dialog_window.lift()
                    dialog_window.focus_force()
                    try:
                        dialog_window.update_idletasks()
                    except tk.TclError:
                        pass
                    input_entry.focus_set()
                    input_entry.select_range(0, "end")
                    input_entry.icursor("end")
                except tk.TclError:
                    pass

            dialog_window.after(100, _safe_focus_input)

    def prepare_file_deletion_release_handles(self, file_path: str) -> None:
        """
        Before os.remove on Windows: stop preview/main VLC if needed, wait for timeline
        ffmpeg worker, drop duration + in-memory thumbnail cache entries for this path.
        """
        def _n(p):
            try:
                return os.path.normcase(os.path.normpath(os.path.abspath(p)))
            except Exception:
                return os.path.normcase(os.path.normpath(p))

        target = _n(file_path)
        is_video = isinstance(file_path, str) and file_path.lower().endswith(VIDEO_FORMATS)

        # Block deferred thumb/preview work from starting VLC while we tear down handles.
        for attr in ("_preview_timer", "_click_timer"):
            job = getattr(self, attr, None)
            if job is not None:
                try:
                    self.after_cancel(job)
                except (tk.TclError, ValueError):
                    pass
                setattr(self, attr, None)

        ip = getattr(self, "info_panel", None)
        if ip and is_video:
            try:
                # Always stop embedded preview VLC for video deletes — path checks miss races
                # (pending thread, stale video_path) and stop_video() does not release Media.
                ip.stop_video_preview()
            except Exception as e:
                logging.debug("[Delete] preview release: %s", e)
            if os.name == "nt":
                time.sleep(0.35)

        cv = getattr(self, "current_video_window", None)
        if cv and getattr(cv, "video_path", None) and _n(cv.video_path) == target:
            try:
                cv.cleanup()
            except Exception:
                pass
            self.current_video_window = None

        tw = getattr(self, "timeline_widget", None)
        tw_useful = (
            getattr(self, "ShowTWidget", False)
            and tw is not None
            and getattr(tw, "winfo_exists", lambda: False)()
        )
        try:
            tw_visible = tw_useful and tw.winfo_viewable()
        except tk.TclError:
            tw_visible = False
        if (
            tw_visible
            and getattr(tw, "video_path", None)
            and _n(getattr(tw, "video_path", "")) == target
        ):
            if hasattr(tw, "cancel_thumbnail_generation"):
                tw.cancel_thumbnail_generation()
            wt = getattr(tw, "worker_thread", None)
            if wt is not None and wt.is_alive():
                wt.join(timeout=4.0)

        # Virtual grid: async file/folder thumbnail workers may keep the file open (FFmpeg/OpenCV).
        def _vgrid_pending_blocks_delete() -> bool:
            if not getattr(self, "_vg_active", False):
                return False
            pending = getattr(self, "_vg_pending_gen", None)
            if not pending:
                return False
            try:
                abs_file = os.path.normcase(os.path.normpath(os.path.abspath(file_path)))
            except Exception:
                abs_file = target
            for p in list(pending):
                pn = _n(p)
                if pn == target:
                    return True
                try:
                    if os.path.isdir(p):
                        ap = os.path.normcase(os.path.normpath(os.path.abspath(p)))
                        common = os.path.normcase(
                            os.path.normpath(os.path.commonpath([ap, abs_file]))
                        )
                        if common == ap:
                            return True
                except (ValueError, OSError):
                    continue
            return False

        if _vgrid_pending_blocks_delete():
            deadline = time.time() + 22.0
            while _vgrid_pending_blocks_delete() and time.time() < deadline:
                time.sleep(0.05)

        try:
            discard_duration_cache_entry(file_path)
        except Exception:
            pass

        if getattr(self, "thumbnail_cache", None) is not None:
            try:
                self.thumbnail_cache.discard_path(file_path)
            except Exception:
                pass

        gc.collect()

        iv = getattr(self, "current_image_window", None)
        if iv and getattr(iv, "image_path", None) and _n(iv.image_path) == target:
            release = getattr(iv, "release_image_file_handles", None)
            if callable(release):
                try:
                    release(file_path)
                except Exception as e:
                    logging.debug("[Delete] image viewer handle release: %s", e)


    def release_handles_for_path(self, path: str) -> None:
        """
        Release VLC / viewer file handles before rename, move or delete of a file *or folder*.

        Windows refuses os.rename / SHFileOperation / rmtree while a preview VLC Media or an
        image viewer still holds a file open. Files reuse prepare_file_deletion_release_handles;
        directories need a prefix check because the open file may be any descendant.
        """
        if not path:
            return
        if not os.path.isdir(path):
            self.prepare_file_deletion_release_handles(path)
            return

        def _n(p):
            try:
                return os.path.normcase(os.path.normpath(os.path.abspath(p)))
            except Exception:
                return os.path.normcase(os.path.normpath(p))

        root = _n(path)

        def _is_under(p) -> bool:
            if not p:
                return False
            pn = _n(p)
            return pn == root or pn.startswith(root + os.sep)

        try:
            self.stop_preview()
        except Exception as e:
            logging.debug("[Release] stop_preview failed: %s", e)

        cv = getattr(self, "current_video_window", None)
        if cv and _is_under(getattr(cv, "video_path", None)):
            try:
                cv.cleanup()
            except Exception:
                pass
            self.current_video_window = None

        iv = getattr(self, "current_image_window", None)
        if iv and _is_under(getattr(iv, "image_path", None)):
            closer = getattr(iv, "_do_close", None)
            try:
                if callable(closer):
                    closer()
                else:
                    iv.release_image_file_handles(iv.image_path)
            except Exception as e:
                logging.debug("[Release] image viewer close failed: %s", e)
            self.current_image_window = None

        if os.name == "nt":
            # Same release window as the single-file path: let libVLC close its handles.
            time.sleep(0.35)
        gc.collect()

    def confirm_delete_item(self, item_ids=None, paths=None, from_image_viewer=None):
        """
        Confirm and delete files/folders; refresh grid, tree, DB, and folder watcher.
        """
        if not paths:
            logging.debug("[Delete] No paths passed.")
            return

        paths = [p for p in paths if p and os.path.exists(p)]
        if not paths:
            logging.info("[Delete] All paths invalid or already gone.")
            return
        # If both a folder and one of its children are selected, deleting the
        # folder already covers the child; keep the batch free of stale follow-ups.
        normalized_pairs = []
        for path in paths:
            try:
                norm = os.path.normcase(os.path.abspath(os.path.normpath(path)))
            except Exception:
                norm = os.path.normcase(os.path.normpath(path))
            normalized_pairs.append((path, norm))

        roots = []
        root_paths = []
        seen_roots = set()
        for path, norm in sorted(normalized_pairs, key=lambda item: (item[1].count(os.sep), item[1])):
            if norm in seen_roots:
                continue
            if any(norm == root or norm.startswith(root + os.sep) for root in roots):
                continue
            roots.append(norm)
            root_paths.append(path)
            seen_roots.add(norm)
        if len(root_paths) != len(paths):
            paths = root_paths

        logging.info("[Delete] Paths to delete: %s", paths)

        image_viewer = from_image_viewer
        viewer_deleted_path = paths[0] if image_viewer is not None and len(paths) == 1 else None
        dialog_parent = None
        if image_viewer is not None:
            get_parent = getattr(image_viewer, "get_delete_dialog_parent", None)
            if callable(get_parent):
                try:
                    dialog_parent = get_parent()
                except Exception:
                    dialog_parent = None

        def _clear_viewer_delete_pending():
            if image_viewer is not None:
                image_viewer._pending_after_delete = None

        def _norm_sel_path(p):
            try:
                return os.path.normcase(os.path.normpath(os.path.abspath(p)))
            except Exception:
                return os.path.normcase(os.path.normpath(p))

        def _prune_selection_after_paths_removed(removed_paths):
            dead = {_norm_sel_path(p) for p in removed_paths}
            if not dead:
                return
            st = getattr(self, "selected_thumbnails", None) or []
            self.selected_thumbnails = [
                t
                for t in st
                if isinstance(t, (list, tuple))
                and len(t) > 0
                and _norm_sel_path(str(t[0])) not in dead
            ]
            sfp = getattr(self, "selected_file_path", None)
            if sfp and _norm_sel_path(sfp) in dead:
                self.selected_file_path = None

        def _prune_selection_after_dir_removed(dir_path):
            nd = _norm_sel_path(dir_path)
            pref = nd + os.sep
            st = getattr(self, "selected_thumbnails", None) or []
            self.selected_thumbnails = [
                t
                for t in st
                if isinstance(t, (list, tuple))
                and len(t) > 0
                and _norm_sel_path(str(t[0])) != nd
                and not _norm_sel_path(str(t[0])).startswith(pref)
            ]
            sfp = getattr(self, "selected_file_path", None)
            if sfp:
                ns = _norm_sel_path(sfp)
                if ns == nd or ns.startswith(pref):
                    self.selected_file_path = None

        def _folder_has_entries(path: str) -> bool | None:
            try:
                with os.scandir(path) as entries:
                    return next(entries, None) is not None
            except OSError as e:
                logging.warning("[Delete] Could not inspect folder contents for %s: %s", path, e)
                return None

        def _summarize_folder_tree(path: str, *, max_files: int = 50_000) -> dict | None:
            """Count images / videos / other files (+ subfolders) under ``path``.

            Caps at ``max_files`` so huge trees don't stall the delete confirm.
            """
            images = videos = others = 0
            subdirs = 0
            truncated = False
            try:
                for _root, dirnames, filenames in os.walk(path):
                    subdirs += len(dirnames)
                    for name in filenames:
                        if images + videos + others >= max_files:
                            truncated = True
                            break
                        low = name.lower()
                        if low.endswith(IMAGE_FORMATS):
                            images += 1
                        elif low.endswith(VIDEO_FORMATS):
                            videos += 1
                        else:
                            others += 1
                    if truncated:
                        break
            except OSError as e:
                logging.warning("[Delete] Could not scan folder tree for %s: %s", path, e)
                return None
            return {
                "images": images,
                "videos": videos,
                "others": others,
                "subdirs": subdirs,
                "truncated": truncated,
            }

        def _format_content_summary(stats: dict) -> str:
            parts = []
            if stats.get("images"):
                parts.append(f"{stats['images']} image(s)")
            if stats.get("videos"):
                parts.append(f"{stats['videos']} video(s)")
            if stats.get("others"):
                parts.append(f"{stats['others']} other file(s)")
            if stats.get("subdirs"):
                parts.append(f"{stats['subdirs']} subfolder(s)")
            if not parts:
                return "empty or only empty subfolders"
            text = ", ".join(parts)
            if stats.get("truncated"):
                text += " (count stopped early — folder may contain more)"
            return text

        non_empty_dirs = []
        unknown_dirs = []
        folder_stats: dict[str, dict] = {}
        for path in paths:
            if not os.path.isdir(path):
                continue
            has_entries = _folder_has_entries(path)
            if has_entries is True:
                non_empty_dirs.append(path)
                summary = _summarize_folder_tree(path)
                if summary is not None:
                    folder_stats[path] = summary
            elif has_entries is None:
                unknown_dirs.append(path)

        def _format_path_names(sample_paths):
            if len(sample_paths) <= 4:
                return "\n".join(f"  {os.path.basename(p) or p}" for p in sample_paths)
            names = "\n".join(f"  {os.path.basename(p) or p}" for p in sample_paths[:4])
            return names + f"\n  … and {len(sample_paths) - 4} more"

        n = len(paths)
        if n == 1:
            detail = os.path.basename(paths[0])
        elif n <= 5:
            detail = "\n".join(f"  {os.path.basename(p)}" for p in paths)
        else:
            detail = "\n".join(f"  {os.path.basename(p)}" for p in paths[:4])
            detail += f"\n  … and {n - 4} more"

        warnings = []
        if non_empty_dirs:
            # Aggregate media counts across all non-empty selected folders.
            tot_img = tot_vid = tot_other = tot_sub = 0
            any_truncated = False
            for p in non_empty_dirs:
                st = folder_stats.get(p)
                if not st:
                    continue
                tot_img += st["images"]
                tot_vid += st["videos"]
                tot_other += st["others"]
                tot_sub += st["subdirs"]
                any_truncated = any_truncated or st.get("truncated", False)
            agg = {
                "images": tot_img,
                "videos": tot_vid,
                "others": tot_other,
                "subdirs": tot_sub,
                "truncated": any_truncated,
            }
            content_line = _format_content_summary(agg)

            listed_already = (
                len(non_empty_dirs) == n
                and all(os.path.isdir(p) for p in paths)
            )
            if listed_already and len(non_empty_dirs) == 1:
                warnings.append(
                    "Warning: this folder is not empty.\n"
                    f"Contents that will also be deleted: {content_line}."
                )
            elif listed_already:
                warnings.append(
                    f"Warning: {len(non_empty_dirs)} selected folder(s) are not empty.\n"
                    f"Contents that will also be deleted: {content_line}."
                )
            else:
                warnings.append(
                    f"Warning: {len(non_empty_dirs)} selected folder(s) are not empty.\n"
                    "Their contents will be deleted too:\n"
                    f"{_format_path_names(non_empty_dirs)}\n"
                    f"Contents: {content_line}."
                )
        if unknown_dirs:
            warnings.append(
                f"Warning: {len(unknown_dirs)} selected folder(s) could not be inspected.\n"
                "They may contain files or subfolders:\n"
                f"{_format_path_names(unknown_dirs)}"
            )

        message = f"Delete {n} item(s)?\n\n{detail}"
        if warnings:
            message += "\n\n" + "\n\n".join(warnings)

        def purge_cache_for_deleted_path(path: str, was_dir: bool | None = None):
            """Best-effort: remove disk and memory cache for a deleted path.

            ``was_dir`` should be captured before the source is removed. If omitted,
            fall back to the mirrored cache tree (``cache_path``).
            """
            try:
                cache_root = self.thumbnail_cache_path
                abs_path = os.path.abspath(path)
                rel = abs_path.replace(":", "")
                cache_path = os.path.join(cache_root, rel)

                treat_as_dir = was_dir if was_dir is not None else os.path.isdir(cache_path)
                if treat_as_dir:
                    if os.path.isdir(cache_path):
                        shutil.rmtree(cache_path, ignore_errors=True)
                else:
                    cache_dir = os.path.dirname(cache_path)
                    cache_base = os.path.basename(cache_path)
                    if os.path.isdir(cache_dir):
                        for fn in os.listdir(cache_dir):
                            if fn.startswith(cache_base):
                                try:
                                    os.remove(os.path.join(cache_dir, fn))
                                except Exception:
                                    pass

                try:
                    if getattr(self, "thumbnail_cache", None) is not None:
                        self.thumbnail_cache.discard_path(path)
                except Exception:
                    pass

                # DB cache status flag
                try:
                    self.database.update_cache_status(path, False)
                except Exception:
                    pass
            except Exception as e:
                logging.warning(f"[Delete] Cache purge failed for {path}: {e}")

        def delete_items():
            self.suspend_directory_watcher()
            delay_ms = 100
            if any(
                isinstance(p, str) and p.lower().endswith(VIDEO_FORMATS)
                for p in paths
            ):
                delay_ms = 550
            self.after(delay_ms, perform_deletion)

        def _windows_schedule_delete_on_reboot(path: str) -> bool:
            """Last resort: file still locked by OS/AV — remove at next boot."""
            if os.name != "nt":
                return False
            try:
                import ctypes
                MOVEFILE_DELAY_UNTIL_REBOOT = 4
                p = os.path.normpath(path)
                return bool(ctypes.windll.kernel32.MoveFileExW(p, None, MOVEFILE_DELAY_UNTIL_REBOOT))
            except Exception:
                return False

        def _unlink_file_with_retry(path: str, *, is_video: bool = False):
            """Return None if removed now, 'reboot' if queued for next Windows start."""
            if os.name == "nt" and os.path.isfile(path):
                try:
                    import stat
                    os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
                except OSError:
                    pass
            last_err = None
            attempts = 28 if is_video else 12
            delay = 0.2 if is_video else 0.12
            for attempt in range(attempts):
                try:
                    os.remove(path)
                    return None
                except PermissionError as e:
                    last_err = e
                except OSError as e:
                    last_err = e
                    w = getattr(e, "winerror", None)
                    if w not in (32, 5) and e.errno not in (13, 11):
                        raise
                gc.collect()
                if attempt + 1 < attempts:
                    time.sleep(delay)
            if last_err:
                if os.name == "nt" and _windows_schedule_delete_on_reboot(path):
                    logging.warning(
                        "[Delete] File locked; scheduled removal at next Windows restart: %s", path
                    )
                    return "reboot"
                raise last_err
            return None

        def _delete_via_recycle_bin(path: str):
            """Send path to OS recycle bin/trash."""
            if send2trash is None:
                raise RuntimeError("send2trash is not installed")
            send2trash(path)

        def _delete_path(path: str):
            """
            Delete a path using app preference:
            - delete_to_trash=True: send to Recycle Bin
            - delete_to_trash=False: permanent delete (current behavior)
            """
            use_trash = bool(getattr(self, "delete_to_trash", True))
            # Handles must be released before *either* path: the Recycle Bin move fails
            # with WinError 32 on a locked file just like a permanent delete does.
            self.release_handles_for_path(path)
            gc.collect()

            if use_trash:
                # Data safety: the user asked for the Recycle Bin, so never silently turn a
                # failed send2trash into a permanent delete. Retry briefly for transient
                # locks, then surface the error to the caller.
                attempts = 4
                for attempt in range(attempts):
                    try:
                        _delete_via_recycle_bin(path)
                        return None
                    except Exception as e:
                        w = getattr(e, "winerror", None)
                        locked = isinstance(e, PermissionError) or w in (32, 5)
                        if locked and attempt + 1 < attempts:
                            logging.warning(
                                "[Delete] Recycle Bin move locked (attempt %d/%d) for %s: %s",
                                attempt + 1, attempts, path, e,
                            )
                            self.release_handles_for_path(path)
                            gc.collect()
                            time.sleep(0.4)
                            continue
                        logging.error(
                            "[Delete] Recycle Bin failed for %s (no permanent fallback): %s",
                            path, e,
                        )
                        raise

            if os.path.isdir(path):
                shutil.rmtree(path)
                return None

            return _unlink_file_with_retry(
                path, is_video=path.lower().endswith(VIDEO_FORMATS)
            )

        def perform_deletion():
            errors = []
            reboot_queued = []
            deleted_ok = []
            current_dir_deleted = False
            parent_of_deleted = None

            # Deleting a tree node moves Treeview selection (often to the next sibling folder).
            # <<TreeviewSelect>> then debounces display_thumbnails() and overrides our refresh
            # of the current folder — suppress navigation until deletes finish.
            if getattr(self, "_debounce_job", None) is not None:
                try:
                    self.after_cancel(self._debounce_job)
                except (tk.TclError, ValueError):
                    pass
                self._debounce_job = None

            self._suppress_tree_select_navigation = True
            try:
                for path in paths:
                    try:
                        if self.current_directory and \
                           Path(self.current_directory).resolve() == Path(path).resolve():
                            current_dir_deleted = True
                            parent_of_deleted = str(Path(path).parent.resolve())

                        was_dir = os.path.isdir(path)
                        how = _delete_path(path)
                        if how == "reboot":
                            reboot_queued.append(path)
                            logging.info("[Delete] Removal deferred until restart: %s", path)
                        else:
                            logging.info("[Delete] Deleted: %s", path)
                            deleted_ok.append(path)
                        if was_dir:
                            _prune_selection_after_dir_removed(path)

                        purge_cache_for_deleted_path(path, was_dir=was_dir)
                        self._invalidate_folder_preview_caches(path)

                        node_id = self.find_node_by_path(path)
                        if node_id:
                            self.tree.delete(node_id)

                        try:
                            self.database.remove_entry(path)
                        except Exception:
                            pass

                        _prune_selection_after_paths_removed([path])

                    except Exception as e:
                        errors.append(path)
                        logging.error("[Delete] Failed to delete %s: %s", path, e)
            finally:
                self._suppress_tree_select_navigation = False

            if current_dir_deleted:
                dest = parent_of_deleted if parent_of_deleted and os.path.isdir(parent_of_deleted) \
                       else self.default_directory
                self.current_directory = dest
                self.display_thumbnails(dest, force_refresh=False)
                self.add_to_recent_directories(dest)
                parent_node = self.find_node_by_path(dest)
                if parent_node:
                    self.process_directory(parent_node, dest)
            else:
                if self.current_directory and os.path.isdir(self.current_directory):
                    # Prefer in-place VGrid remove: full display_thumbnails clears all
                    # slots and rebuilds (seconds on large folders → blank thumbs).
                    surgical = False
                    if deleted_ok and getattr(self, "multi_viewer", None) and self.multi_viewer.winfo_exists():
                        try:
                            self.multi_viewer.remove_videos(deleted_ok)
                        except Exception:
                            logging.debug("[Delete] multi_viewer.remove_videos failed", exc_info=True)
                    if deleted_ok and getattr(self, "_vg_active", False):
                        try:
                            surgical = bool(self._vg_remove_paths(deleted_ok))
                        except Exception:
                            logging.exception("[Delete] Surgical VGrid remove failed")
                            surgical = False
                    if not surgical:
                        self.display_thumbnails(
                            self.current_directory,
                            force_refresh=False,
                            preserve_scroll=True,
                        )
                    self.refresh_folder_icons_subtree(self.current_directory)
                    self.after_idle(self.select_current_folder_in_tree)

            if self.current_directory and os.path.isdir(self.current_directory):
                self.resume_directory_watcher(restart=True)
            else:
                self._watchdog_suspended = False
                self.stop_directory_watcher()

            if errors:
                names = "\n".join(os.path.basename(p) for p in errors[:5])
                self.show_error_message(
                    title="Delete failed",
                    message=f"Could not delete:\n{names}",
                )
            elif reboot_queued:
                names = "\n".join(os.path.basename(p) for p in reboot_queued[:5])
                messagebox.showinfo(
                    "Delete queued for restart",
                    "These files are still locked by Windows or another program. "
                    "They were scheduled for removal at the next PC restart:\n\n" + names,
                )

            if image_viewer is not None and viewer_deleted_path:
                deleted_norm = _norm_sel_path(viewer_deleted_path)
                if any(_norm_sel_path(p) == deleted_norm for p in deleted_ok):
                    apply = getattr(image_viewer, "apply_after_delete", None)
                    if callable(apply):
                        try:
                            apply()
                        except Exception:
                            logging.exception("[Delete] apply_after_delete failed")

        self.universal_dialog(
            title="Confirm delete",
            message=message,
            confirm_callback=delete_items,
            cancel_callback=_clear_viewer_delete_pending if image_viewer is not None else None,
            parent=dialog_parent,
        )



    def print_widget_info(self, event):
        widget = event.widget
        logging.info(f"Widget: {widget}, Type: {type(widget)}, ID: {widget.winfo_id()}")

        
    def _is_child_of(self, widget, parent):
        """Return True if widget is parent or child of given parent frame."""
        while widget:
            if widget == parent:
                return True
            widget = widget.master
        return False
        

        
    def _on_mouse_wheel(self, event):
        """
        Scrolls the thumbnail canvas only when the cursor is over
        the right panel (canvas or its child widgets).
        """
        if getattr(self, '_vg_active', False):
            widget_under_cursor = self.winfo_containing(event.x_root, event.y_root)
            if widget_under_cursor and (
                widget_under_cursor == self.canvas
                or self._is_child_of(widget_under_cursor, self.canvas)
            ):
                self._vg_on_mousewheel(event)
            return

        widget_under_cursor = self.winfo_containing(event.x_root, event.y_root)
        if widget_under_cursor and (
            widget_under_cursor == self.canvas or
            self._is_child_of(widget_under_cursor, self.scrollable_frame)
        ):
            self.canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

    def _on_shift_mouse_wheel(self, event):
        """
        Horizontal scroll (Shift + wheel) with the same panel detection.
        """
        widget_under_cursor = self.winfo_containing(event.x_root, event.y_root)
        if widget_under_cursor and (
            widget_under_cursor == self.canvas or
            self._is_child_of(widget_under_cursor, self.scrollable_frame)
        ):
            self.canvas.xview_scroll(int(-1 * (event.delta / 120)), "units")

    def _update_status(self):
        """
        Continuously updates the status bar information in a separate thread.
        This function also cleans up the list of selected thumbnails by removing
        entries for files that no longer exist.
        """
        while True:
            try:
                # --- Defensive cleanup of selected_thumbnails ---
                cleaned_thumbnails = []
                for thumb in self.selected_thumbnails:
                    # We must validate the data structure BEFORE trying to access it.
                    # We expect 'thumb' to be a list or tuple with at least one element (the path).
                    
                    # Check 1: Is 'thumb' a list or tuple?
                    if isinstance(thumb, (list, tuple)):
                        
                        # Check 2: Is it non-empty?
                        if len(thumb) > 0:
                            
                            # Check 3: Does the file path (thumb[0]) actually exist?
                            # We cast to str() just in case it's not a string, os.path.exists is flexible.
                            if os.path.exists(str(thumb[0])):
                                cleaned_thumbnails.append(thumb)
                                
                        # else: thumb is an empty list/tuple, e.g., [], so we drop it.
                    # else: thumb is not a list/tuple (e.g., it's a dict or None), so we drop it.
                    # This check securely filters out the bad data that caused the KeyError.
                
                self.selected_thumbnails = cleaned_thumbnails
                # --- End of cleanup ---

                # calculate folder, file counts, and sizes
                folder_count, file_count, total_size = self.status_bar.count_folders_and_files(self.current_directory)
                # This count_selected_files_and_size might also fail if it expects 3-tuples
                # but the cleanup above doesn't enforce the length of 3.
                selected_count, selected_size = self.status_bar.count_selected_files_and_size(self.selected_thumbnails)

                # update the queue with refreshed status
                self.status_queue.put((folder_count, file_count, total_size, selected_count, selected_size))
            
            except Exception as e:
                # Log any other unexpected error in this thread to prevent a silent crash
                logging.exception("Error in _update_status thread: %s", e)

            time.sleep(1)  # adjust the sleep interval if needed



    def check_status_queue(self):
        """Drain status_queue on the UI thread. Exactly one after() loop may run."""
        try:
            while not self.status_queue.empty():
                folder_count, file_count, total_size, selected_count, selected_size = self.status_queue.get_nowait()
                self.status_bar.update_status(folder_count, file_count, total_size, selected_count, selected_size)
        except queue.Empty:
            pass
        # Single polling chain — never stack another via update_status_bar()/selection.
        self._status_queue_after_id = self.after(100, self.check_status_queue)

    def update_status_bar(self):
        """Refresh status bar from queue without starting extra after() loops.

        Historically this called check_status_queue() which always scheduled a new
        after(100) poll. Every thumb click / folder render stacked another 10 Hz
        callback chain until the UI event loop froze (last log: on_thumb_click only).
        """
        try:
            while not self.status_queue.empty():
                folder_count, file_count, total_size, selected_count, selected_size = (
                    self.status_queue.get_nowait()
                )
                self.status_bar.update_status(
                    folder_count, file_count, total_size, selected_count, selected_size
                )
        except queue.Empty:
            pass
        if getattr(self, "_status_queue_after_id", None) is None:
            self._status_queue_after_id = self.after(100, self.check_status_queue)

    def delete_thumbnail_cache(self, path):
            """
            Safely deletes the thumbnail cache directory for a given path.
            Handles Windows PermissionErrors by forcing garbage collection and 
            using a robust rmtree handler.
            """
            import gc
            import shutil

            def on_rm_error(func, path, exc_info):
                """Error handler for shutil.rmtree to handle read-only or locked files."""
                import os, stat
                try:
                    os.chmod(path, stat.S_IWRITE)
                    func(path)
                except Exception as e:
                    logging.error(f"[Cache] Could not delete {path}: {e}")

            try:
                # 1. Drop in-memory thumbs for this subtree (keeps other folders warm).
                if hasattr(self, "thumbnail_cache"):
                    self.thumbnail_cache.discard_under_directory(
                        path, self.database.normalize_path
                    )

                # 2. Force Python to release file handles held by PIL or other objects
                gc.collect()

                # 3. Get the exact cache directory path
                cache_dir_path, full_path = get_cache_dir_path(path, self.thumbnail_cache_path)

                if os.path.isdir(full_path):
                    # Using onerror handler to deal with Windows file locks/permissions
                    shutil.rmtree(full_path, onerror=on_rm_error)
                    logging.info(f"Deleted cache directory: {full_path}")
                elif os.path.isfile(path) or not os.path.exists(path):
                    # Single file: thumbs live as basename_WxH.jpg (+ .src) beside full_path
                    cache_base = os.path.basename(full_path)
                    removed_any = False
                    if os.path.isdir(cache_dir_path):
                        for fn in os.listdir(cache_dir_path):
                            if fn.startswith(cache_base):
                                try:
                                    os.remove(os.path.join(cache_dir_path, fn))
                                    removed_any = True
                                except Exception as e:
                                    logging.error(f"[Cache] Could not delete {fn}: {e}")
                    if removed_any:
                        logging.info(f"Deleted cache files for: {path}")
                    else:
                        logging.info(f"Cache files do not exist for: {path}")
                else:
                    logging.info(f"Cache directory does not exist: {full_path}")

                # 4. Cleanup database
                self.remove_database_entries_for_folder(path)
                self.refresh_folder_icons_subtree(path)
                
                logging.info("Thumbnail cache and database entries deleted successfully.")
            except Exception as e:
                logging.error(f"Error during delete_thumbnail_cache for {path}: {e}")


    def remove_database_entries_for_folder(self, folder_path):
        try:
            # One transactional range DELETE instead of an os.walk + per-file remove_entry
            # loop (which is O(n) commits and also misses rows when the folder is already gone).
            self.database.remove_entries_under_folder(folder_path)
        except Exception as e:
            logging.info(f"Error removing database entries for folder {folder_path}: {e}")


    def get_file_path_from_item_id(self, item_id):
        """
        Resolve the file path from a tree item ID, using the hash if available.
        
        Args:
            item_id (str): The ID of the tree item.

        Returns:
            str: The resolved file path, or None if not found.
        """
        if not item_id:
            logging.info("DEBUG: No item_id provided.")
            return None

        item_values = self.tree.item(item_id, 'values')
        if item_values and len(item_values) > 1:  # Assuming the second value is the hash
            path_hash = item_values[1]
            logging.info(f"DEBUG: Retrieved hash for item_id {item_id}: {path_hash}")
            return self.find_path_by_hash(path_hash)  # Resolve the hash back to the path
        elif item_values and len(item_values) > 0:  # Fallback to the first value if no hash
            logging.info(f"DEBUG: Using raw path for item_id {item_id}: {item_values[0]}")
            return item_values[0]
        else:
            logging.info(f"DEBUG: item_id {item_id} has invalid or missing 'values': {item_values}")
            return None


    # Update the context menu to use the unified function
    def show_tree_context_menu(self, event, item_id=None):
        """
        Show the context menu for tree items.
        Allows operations like rename, delete, and others on tree items.
        
        Args:
            event: The triggered event for the context menu.
            item_id: The tree item ID (optional; used for folder-specific operations).
        """
        # Determine the file/folder path from the tree
        # file_path = self.tree.item(item_id, 'values')[0] if item_id else None
        file_path = self.get_file_path_from_item_id(item_id)

     # Debug the resolved file path
        logging.info(f"DEBUG: Resolved file_path for context menu: {file_path}")

        if not file_path:
            logging.info("DEBUG: No valid file path resolved for the context menu.")
            return

        menu = tk.Menu(self, tearoff=0)
        _hk = getattr(self, "hotkeys_map", None) or DEFAULT_HOTKEYS

        if isinstance(file_path, str) and file_path.startswith("virtual_library://"):
            vl_name = file_path.split("://", 1)[1].strip()
            if vl_name:
                # Defer native Save As past Tk menu grab release.
                menu.add_command(
                    label="Export File List...",
                    command=lambda name=vl_name: self.after(
                        1, lambda n=name: self.export_file_list(virtual_library_name=n)
                    ),
                )
                menu.add_separator()

        # Add context menu options
        # menu.add_command(label="Add Keywords", command=lambda: self.open_keyword_window(file_path))
        # menu.add_command(label="Remove Keywords", command=lambda: self.open_remove_keyword_window(file_path))
        menu.add_command(
            label="Scan Thumbnails",
            command=lambda: self.scan_subtree(file_path, force_refresh=True),
        )
        
        menu.add_command(label="Refresh Thumbnails", command=lambda: self.refresh_thumbnails_in_subtree(file_path))

        try:
            _wide = bool(self.wide_folders_check_var.get())
        except (tk.TclError, AttributeError):
            _wide = getattr(self, "folder_view_mode", None) and (
                self.folder_view_mode.get() == "Wide"
            )
        menu.add_command(
            label="Refresh Wide Previews",
            command=lambda: self.refresh_folder_wide_thumbnail(file_path),
            state=tk.NORMAL if _wide else tk.DISABLED,
        )
        menu.add_command(
            label="Search folder",
            command=lambda fp=file_path: self.open_search_window(scope_directory=fp),
        )
        menu.add_separator()
        
        # menu.add_command(label="Add to Existing Playlist", command=lambda: self.add_selected_to_playlist())
        # menu.add_command(label="Add to New Playlist", command=lambda: self.add_selected_to_playlist(event, new_playlist=True))
        # menu.add_command(label="Edit Rating", command=lambda: self.edit_rating(file_path))
        menu.add_command(label="Create New Folder", command=lambda: self.create_new_folder(file_path))
        _rn = rename_accelerators_label(_hk)
        _rename_opts = {"label": "Rename", "command": lambda: self.rename_item(file_path)}
        if _rn:
            _rename_opts["accelerator"] = _rn
        menu.add_command(**_rename_opts)

        menu.add_separator()
        _cp = menu_accel(_hk, "files_clipboard_copy")
        _ct = menu_accel(_hk, "files_clipboard_cut")
        action_paths = self.paths_for_file_action_context(file_path, event)
        _copy_opts = {
            "label": "Copy",
            "command": lambda fp=file_path: self.copy_tree_folder_path_to_clipboard(fp),
        }
        if _cp:
            _copy_opts["accelerator"] = _cp
        menu.add_command(**_copy_opts)
        menu.add_command(
            label="Copy full file path",
            command=lambda fp=file_path: self.copy_full_file_path_as_text(fp, from_tree=True),
        )
        _cut_opts = {
            "label": "Cut",
            "command": lambda fp=file_path: self.copy_tree_folder_path_to_clipboard(fp, cut=True),
        }
        if _ct:
            _cut_opts["accelerator"] = _ct
        menu.add_command(**_cut_opts)
        self.add_clipboard_paste_cascade(menu, file_path)

        # Add delete option using the updated `confirm_delete_item` function
        _del = menu_accel(_hk, "delete")
        _del_opts = {
            "label": "Delete",
            "command": lambda paths=action_paths: self.confirm_delete_item(paths=paths),
        }
        if _del:
            _del_opts["accelerator"] = _del
        menu.add_command(**_del_opts)
        

        menu.add_separator()
        menu.add_command(
            label="Remove Thumbnails from Tree...",
            command=lambda: self.remove_thumbnails_in_subtree(file_path),
        )
        menu.add_command(label="Create New Virtual Library", command=self.create_virtual_library)
        # === Optional plugin tagging ===
        if hasattr(self, "plugin_manager") and self.plugin_manager.plugins:
            menu.add_separator()
            menu.add_command(
                label="Auto Tag Folder",
                command=lambda: self.auto_tag_with_plugin_from_folder(file_path)
            )

        

        # Show the context menu at the mouse pointer location
        menu.tk_popup(event.x_root, event.y_root)

    def show_empty_thumbnail_view_context_menu(self, event):
        """Right-click on empty thumbnail area (no item under cursor): minimal menu (Paste)."""
        menu = tk.Menu(self, tearoff=0)
        self.add_clipboard_paste_cascade(menu, getattr(self, "current_directory", None))
        menu.tk_popup(event.x_root, event.y_root)

    def _on_thumbnail_canvas_empty_rmb(self, event):
        """Virtual grid: clicks on bare canvas (not on a slot window) reach here."""
        if not getattr(self, "_vg_active", False):
            return
        self.show_empty_thumbnail_view_context_menu(event)

    def _on_thumb_container_empty_rmb(self, event):
        """Legacy grid: empty space in scrollable / wide / regular frames (not on a thumb widget)."""
        if getattr(self, "_vg_active", False):
            return
        self.show_empty_thumbnail_view_context_menu(event)

    def _has_text_input_focus(self) -> bool:
        """True when Entry/Text/Combo (or Captions/Prompt panel) owns keyboard focus."""
        if self._is_input_focused():
            return True
        focused = self.focus_get()
        if focused is None:
            return False
        cls = focused.winfo_class()
        return cls in (
            "Entry",
            "Text",
            "TEntry",
            "TText",
            "CTkEntry",
            "CTkTextbox",
            "CTkComboBox",
        )

    def _skip_file_clipboard_hotkey(self) -> bool:
        """Skip file/selection hotkeys while typing in Entry/Text/Combo (incl. main window)."""
        return self._has_text_input_focus()

    def _focus_thumb_canvas_on_enter(self, _event=None):
        """Give arrow-key focus to the thumb canvas, but never steal from text editors."""
        if self._has_text_input_focus():
            return
        try:
            self.canvas.focus_set()
        except Exception:
            pass

    def _primary_path_for_file_clipboard(self):
        if self._tree_selection_is_active_scope():
            tree_paths = self.paths_for_tree_context()
            if tree_paths:
                return tree_paths[0]
        primary = getattr(self, "selected_file_path", None)
        if primary and os.path.exists(primary):
            return primary
        raw = getattr(self, "selected_thumbnails", None) or []
        if raw:
            first = raw[0]
            p = first[0] if isinstance(first, tuple) and first else first
            if p and os.path.exists(p):
                return p
        try:
            sel = self.tree.selection()
            if sel:
                p = self.get_file_path_from_item_id(sel[0])
                if p and os.path.exists(p):
                    return p
        except Exception:
            pass
        return None

    def _tree_selection_is_active_scope(self) -> bool:
        """True when the last file-action scope came from the left tree."""
        try:
            tree_ts = float(getattr(self, "_last_tree_rename_scope_ts", 0.0) or 0.0)
            thumb_ts = float(getattr(self, "_last_thumb_rename_scope_ts", 0.0) or 0.0)
            return tree_ts > thumb_ts and bool(self.paths_for_tree_context())
        except Exception:
            return False

    def _path_for_rename_hotkey(self) -> str | None:
        """
        F2/F6 target: prefer tree selection if the user last clicked the tree row (not a thumb);
        otherwise same as clipboard primary (thumb / last file).
        """
        t_tree = float(getattr(self, "_last_tree_rename_scope_ts", 0.0) or 0.0)
        t_thumb = float(getattr(self, "_last_thumb_rename_scope_ts", 0.0) or 0.0)
        if t_tree > t_thumb:
            try:
                sel = self.tree.selection()
                if sel:
                    p = self.get_file_path_from_item_id(sel[0])
                    if p and os.path.exists(p):
                        return p
            except Exception:
                pass
        return self._primary_path_for_file_clipboard()

    def _route_ctrl_f_to_text_find(self) -> bool:
        """If focus is in Captions/Prompt editor (or its find bar), open text find."""
        focused = self.focus_get()
        if focused is None:
            return False
        for attr in ("caption_editor", "prompt_preview"):
            panel = getattr(self, attr, None)
            if panel is None:
                continue
            try:
                w = focused
                while w is not None:
                    if w is panel:
                        open_find = getattr(panel, "open_find", None)
                        if not callable(open_find):
                            return False
                        if attr == "caption_editor":
                            return bool(open_find(replace=False))
                        return bool(open_find())
                    w = getattr(w, "master", None)
            except Exception:
                continue
        return False

    def _hotkey_search(self, event=None):
        """Ctrl+F: in-caption/prompt find when that panel has focus; else thumbs Search."""
        if not self._is_app_focused():
            return
        if self._route_ctrl_f_to_text_find():
            return "break"
        if self._is_input_focused():
            return
        self.open_search_window()

    def _hotkey_rename(self, event=None):
        """F2 / F6: rename tree row if that was last clicked, else thumb / clipboard primary."""
        path = self._path_for_rename_hotkey()
        if path and os.path.exists(path):
            self.rename_item(path)
        else:
            self._clipboard_status_flash(
                "Select a file, folder, or tree item to rename.", 3500
            )

    def _hotkey_metadata(self, event=None):
        path = self._primary_path_for_file_clipboard()
        if path and os.path.exists(path):
            self.show_metadata_popup(path)
        else:
            self._clipboard_status_flash("Select a file or tree item for metadata.", 3500)

    def _hotkey_keywords(self, event=None):
        path = self._primary_path_for_file_clipboard()
        if path and os.path.exists(path):
            self.open_keyword_window(path)
        else:
            self._clipboard_status_flash("Select a file or tree item for keywords.", 3500)

    def _hotkey_image_compare(self, event=None):
        """Open compare dialog for ≥2 selected videos, else ≥2 selected images."""
        sel_videos = getattr(self, "selected_video_paths_for_compare", None)
        open_videos = getattr(self, "open_video_compare", None)
        if callable(sel_videos) and callable(open_videos):
            vpaths = sel_videos(None)
            if len(vpaths) >= 2:
                open_videos(vpaths)
                return "break"
        open_fn = getattr(self, "open_image_compare", None)
        if callable(open_fn):
            open_fn()
        return "break"

    def _hotkey_auto_tag(self, event=None):
        if hasattr(self, "auto_tag_selected_items"):
            self.auto_tag_selected_items()
        return "break"

    def _hotkey_remove_background(self, event=None):
        if hasattr(self, "open_birefnet_dialog"):
            self.open_birefnet_dialog()
        return "break"

    def _hotkey_fast_upscale(self, event=None):
        if hasattr(self, "open_fast_upscale_dialog"):
            self.open_fast_upscale_dialog()
        return "break"

    def _hotkey_seedvr_upscale(self, event=None):
        if hasattr(self, "open_upscale_dialog"):
            self.open_upscale_dialog()
        return "break"

    def _hotkey_rife_interpolate(self, event=None):
        if hasattr(self, "open_rife_dialog"):
            self.open_rife_dialog()
        return "break"

    def _hotkey_global_delete(self, event=None):
        if self._skip_file_clipboard_hotkey():
            return
        self.handle_global_delete(event)

    def _hotkey_enter_main(self, event=None):
        if self._skip_file_clipboard_hotkey():
            return
        self.on_thumbnail_enter_key(event)

    def hotkey_files_clipboard_copy(self, event=None):
        if self._skip_file_clipboard_hotkey():
            return
        primary = self._primary_path_for_file_clipboard()
        if not primary:
            self._clipboard_status_flash(
                "Nothing to copy — select a file, folder, or tree item.", 3500
            )
            return
        if self._tree_selection_is_active_scope():
            self.copy_tree_folder_path_to_clipboard(primary)
            return
        self.copy_thumb_paths_to_clipboard(primary)

    def hotkey_files_clipboard_cut(self, event=None):
        if self._skip_file_clipboard_hotkey():
            return
        primary = self._primary_path_for_file_clipboard()
        if not primary:
            self._clipboard_status_flash(
                "Nothing to cut — select a file, folder, or tree item.", 3500
            )
            return
        if self._tree_selection_is_active_scope():
            self.copy_tree_folder_path_to_clipboard(primary, cut=True)
            return
        self.copy_thumb_paths_to_clipboard(primary, cut=True)

    def hotkey_files_clipboard_paste_copy(self, event=None):
        if self._skip_file_clipboard_hotkey():
            return
        cd = getattr(self, "current_directory", None)
        if not cd or not os.path.isdir(cd):
            self._clipboard_status_flash("Open a folder in the thumbnail view first.", 3500)
            return
        if not clipboard_has_pastable_paths():
            self._clipboard_status_flash(
                "No files or folders on the clipboard to paste.", 3500
            )
            return
        # Respect Explorer / in-app Cut (Preferred DropEffect MOVE), not always copy.
        move = clipboard_paste_is_move()
        self.paste_clipboard_into_folder(cd, copy_mode=(not move))

    def hotkey_files_clipboard_paste_move(self, event=None):
        if self._skip_file_clipboard_hotkey():
            return
        cd = getattr(self, "current_directory", None)
        if not cd or not os.path.isdir(cd):
            self._clipboard_status_flash("Open a folder in the thumbnail view first.", 3500)
            return
        if not clipboard_has_pastable_paths():
            self._clipboard_status_flash(
                "No files or folders on the clipboard to paste.", 3500
            )
            return
        self.paste_clipboard_into_folder(cd, False)

    # V souboru video_thumbnail_player.py


    def _delete_wide_folder_preview_cache_files(self, folder_path):
        """Remove cached folder preview PNGs for this folder (not recursive).

        Covers both the standard 2x2 overlay (``!folder_preview_``) and the wide
        filmstrip (``!folder_wide_``). The base name is sanitized the same way the
        cache writer sanitizes it so folders with characters like ``<>:"/\\|?*`` in
        their name still match their cache files.
        """
        cache_dir_path, _ = get_cache_dir_path(folder_path, self.thumbnail_cache_path)
        _bn = os.path.basename(os.path.normpath(folder_path)) or "root"
        _safe_bn = "".join(c if c not in '<>:"/\\|?*' else "_" for c in _bn)
        _prefixes = tuple(
            {
                f"!folder_wide_{_bn}_",
                f"!folder_preview_{_bn}_",
                f"!folder_wide_{_safe_bn}_",
                f"!folder_preview_{_safe_bn}_",
            }
        )
        if not os.path.isdir(cache_dir_path):
            return
        for fn in os.listdir(cache_dir_path):
            if fn.startswith(_prefixes) and fn.lower().endswith(".png"):
                try:
                    os.remove(os.path.join(cache_dir_path, fn))
                    logging.info(f"[Folder preview cache] Deleted cached thumbnail: {fn}")
                except OSError as e:
                    logging.error(f"[Folder preview cache] Failed to delete cache {fn}: {e}")
        if hasattr(self, "_preview_status_cache"):
            self._preview_status_cache.clear()

    def _invalidate_folder_preview_caches(self, changed_path):
        """Drop stale folder-preview overlays after media is deleted from a folder.

        A folder icon's preview (standard 2x2 *and* wide filmstrip) is composited
        from media discovered up to ``_folder_preview_max_depth`` levels deep, so
        removing files can leave any ancestor within that range showing a preview
        for media that no longer exists (e.g. an emptied folder keeps its thumbnail).

        This clears the on-disk preview PNGs plus the in-memory composite/wide
        thumbnail entries and preview-status caches for the affected ancestors so the
        icons regenerate as plain folders (or rebuild from whatever media remains).
        """
        if not changed_path:
            return
        try:
            max_levels = int(getattr(self, "_folder_preview_max_depth", 5)) + 1
        except Exception:
            max_levels = 6

        # A still-existing directory (e.g. a move destination that gained files) needs
        # its own preview rebuilt; a removed file/folder only affects its ancestors.
        norm = os.path.normpath(str(changed_path))
        parent = norm if os.path.isdir(norm) else os.path.dirname(norm)
        seen = set()
        for _ in range(max(1, max_levels)):
            if not parent:
                break
            norm_parent = os.path.normcase(os.path.normpath(parent))
            if norm_parent in seen:
                break
            seen.add(norm_parent)

            if os.path.isdir(parent):
                try:
                    self._delete_wide_folder_preview_cache_files(parent)
                except Exception:
                    logging.debug(
                        "[FolderPreview] invalidate disk delete failed for %s",
                        parent,
                        exc_info=True,
                    )
                # Adding/removing media changes whether a folder qualifies for a wide
                # filmstrip and its aggregate stats; drop those memoized results so the
                # folder re-evaluates instead of staying stuck as a plain (or stale) icon.
                try:
                    pkey = self.database.normalize_path(parent)
                    if hasattr(self, "_folder_media_presence_cache"):
                        self._folder_media_presence_cache.pop(pkey, None)
                    if hasattr(self, "_wide_folder_stats_cache"):
                        self._wide_folder_stats_cache.pop(pkey, None)
                except Exception:
                    logging.debug(
                        "[FolderPreview] invalidate presence/stats pop failed for %s",
                        parent,
                        exc_info=True,
                    )
                try:
                    if getattr(self, "thumbnail_cache", None) is not None:
                        self.thumbnail_cache.discard_path(parent)
                except Exception:
                    logging.debug(
                        "[FolderPreview] invalidate memory pop failed for %s",
                        parent,
                        exc_info=True,
                    )
                # Re-check the green (cached) tree icon: if this ancestor no longer has
                # any media after the removal, clear its stale green icon. The verifier
                # is a no-op for folders that are not green or still contain media.
                try:
                    verify = getattr(self, "_verify_selected_folder_cache_status_async", None)
                    if callable(verify):
                        verify(parent)
                except Exception:
                    logging.debug(
                        "[FolderPreview] ancestor cache verify failed for %s",
                        parent,
                        exc_info=True,
                    )

            new_parent = os.path.dirname(parent)
            if not new_parent or new_parent == parent:
                break
            parent = new_parent

    def refresh_folder_wide_thumbnail(self, folder_path):
        """
        Forces a refresh of a wide folder thumbnail. 
        Refreshes the parent directory to prevent jumping into the subfolder.
        """
        self._delete_wide_folder_preview_cache_files(folder_path)

        parent_dir = os.path.dirname(folder_path)
        cd = getattr(self, "current_directory", None)
        preserve = bool(
            cd
            and os.path.isdir(str(cd))
            and os.path.isdir(parent_dir)
            and os.path.normcase(os.path.normpath(cd))
            == os.path.normcase(os.path.normpath(parent_dir))
        )
        if os.path.isdir(parent_dir):
            logging.info(f"[Refresh] Reloading parent directory: {parent_dir}")
            self.display_thumbnails(parent_dir, preserve_scroll=preserve)
        else:
            self.display_thumbnails(self.current_directory, preserve_scroll=True)


    def refresh_thumbnails_in_subtree(self, folder_path):
        """
        Coordinates a full refresh by clearing UI widgets and memory cache 
        BEFORE attempting to delete files from disk to avoid PermissionErrors.
        """
        logging.info("Full subtree refresh: clearing UI and caches")

        self._thumb_grid_suppress_decode_until_nav = False

        if hasattr(self, 'stop_preview'):
            self.stop_preview()

        self.clear_thumbnails()

        gc.collect()
        logging.debug("UI cleared before disk delete; subtree memory dropped in delete_thumbnail_cache")

        self.delete_thumbnail_cache(folder_path)

        if hasattr(self, 'database'):
            self.database.update_cache_status(folder_path, False)
            logging.info(
                "Folder cache flag reset in DB: %s",
                os.path.basename(folder_path),
            )

        self.scan_subtree(folder_path, force_refresh=True)
        self.display_thumbnails(
            self.current_directory,
            force_refresh=True,
            thumbnail_time=self.thumbnail_time,
            preserve_scroll=True,
        )

    def _show_remove_thumbnails_dialog(self, folder_path):
        folder_name = os.path.basename(os.path.normpath(folder_path)) or folder_path

        dialog_window = ctk.CTkToplevel(self)
        dialog_window.title("Remove Thumbnails")
        self._center_toplevel_window(dialog_window, 620, 280)
        dialog_window.resizable(False, False)
        try:
            dialog_window.transient(self)
        except Exception:
            pass
        dialog_window.attributes("-topmost", True)
        dialog_window.grab_set()

        body = ctk.CTkFrame(dialog_window, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=22, pady=(18, 14))

        ctk.CTkLabel(
            body,
            text="Remove thumbnail cache and thumbnail database entries for:",
            anchor="w",
            justify="left",
        ).pack(fill="x", anchor="w")

        ctk.CTkLabel(
            body,
            text=folder_name,
            font=ctk.CTkFont(size=17, weight="bold"),
            anchor="w",
            justify="left",
        ).pack(fill="x", anchor="w", pady=(8, 0))

        ctk.CTkLabel(
            body,
            text=folder_path,
            text_color="#a8a8a8",
            wraplength=560,
            anchor="w",
            justify="left",
        ).pack(fill="x", anchor="w", pady=(2, 14))

        ctk.CTkLabel(
            body,
            text="Includes all subfolders.",
            anchor="w",
            justify="left",
        ).pack(fill="x", anchor="w")

        ctk.CTkLabel(
            body,
            text="Original media files will not be touched.",
            text_color="#9fd18b",
            anchor="w",
            justify="left",
        ).pack(fill="x", anchor="w", pady=(4, 0))

        button_row = ctk.CTkFrame(body, fg_color="transparent")
        button_row.pack(side="bottom", fill="x", pady=(22, 0))
        button_row.grid_columnconfigure((0, 1), weight=1)

        def on_remove():
            if dialog_window.winfo_exists():
                dialog_window.destroy()
            self.remove_thumbnails_in_subtree(folder_path, confirm=False)

        def on_cancel():
            if dialog_window.winfo_exists():
                dialog_window.destroy()

        ctk.CTkButton(
            button_row,
            text="Remove",
            command=on_remove,
            width=220,
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkButton(
            button_row,
            text="Cancel",
            command=on_cancel,
            width=220,
        ).grid(row=0, column=1, sticky="e")

        dialog_window.bind("<Escape>", lambda _event: on_cancel())

    def remove_thumbnails_in_subtree(self, folder_path, confirm=True):
        """
        Remove on-disk thumbnail cache, wide-folder preview PNGs, and catalog rows for
        folder_path and all descendants; reset folder tree icons. Does not rescan.
        """
        if not folder_path or (
            isinstance(folder_path, str) and folder_path.startswith("virtual_library://")
        ):
            return
        if not os.path.isdir(folder_path):
            logging.info("remove_thumbnails_in_subtree: not a directory: %s", folder_path)
            return

        if confirm:
            self._show_remove_thumbnails_dialog(folder_path)
            return

        logging.info("Remove thumbnails in subtree: %s", folder_path)

        affects_view = self._thumb_view_is_under_cleared_subtree(folder_path)

        if hasattr(self, "stop_preview"):
            self.stop_preview()

        if affects_view:
            self.clear_thumbnails()
            gc.collect()

        for root, _dirs, _files in os.walk(folder_path):
            self._delete_wide_folder_preview_cache_files(root)

        self.delete_thumbnail_cache(folder_path)

        self._wide_folder_stats_cache.clear()
        self._folder_media_presence_cache.clear()

        self._block_folder_cache_auto_mark_for_removed_subtree(folder_path)

        if affects_view:
            self._thumb_grid_suppress_decode_until_nav = True
            self.display_thumbnails(
                self.current_directory,
                force_refresh=True,
                thumbnail_time=self.thumbnail_time,
                preserve_scroll=True,
            )

    def _thumb_view_is_under_cleared_subtree(self, cleared_root: str) -> bool:
        """True if the thumbnail grid is showing a path inside cleared_root."""
        cd = getattr(self, "current_directory", None)
        if (
            not cd
            or not isinstance(cd, str)
            or cd.startswith("virtual_library://")
            or not cleared_root
            or not isinstance(cleared_root, str)
        ):
            return False
        try:
            n_root = self.database.normalize_path(cleared_root)
            n_cd = self.database.normalize_path(cd)
        except Exception:
            return False
        return n_cd == n_root or n_cd.startswith(n_root + os.sep)

    def _folder_cache_auto_mark_is_blocked(self, path: str) -> bool:
        roots = getattr(self, "_folder_cache_mark_blocked_roots", None)
        if not roots or not path:
            return False
        try:
            np = self.database.normalize_path(path)
        except Exception:
            return False
        for bn in roots:
            if np == bn or np.startswith(bn + os.sep):
                return True
        return False

    def _block_folder_cache_auto_mark_for_removed_subtree(self, folder_path: str) -> None:
        try:
            self._folder_cache_mark_blocked_roots.add(
                self.database.normalize_path(folder_path)
            )
        except Exception:
            pass

    def _clear_folder_cache_mark_blocks_for_scan_root(self, scan_root: str) -> None:
        roots = getattr(self, "_folder_cache_mark_blocked_roots", None)
        if not roots:
            return
        try:
            sr = self.database.normalize_path(scan_root)
        except Exception:
            return
        to_remove: set[str] = set()
        for p in roots:
            try:
                pn = self.database.normalize_path(p)
                if pn == sr or pn.startswith(sr + os.sep) or sr.startswith(pn + os.sep):
                    to_remove.add(p)
            except Exception:
                continue
        roots -= to_remove

    def _display_path_changed_for_folder_cache_block(self, prev_cd, new_cd) -> bool:
        if prev_cd is None or new_cd is None:
            return False
        ps, ns = str(prev_cd), str(new_cd)
        if ps.startswith("virtual_library://") or ns.startswith("virtual_library://"):
            return os.path.normcase(ps) != os.path.normcase(ns)
        try:
            return self.database.normalize_path(ps) != self.database.normalize_path(ns)
        except Exception:
            return os.path.normcase(os.path.normpath(ps)) != os.path.normcase(
                os.path.normpath(ns)
            )

    def _maybe_clear_folder_cache_mark_blocks_after_display_nav(
        self, prev_cd, new_cd
    ) -> None:
        """Clear Thumbnails blocks auto cache marks only until user opens another folder."""
        if not self._display_path_changed_for_folder_cache_block(prev_cd, new_cd):
            return
        roots = getattr(self, "_folder_cache_mark_blocked_roots", None)
        if roots:
            roots.clear()
            logging.debug("folder_cache_mark_blocked_roots cleared after directory change")
        self._thumb_grid_suppress_decode_until_nav = False

    # Extract the set_rating function outside of edit_rating
    def set_rating(self, rating):
        logging.info (f"rating was set to: {rating}")
        if not self.selected_thumbnails:
            logging.info("No thumbnails selected.")
            return
        for file_path, _, _ in self.selected_thumbnails:
            self.save_rating(file_path, rating)

    # Edit rating window
    def edit_rating(self, path):
        if not self.selected_thumbnails:
            logging.info("No thumbnails selected.")
            return

        rating_window = ctk.CTkToplevel(self)
        rating_window.title("Edit Rating")
        try:
            rating_window.transient(self)
        except Exception:
            pass

        button_frame = ctk.CTkFrame(rating_window)
        button_frame.pack(pady=12, padx=14)

        col = ["lightblue", "lightgreen", "yellow", "purple", "red"]
        _btn_font = ctk.CTkFont(size=12, weight="bold")

        for i in range(1, 6):
            rating_button = ctk.CTkButton(
                button_frame,
                width=24,
                height=24,
                corner_radius=2,
                fg_color=col[i - 1],
                text=str(i),
                font=_btn_font,
                command=lambda i=i: self.set_rating(i),
            )
            rating_button.pack(side=ctk.LEFT, padx=7)

        # Same action as toolbar trash: clear rating (0) for current selection.
        remove_rating_button = ctk.CTkButton(
            button_frame,
            text="🗑️",
            width=28,
            height=24,
            corner_radius=4,
            fg_color="transparent",
            border_width=0,
            hover_color="#404040",
            text_color="#8A8A8A",
            font=ctk.CTkFont(size=11),
            command=lambda: self.set_rating(0),
        )
        remove_rating_button.pack(side=ctk.LEFT, padx=(12, 6))

        rating_window.update_idletasks()
        rw = max(rating_window.winfo_reqwidth() + 22, 400)
        rh = max(rating_window.winfo_reqheight() + 22, 108)
        rating_window.minsize(rw, rh)
        rating_window.resizable(False, False)
        self._center_toplevel_window(rating_window, rw, rh, center_on_parent=True)

    def save_rating(self, file_path, rating):
        try:
            self.database.update_rating(file_path, rating)
            self._wide_folder_stats_cache.clear()

            # Match thumbnail_labels keys by normalized path (selection vs grid keys can differ in case).
            norm = self.database.normalize_path(file_path)
            for stored_file_path, info in self.thumbnail_labels.items():
                if self.database.normalize_path(stored_file_path) != norm:
                    continue
                canvas = info["canvas"]
                thumbnail_frame = canvas.master
                canvas_width = self.thumbnail_size[0] + 14 * 2  # Adjust width based on existing logic

                # Use grid key so add_rating_circle / thumbnail_rating_widgets stay consistent.
                self.add_rating_circle(stored_file_path, thumbnail_frame, rating, canvas_width)
                break

            self._notify_open_media_rating(file_path, rating)
        except Exception as e:
            logging.info(f"Failed to save rating for {file_path}: {e}")

    def _notify_open_media_rating(self, file_path, rating):
        """Flash/update HUD on open video/image when that file was rated."""
        try:
            norm = self.database.normalize_path(file_path)
        except Exception:
            return

        player = getattr(self, "current_video_window", None) or getattr(self, "active_player", None)
        if player is not None:
            vpath = getattr(player, "video_path", None)
            if vpath and self.database.normalize_path(vpath) == norm:
                show_hud = getattr(player, "show_hud", None)
                if callable(show_hud):
                    try:
                        show_hud(force=True)
                    except TypeError:
                        show_hud()

        image_viewer = getattr(self, "current_image_window", None)
        if image_viewer is not None:
            ipath = getattr(image_viewer, "image_path", None)
            if ipath and self.database.normalize_path(ipath) == norm:
                notify = getattr(image_viewer, "notify_rating_changed", None)
                if callable(notify):
                    notify(rating)
                else:
                    draw = getattr(image_viewer, "draw_info_hud", None)
                    if callable(draw):
                        draw()


                                
    def create_virtual_library(self):
        """
        Prompts the user to enter a name for a new virtual library
        and creates it.
        """
        def on_confirm(folder_name):
            folder_name = str(folder_name or "").strip()
            if not folder_name:
                return
            # Call the function to create the underlying folder/structure
            create_virtual_folder(folder_name)
            # Refresh the list of virtual libraries in the UI
            self.refresh_virtual_libraries()

        self.universal_dialog(
            title="New Virtual Library",
            message="Enter name for the virtual library:",
            confirm_callback=on_confirm,
            input_field=True,
            default_input="",
        )

    def add_to_virtual_library(self, thumbnails, library_name):
        # Extract file paths from the selected thumbnails
        logging.info(f"Adding to virtual library: {library_name}")
        logging.info(f"Selected thumbnails: {thumbnails}")
        
        file_paths = [thumbnail[0] for thumbnail in thumbnails if isinstance(thumbnail, tuple) and isinstance(thumbnail[0], str)]
        
        logging.info(f"File paths to add: {file_paths}")

        # Add each file path to the specified virtual library
        for file_path in file_paths:
            # logging.info(f"Adding file path: {file_path} to library: {library_name}")
            add_to_virtual_folder(library_name, file_path)
        
        logging.info(f"Finished adding to virtual library: {library_name}")
        
        # Refresh the virtual libraries in the UI
        self.refresh_virtual_libraries()
        logging.info("Refreshed virtual libraries in the UI.")

    def remove_from_virtual_library(self, thumbnails, library_name):
        file_paths = []
        for item in thumbnails or ():
            if isinstance(item, (list, tuple)) and item and isinstance(item[0], str) and item[0]:
                file_paths.append(item[0])
            elif isinstance(item, str) and item:
                file_paths.append(item)
        if not file_paths:
            return

        remove_norms = {os.path.normcase(os.path.normpath(p)) for p in file_paths}
        data = load_virtual_folders()

        if library_name not in data.get("virtual_folders", {}):
            logging.info(f"Library {library_name} not found.")
            return

        data["virtual_folders"][library_name] = [
            fp for fp in data["virtual_folders"][library_name]
            if os.path.normcase(os.path.normpath(fp)) not in remove_norms
        ]
        save_virtual_folders(data)
        logging.info(f"Removed selected files from virtual library: {library_name}")

        if getattr(self, "current_directory", None) != f"virtual_library://{library_name}":
            return

        if getattr(self, "multi_viewer", None) and self.multi_viewer.winfo_exists():
            try:
                self.multi_viewer.remove_videos(file_paths)
            except Exception:
                logging.debug("[VirtualLibrary] multi_viewer.remove_videos failed", exc_info=True)

        surgical = False
        if getattr(self, "_vg_active", False):
            try:
                surgical = bool(self._vg_remove_paths(file_paths))
            except Exception:
                logging.exception("[VirtualLibrary] Surgical VGrid remove failed")
                surgical = False
        if not surgical:
            self.display_thumbnails(
                f"virtual_library://{library_name}",
                force_refresh=False,
                preserve_scroll=True,
            )


    def delete_virtual_library(self, library_name):
        # Load existing virtual folders data
        data = load_virtual_folders()

        # Remove the specified virtual library
        if library_name in data["virtual_folders"]:
            del data["virtual_folders"][library_name]

            # Save the updated virtual folders data
            save_virtual_folders(data)

            # Refresh the virtual libraries in the UI
            self.refresh_virtual_libraries()
            logging.info(f"Deleted virtual library: {library_name}")
        else:
            logging.info(f"Library {library_name} not found.")



    def load_virtual_libraries(self):
        data = load_virtual_folders()
        for folder_name in data["virtual_folders"].keys():
            virtual_library_path = f"virtual_library://{folder_name}"
            self._tree_insert('', 'end', text=folder_name, image=self.folder_virtual_icon, values=(virtual_library_path,))

          

    def refresh_virtual_libraries(self):
        # Remove existing virtual libraries
        for item in self.tree.get_children():
            values = self.tree.item(item, 'values')
            if values and values[0].startswith("virtual_library://"):
                self.tree.delete(item)
        
        # Load virtual libraries again
        self.load_virtual_libraries()  

    def update_thumbnail_info(self):
        self.display_thumbnails(self.current_directory, preserve_scroll=True)

    def scan_subtree(self, folder_path, force_refresh=False, thumbnail_time=None):
            """
            Initiates a background thread to scan the entire subtree for media files.
            Resets the progress bar and submits the worker task to the executor.
            """
            self._clear_folder_cache_mark_blocks_for_scan_root(folder_path)
            self._thumb_grid_suppress_decode_until_nav = False
            logging.debug("Scheduling subtree scan for: %s", folder_path)
            self.status_bar.reset_progress()
            self.total_files_to_process = 0
            self.processed_files_count = 0
            self.status_bar.stop_scan_flag = False
            self.status_bar.enable_stop()
            
            def task_done(future):
                """Callback triggered when the worker thread finishes or raises an exception."""
                try:
                    future.result() 
                except Exception as e:
                    logging.error("Subtree scan worker failed: %s", e, exc_info=True)
                    import traceback
                    traceback.print_exc()

            # Passes thumbnail_time properly to the worker
            future = self.executor.submit(self._scan_subtree_worker, folder_path, force_refresh, thumbnail_time)
            future.add_done_callback(task_done)


    def _scan_subtree_worker(self, folder_path, force_refresh=False, thumbnail_time=None):
        """
        Worker function running in the executor.
        Scans directories recursively, queues thumbnails generation, 
        and updates the progress bar safely via the main GUI thread.
        Includes a semaphore constraint to prevent 'Too many open files' error.
        """
        video_count, image_count, _ = self.count_files_and_size_in_subtree(folder_path)
        total_files = video_count + image_count
        
        self.total_files_to_process = total_files
        
        if total_files == 0:
            self.after(0, self.status_bar.disable_stop)
            self.after(0, lambda: self.status_bar.set_action_message(f"Scan finished: {folder_path} (No files)"))
            logging.info("Subtree scan finished (no files): %s", folder_path)
            return

        current_progress = 0
        progress_increment = 100 / total_files if total_files > 0 else 0

        for root, dirs, files in os.walk(folder_path):
            if not force_refresh and self.database.is_folder_cached(root):
                # Update progress even for skipped cached folders to prevent freezing
                valid_files_count = len([f for f in files if f.lower().endswith(VIDEO_FORMATS) or f.lower().endswith(IMAGE_FORMATS)])
                current_progress += progress_increment * valid_files_count
                self.after(0, lambda p=current_progress: self.status_bar.update_progress(p))
                
                self.after(0, lambda r=root: self.refresh_folder_icon(r))
                continue

            current_folder_name = os.path.basename(root)
            self.after(0, lambda r=current_folder_name: self.status_bar.set_action_message(f"Scanning folder: {r}"))
            logging.debug("Scanning folder: %s", root)

            for file_name in files:
                while self.thumb_queue.qsize() > 50:
                    time.sleep(0.1)
                
                if self.status_bar.stop_scan_flag:
                    logging.info("Scan stopped by user.")
                    self.after(0, self.status_bar.disable_stop)
                    self.after(0, lambda: self.status_bar.set_action_message("Scan aborted."))
                    return

                file_path = os.path.join(root, file_name)
                
                if file_name.lower().endswith(VIDEO_FORMATS) or file_name.lower().endswith(IMAGE_FORMATS):
                    
                    # Keep subtree scan aligned with Preferences -> Thumbnail Time.
                    # If caller passes a percentage (0.0-1.0), convert to absolute seconds.
                    # If caller passes seconds (>1.0), use them directly.
                    actual_time_for_video = None
                    if file_name.lower().endswith(VIDEO_FORMATS):
                        if thumbnail_time is None:
                            actual_time_for_video = self.calculate_thumbnail_time(file_path)
                        else:
                            try:
                                tval = float(thumbnail_time)
                                if 0.0 <= tval <= 1.0:
                                    total_duration = get_video_duration_mediainfo(file_path)
                                    if total_duration and total_duration > 0:
                                        actual_time_for_video = min(total_duration * tval, total_duration - 0.1)
                                    else:
                                        actual_time_for_video = None
                                else:
                                    actual_time_for_video = tval
                            except Exception:
                                actual_time_for_video = self.calculate_thumbnail_time(file_path)
                    
                    self.queue_thumbnail(
                        file_path,
                        file_name,
                        None,
                        None,
                        None, 
                        is_folder=False,
                        thumbnail_time=actual_time_for_video, 
                        overwrite=force_refresh,
                        target_frame=None
                    )

                current_progress += progress_increment
                self.after(0, lambda p=current_progress: self.status_bar.update_progress(p))       

            self.database.update_cache_status(root, True)
            self.after(0, lambda r=root: self.refresh_folder_icon(r))

        self.after(0, lambda: self.refresh_folder_icon(folder_path))
        self.after(0, self.status_bar.disable_stop)
        self.after(0, lambda: self.status_bar.set_action_message("Scan completely finished!"))
        logging.info("Subtree scan finished: %s", folder_path)


    def update_thumbnail_time(self, value):
        self.thumbnail_time = value / 100  # Convert percentage back to decimal
        logging.info(f"Thumbnail time set to {self.thumbnail_time * 100}% of video duration")


    def contains_thumbnails(self, folder_path):
      #  """Check if the folder is marked as cached in the database."""
        return self.database.is_folder_cached(folder_path)

    # Ensures the correct cache directory is passed to prevent creating duplicate cache folders
    def measure_time_for_thumbnail(self, file_path, is_video):
        start_time = time.time()
        if is_video:
            thumbnail = create_video_thumbnail(
                file_path, 
                self.thumbnail_size,
                self.thumbnail_format, 
                self.capture_method_var.get(),
                cache_dir=self.thumbnail_cache_path  # explicit cache_dir
            )
            width, height = get_video_size(file_path)
        else:
            thumbnail = create_image_thumbnail(
                file_path, 
                self.thumbnail_size,
                self.thumbnail_format,
                cache_dir=self.thumbnail_cache_path  # explicit cache_dir
            )
            width, height = self.get_image_size(file_path)
            
        self.database.add_entry(os.path.basename(file_path), file_path, width, height)
        end_time = time.time()
        return end_time - start_time
    
    def count_files_and_size_in_subtree(self, dir_path):
        """
        Counts video/image files and their total size in a given directory and all subdirectories.
        Optimized with recursive os.scandir and entry.stat() to minimize disk I/O.
        """
        video_count = 0
        image_count = 0
        total_size = 0

        def scan_recursively(current_path):
            nonlocal video_count, image_count, total_size
            try:
                with os.scandir(current_path) as it:
                    for entry in it:
                        if entry.is_dir(follow_symlinks=False):
                            scan_recursively(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            name_lower = entry.name.lower()
                            if name_lower.endswith(VIDEO_FORMATS):
                                video_count += 1
                                total_size += entry.stat(follow_symlinks=False).st_size
                            elif name_lower.endswith(IMAGE_FORMATS):
                                image_count += 1
                                total_size += entry.stat(follow_symlinks=False).st_size
            except (OSError, PermissionError):
                pass  # Ignore folders we cannot access

        scan_recursively(dir_path)
        return video_count, image_count, total_size / (1024 * 1024)  # Return size in MB
    
    
    def estimate_thumbnail_creation_time(self, dir_path):
        video_count, image_count, total_size = self.count_files_and_size_in_subtree(dir_path)

        # Measure time for a single video and image thumbnail creation
        sample_video_path = None
        sample_image_path = None

        for root, _, files in os.walk(dir_path):
            for file in files:
                file_path = os.path.join(root, file)
                if sample_video_path is None and file.lower().endswith(VIDEO_FORMATS):
                    sample_video_path = file_path
                if sample_image_path is None and file.lower().endswith(IMAGE_FORMATS):
                    sample_image_path = file_path
                if sample_video_path and sample_image_path:
                    break
            if sample_video_path and sample_image_path:
                break

        video_thumbnail_time = 0
        if sample_video_path:
            video_thumbnail_time = self.measure_time_for_thumbnail(sample_video_path, is_video=True)

        image_thumbnail_time = 0
        if sample_image_path:
            image_thumbnail_time = self.measure_time_for_thumbnail(sample_image_path, is_video=False)

        estimated_video_time = video_thumbnail_time * video_count
        estimated_image_time = image_thumbnail_time * image_count

        logging.info(f"Estimated time to create thumbnails for all videos: {estimated_video_time:.2f} seconds")
        logging.info(f"Estimated time to create thumbnails for all images: {estimated_image_time:.2f} seconds")
        logging.info(f"Total size of files in subtree: {total_size / (1024 * 1024):.2f} MB")

        return estimated_video_time, estimated_image_time, total_size


    def stop_scan(self):
        self.status_bar.stop_scan_flag = True  # Set the flag to indicate the scan should stop
    

     
    def setup_styles(self):
            ctk.set_appearance_mode("dark")  # Set the appearance mode of the interface
            ctk.set_default_color_theme("blue")  # Set the default color theme
            try:
                from dark_dialogs import install_dark_messagebox

                install_dark_messagebox()
            except Exception:
                logging.debug("dark messagebox install failed", exc_info=True)            


    def get_image_size(self, image_path):
        try:
            return get_pil_image_size(image_path)
        except FileNotFoundError:
            logging.info(f"Image file not found: {image_path}")
            return None, None
        except OSError as e:
            logging.info(f"OS error when opening image file: {image_path}, error: {e}")
            return None, None
        except Exception as e:
            logging.info(f"Error getting image size for {image_path}: {e}")
            return None, None

         
    #because in global shortcut we dont have file_path.. maybe change to more general handle_global_keys!!
    def handle_global_delete(self, event):
        """
        Priority:
          1. Active tree selection — delete selected folders from the left tree
          2. Selected thumbnails in the grid (canvas) — delete selected files/folders
          3. Fallback tree selection — delete selected folders from the left tree
        """
        tree_paths = self.paths_for_tree_context()
        if self._tree_selection_is_active_scope() and tree_paths:
            logging.info(f"[Delete] Tree selection: {tree_paths}")
            self.confirm_delete_item(paths=tree_paths)
            return

        # 1. Any thumbnails selected in the grid?
        if self.selected_thumbnails:
            paths = [thumb[0] for thumb in self.selected_thumbnails
                     if thumb[0] and os.path.exists(thumb[0])]
            if paths:
                logging.info(f"[Delete] Grid selection: {paths}")
                self.confirm_delete_item(paths=paths)
                return

        # 2. Fallback — selected tree item
        if not tree_paths:
            logging.debug("[Delete] Nothing selected.")
            return
        logging.info(f"[Delete] Tree selection: {tree_paths}")
        self.confirm_delete_item(paths=tree_paths)

    
     #ONLY FOR TESTIN  OR DEBUG - for quickly run plugin
    def run_plugin_by_name(self, plugin_name):
        plugin = self.plugin_manager.get_plugin(plugin_name)
        if not plugin:
            logging.info(f"Plugin {plugin_name} not found.")
            return

        # Selected file_path from current selection
        if not self.selected_thumbnails:
            logging.info("No file selected!")
            return

        file_path = self.selected_thumbnails[0]  # or copy/list slice for multi-select

        # Invoke plugin with path
        plugin.run(self, file_path=file_path)

    def open_hotkeys_window(self):
        """Wrapper to open the hotkeys window from gui_elements."""
        show_hotkeys_window(self)


    def _is_input_focused(self):
        """True when typing in a text field — block global hotkeys (Backspace, arrows, …).

        - Dialogs (Toplevel): any Entry/Text
        - Main window: caption editor / prompt preview (and find bars), so Ctrl+F
          opens in-text find instead of the thumbs Search window, and typing does
          not trigger parent-dir / navigation shortcuts
        """
        focused = self.focus_get()
        if focused is None:
            return False

        # Bottom-panel text editors live in the main window; walk masters.
        for attr in ("caption_editor", "prompt_preview"):
            panel = getattr(self, attr, None)
            if panel is None:
                continue
            try:
                w = focused
                while w is not None:
                    if w is panel:
                        return True
                    w = getattr(w, "master", None)
            except Exception:
                pass

        if focused.winfo_class() not in (
            "Entry",
            "Text",
            "TEntry",
            "TText",
            "CTkEntry",
            "CTkTextbox",
        ):
            return False
        # Other main-window fields (toolbar search, …): keep hotkeys active.
        # Dialogs: block.
        return focused.winfo_toplevel() is not self

    def _is_app_focused(self):
        """Return True only when this Tk app currently owns keyboard focus."""
        try:
            focused = self.focus_get()
            if focused is not None:
                return True
            # Fallback for focus living in another toplevel of the same app.
            return self.focus_displayof() is not None
        except Exception:
            return False

    def bind_global_keys(self):
        """
        Binds all global hotkeys.
        Now loads definition directly from external 'hotkeys.py' file.
        """
        logging.info("Binding all global hotkeys from external file...")

        # 1. Load from external defaults (hotkeys module)
        self.hotkeys_map = DEFAULT_HOTKEYS

        # Wrap callback: skip hotkey when a text field has focus
        def g(callback):
            def handler(event):
                if not self._is_app_focused():
                    return  # ignore hotkeys while user is in another application
                # Use the broad text-input check (not only dialogs / caption panel)
                # so Ctrl+C/V never steal file clipboard while typing in any Entry/Text.
                if self._has_text_input_focus():
                    return  # let the event reach Entry/Text
                return callback(event)
            return handler

        # --- Playback and navigation ---
        self.bind_all(self.hotkeys_map['play_pause'], g(lambda e: self.global_play_pause()))
        self.bind_all(self.hotkeys_map['skip_next'], g(lambda e: self.skip_global_next()))
        self.bind_all(self.hotkeys_map['skip_back'], g(lambda e: self.skip_global_back()))
        self.bind_all(self.hotkeys_map['bookmark_next'], g(lambda e: self.skip_to_next_bookmark_global()))
        self.bind_all(self.hotkeys_map['bookmark_prev'], g(lambda e: self.skip_to_previous_bookmark_global()))
        self.bind_all(self.hotkeys_map['long_seek_forward'], g(lambda e: self.long_seek_forward_global()))
        self.bind_all(self.hotkeys_map['long_seek_backward'], g(lambda e: self.long_seek_backward_global()))
        self.bind_all(self.hotkeys_map['video_frame_forward'], g(lambda e: self.frame_step_forward_global()))
        self.bind_all(self.hotkeys_map['video_frame_backward'], g(lambda e: self.frame_step_backward_global()))
        self.bind_all(self.hotkeys_map['enter_action'], g(self._hotkey_enter_main))

        # --- Playlists ---
        self.bind_all(self.hotkeys_map['add_to_playlist'], g(self.add_selected_to_playlist))
        self.bind_all(self.hotkeys_map['new_playlist'], g(lambda event: self.add_selected_to_playlist(event, new_playlist=True)))
        
        # --- Window and UI ---
        self.bind_all(self.hotkeys_map['toggle_fullscreen'], g(self.toggle_fullscreen))
        self.bind(self.hotkeys_map['zoom_thumb'], self.zoom_thumbnail_ctrl_wheel)
        self.bind_all(self.hotkeys_map['select_all'], g(self.select_all_thumbnails))

        # --- File operations (standard) ---
        self.bind_all(self.hotkeys_map['delete'], g(self._hotkey_global_delete))
        self.bind_all(self.hotkeys_map['files_clipboard_copy'], g(self.hotkey_files_clipboard_copy))
        self.bind_all(self.hotkeys_map['files_clipboard_cut'], g(self.hotkey_files_clipboard_cut))
        self.bind_all(self.hotkeys_map['files_clipboard_paste_copy'], g(self.hotkey_files_clipboard_paste_copy))
        # Paste-move: bind every spelling — Windows Tk often emits <Control-Shift-V> for Ctrl+Shift+v
        _seen_paste_move = set()
        for seq in (
            self.hotkeys_map["files_clipboard_paste_move"],
            "<Control-Shift-v>",
            "<Control-Shift-V>",
        ):
            if seq not in _seen_paste_move:
                _seen_paste_move.add(seq)
                self.bind_all(seq, g(self.hotkey_files_clipboard_paste_move))
        # Search: not wrapped in g() — when Captions/Prompt text is focused,
        # Ctrl+F opens in-panel find instead of the thumbs Search window.
        self.bind_all(self.hotkeys_map['search'], self._hotkey_search)
        self.bind_all(self.hotkeys_map['metadata'], g(self._hotkey_metadata))
        self.bind_all(self.hotkeys_map['keywords'], g(self._hotkey_keywords))

        # --- Image compare (grid selection; Ctrl+Shift+C — avoids video Shift+C) ---
        _cmp = self.hotkeys_map.get("image_compare", "<Control-Shift-C>")
        for seq in {_cmp, "<Control-Shift-c>", "<Control-Shift-C>"}:
            self.bind_all(seq, g(self._hotkey_image_compare))

        # --- AI tools (Ctrl+Shift; bind both letter cases for Windows Tk) ---
        def _bind_ctrl_shift(action: str, handler, *aliases: str):
            seq = self.hotkeys_map.get(action)
            seen = set()
            for s in (seq, *aliases):
                if s and s not in seen:
                    seen.add(s)
                    self.bind_all(s, g(handler))

        _bind_ctrl_shift(
            "auto_tag", self._hotkey_auto_tag,
            "<Control-Shift-a>", "<Control-Shift-A>",
        )
        _bind_ctrl_shift(
            "remove_background", self._hotkey_remove_background,
            "<Control-Shift-b>", "<Control-Shift-B>",
        )
        _bind_ctrl_shift(
            "fast_upscale", self._hotkey_fast_upscale,
            "<Control-Shift-u>", "<Control-Shift-U>",
        )
        _bind_ctrl_shift(
            "seedvr_upscale", self._hotkey_seedvr_upscale,
            "<Control-Shift-e>", "<Control-Shift-E>",
        )
        _bind_ctrl_shift(
            "rife_interpolate", self._hotkey_rife_interpolate,
            "<Control-Shift-r>", "<Control-Shift-R>",
        )

        # --- Essentials (Refresh, Rename, Up) ---
        # F5 = soft folder reload (listing). Hard thumbnail rebuild stays in context menus.
        self.bind_all(self.hotkeys_map['refresh'], g(lambda e: self.refresh_current_directory()))
        self.bind_all(self.hotkeys_map['parent_dir'], g(lambda e: self.go_to_parent_directory()))
        self.bind_all(self.hotkeys_map['rename'], g(self._hotkey_rename))
        self.bind_all(self.hotkeys_map['rename_secondary'], g(self._hotkey_rename))

        # --- Panels ---
        self.bind_all(self.hotkeys_map['toggle_info_panel'], g(lambda e: self.toggle_infopanel_menu()))
        self.bind_all(self.hotkeys_map['toggle_timeline'], g(lambda e: self.toggle_timeline_menu()))
        self.bind_all(self.hotkeys_map['open_preferences'], g(lambda e: self.open_preferences_window()))

        # --- Rating ---
        self.bind_all(self.hotkeys_map['rate_0'], g(lambda e: self.set_rating(0)))
        self.bind_all(self.hotkeys_map['rate_1'], g(lambda e: self.set_rating(1)))
        self.bind_all(self.hotkeys_map['rate_2'], g(lambda e: self.set_rating(2)))
        self.bind_all(self.hotkeys_map['rate_3'], g(lambda e: self.set_rating(3)))
        self.bind_all(self.hotkeys_map['rate_4'], g(lambda e: self.set_rating(4)))
        self.bind_all(self.hotkeys_map['rate_5'], g(lambda e: self.set_rating(5)))

        # --- Video Loop ---
        self.bind(self.hotkeys_map['loop_start'], self.set_loop_start_shortcut)
        self.bind(self.hotkeys_map['loop_end'], self.set_loop_end_shortcut)
        self.bind(self.hotkeys_map['loop_toggle'], self.toggle_loop_shortcut)

        # --- Video Speed ---
        self.bind(self.hotkeys_map['video_speed_up'], self.speed_up_shortcut)
        self.bind(self.hotkeys_map['video_speed_down'], self.speed_down_shortcut)
        
        # --- Debug and development ---
        self.bind_all(self.hotkeys_map['run_plugin'], g(lambda e: self.run_plugin_by_name("timelinebar_plugin")))
        self.bind_all(self.hotkeys_map['show_debug'], g(lambda e: self.debug_overlay.show_overlay()))
        self.bind_all(self.hotkeys_map['hide_debug'], g(lambda e: self.debug_overlay.hide_overlay()))
        self.bind_all(self.hotkeys_map['toggle_log'], g(self.toggle_log_window))
        self.bind_all(self.hotkeys_map['view_catalog'], g(lambda event: self.view_catalog()))
        
        self.bind_all(self.hotkeys_map['debug_thumb'], g(lambda event: self.debug_selected_thumbnail(self.selected_thumbnail_path)))



    def toggle_log_window(self, event=None):
        """Show or hide the log window."""
        if self.log_window is None or not self.log_window.winfo_exists():
            # Create window if missing
            self.log_window = LogWindow(self, self.log_path)
        else:
            # Destroy existing window
            self.log_window.destroy()
            self.log_window = None
    
    def show_metadata_popup(self, file_path):
        try:
            image = load_pil_image(file_path)
            exif_data = image.getexif()
            description = exif_data.get(270, "No ImageDescription found.")
        except Exception as e:
            description = f"Error: {e}"

        popup = ctk.CTkToplevel(self)
        popup.title("Image Metadata")
        self._center_toplevel_window(popup, 500, 200)
        label = ctk.CTkLabel(popup, text=f"File: {file_path}\n\nImageDescription:\n{description}", wraplength=480, anchor="w", justify="left")
        label.pack(padx=10, pady=10)
        ctk.CTkButton(popup, text="Close", command=popup.destroy).pack(pady=10)



    def select_all_thumbnails(self, event=None):
        """
        Selects all thumbnails currently displayed in the grid.
        """
        # Ctrl+A in toolbar path / any Entry must select text only, not thumbs.
        if self._skip_file_clipboard_hotkey():
            return
        try:
            self.selected_thumbnails = []
            # Every item in the current grid (virtual or classic), not only thumbnail_labels keys,
            # so Ctrl+A + refresh/diff keep _prev_selected_indices consistent with update_thumbnail_selection.
            for i, vf in enumerate(self.video_files):
                path = vf.get("path")
                if not path:
                    continue
                info = self._thumbnail_label_info_for_path(path, i)
                if info is None:
                    info = {"index": i, "canvas": None, "label": None}
                self.selected_thumbnails.append((path, info, i))

            if self.selected_thumbnails:
                self.selected_thumbnail_index = self.selected_thumbnails[-1][2]
                self.selected_file_path = self.selected_thumbnails[-1][0]
            else:
                self.selected_thumbnail_index = None
                self.selected_file_path = None

            self._prev_selected_indices = set()
            self.update_thumbnail_selection()
            if getattr(self, "_vg_active", False):
                try:
                    self._vg_reapply_selection()
                except Exception:
                    pass

            self.update_status_bar()

            # Multi-timeline strips for selected videos (same as on click)
            if self.preview_on and self.info_panel:
                selected_video_paths = [
                    p for p, _, _ in self.selected_thumbnails
                    if p.lower().endswith(VIDEO_FORMATS)
                ]
                if len(selected_video_paths) > 1:
                    # _show_multi_timeline applies limit via _apply_strip_limit
                    self._show_multi_timeline(selected_video_paths)

            self._thumb_last_press_shift = False
            self._thumb_last_press_ctrl = False

        except Exception as e:
            logging.info(f"select_all_thumbnails error: {e}")

    def save_preferences(self):
        save_preferences(
            self,
            self.thumbnail_format,
            self.thumbnail_cache_path,
            self.auto_play,
            self.memory_cache,
            self.capture_method_var.get(),
            self.video_output_var.get(),
            self.audio_output_var.get(),
            self.hardware_decoding_var.get(),
            self.audio_device_var.get(),
            self.thumbnail_size,
            self.thumbnail_time,
        )

    def update_panel_flags(self, title, expanded):
        if title == "Info Panel":
            self.preview_on = expanded
            if hasattr(self, "show_infopanel_var"):
                self.show_infopanel_var.set(expanded)
            logging.info(f"[TOGGLE][InfoPanel] preview_on set to {expanded}")
        elif title == "Timeline":
            # Timeline updates only when the panel is expanded AND mode is Timeline
            mode = getattr(self, "bottom_panel_mode", "Timeline")
            self.ShowTWidget = bool(expanded and mode == "Timeline")
            if hasattr(self, "show_timeline_var"):
                self.show_timeline_var.set(expanded)
            logging.info(
                f"[TOGGLE][Timeline] expanded={expanded} mode={mode} ShowTWidget={self.ShowTWidget}"
            )
            if expanded:
                # Remap content after proxy swap — CTk textboxes packed while the
                # real panel was unmapped can otherwise stay blank until a re-pack.
                # Defer: sash/pane geometry is often not ready in the same callback.
                self.after_idle(self._remount_bottom_panel_content)
                self.after(50, self._remount_bottom_panel_content)
                self.after(200, self._remount_bottom_panel_content)
                if mode == "Captions" and hasattr(self, "caption_editor"):
                    def _reload_caption():
                        if getattr(self, "bottom_panel_mode", None) != "Captions":
                            return
                        if not getattr(self, "timeline_container", None):
                            return
                        if not self.timeline_container.expanded:
                            return
                        self.caption_editor.load_for_path(
                            getattr(self, "selected_file_path", None),
                            commit_previous=False,
                        )

                    self.after(60, _reload_caption)
                elif mode == "Prompt" and hasattr(self, "prompt_preview"):
                    def _reload_prompt():
                        if getattr(self, "bottom_panel_mode", None) != "Prompt":
                            return
                        if not getattr(self, "timeline_container", None):
                            return
                        if not self.timeline_container.expanded:
                            return
                        self.prompt_preview.on_selection(
                            getattr(self, "selected_file_path", None),
                            selected_paths=self._captionable_selected_paths(),
                        )

                    self.after(60, _reload_prompt)

    def _remount_bottom_panel_content(self):
        """Re-pack active bottom content + header chrome after expand/layout recovery."""
        container = getattr(self, "timeline_container", None)
        if container is None:
            return
        if not getattr(container, "expanded", False):
            return

        mode = getattr(self, "bottom_panel_mode", "Timeline")
        captions_on = False
        if hasattr(self, "captions_mode_enabled_var"):
            try:
                captions_on = bool(self.captions_mode_enabled_var.get())
            except Exception:
                captions_on = False

        switch = getattr(self, "bottom_panel_switch", None)
        if switch is not None:
            try:
                if captions_on:
                    switch.pack(side="left", padx=(10, 0), pady=1)
                else:
                    switch.pack_forget()
            except tk.TclError:
                pass

        try:
            self._pack_bottom_panel_content(mode)
            # pack_propagate(False) parents often leave a newly packed child at 0 height
            # until the pane height is re-asserted after remount / mode switch.
            try:
                h = int(container.winfo_height())
            except (tk.TclError, TypeError, ValueError):
                h = 0
            if h < 40:
                h = int(getattr(container, "default_height", 150) or 150)
            container.configure(height=max(80, h))
            container.update_idletasks()
            parent_paned = getattr(container, "parent_paned", None)
            if parent_paned is not None:
                try:
                    parent_paned.paneconfig(container, height=max(80, h))
                except tk.TclError:
                    pass
        except tk.TclError:
            logging.debug("[BottomPanel] remount failed", exc_info=True)

    def _pack_bottom_panel_content(self, mode: str) -> None:
        """Show the widget for ``mode`` and matching header checkbox."""
        container = getattr(self, "timeline_container", None)
        if container is None:
            return

        # Hide all three content widgets first
        for attr in ("timeline_widget", "caption_editor", "prompt_preview"):
            w = getattr(self, attr, None)
            if w is not None:
                try:
                    w.pack_forget()
                except tk.TclError:
                    pass

        if mode == "Captions" and hasattr(self, "caption_editor"):
            self.caption_editor.pack(fill="both", expand=True)
            container.content_widget = self.caption_editor
            self._set_caption_autosave_visible(True)
            self._set_prompt_autoload_visible(False)
        elif mode == "Prompt" and hasattr(self, "prompt_preview"):
            self.prompt_preview.pack(fill="both", expand=True)
            container.content_widget = self.prompt_preview
            self._set_caption_autosave_visible(False)
            self._set_prompt_autoload_visible(True)
            self.prompt_preview.sync_autoload_chrome()
        elif hasattr(self, "timeline_widget"):
            self.timeline_widget.pack(fill="both", expand=True)
            container.content_widget = self.timeline_widget
            self._set_caption_autosave_visible(False)
            self._set_prompt_autoload_visible(False)

    def _on_caption_autosave_toggled(self):
        if hasattr(self, "save_preferences"):
            try:
                self.save_preferences()
            except Exception:
                logging.debug("[Caption] Could not save autosave pref", exc_info=True)

    def _on_prompt_autoload_toggled(self):
        if hasattr(self, "prompt_preview") and self.prompt_preview is not None:
            try:
                self.prompt_preview.on_autoload_toggled()
            except Exception:
                logging.debug("[Prompt] autoload toggle failed", exc_info=True)
        if hasattr(self, "save_preferences"):
            try:
                self.save_preferences()
            except Exception:
                logging.debug("[Prompt] Could not save autoload pref", exc_info=True)

    def set_captions_mode_enabled(self, enabled=None, *, save_prefs=True, restore_mode=None):
        """
        Opt-in Captions + Prompt Preview UI (View → Enable Captions and Prompt Preview).
        When disabled, hide Timeline/Captions/Prompt switch and force Timeline content.
        """
        if enabled is None:
            var = getattr(self, "captions_mode_enabled_var", None)
            enabled = bool(var.get()) if var is not None else False
        else:
            enabled = bool(enabled)

        if hasattr(self, "captions_mode_enabled_var"):
            self.captions_mode_enabled_var.set(enabled)

        switch = getattr(self, "bottom_panel_switch", None)
        if switch is not None:
            try:
                if enabled:
                    if not switch.winfo_ismapped():
                        switch.pack(side="left", padx=(10, 0), pady=1)
                else:
                    switch.pack_forget()
            except tk.TclError:
                pass

        if not enabled:
            # Leave Captions/Prompt if active; hide mode checkboxes
            if getattr(self, "bottom_panel_mode", "Timeline") in ("Captions", "Prompt"):
                self.set_bottom_panel_mode("Timeline", save_prefs=False)
            else:
                self._set_caption_autosave_visible(False)
                self._set_prompt_autoload_visible(False)
            if getattr(self, "timeline_container", None) and hasattr(
                self.timeline_container, "title_label"
            ):
                try:
                    self.timeline_container.title_label.configure(text="Timeline")
                except Exception:
                    pass
        else:
            mode = restore_mode or getattr(self, "bottom_panel_mode", "Timeline")
            if mode not in ("Timeline", "Captions", "Prompt"):
                mode = "Timeline"
            self.set_bottom_panel_mode(mode, save_prefs=False)

        logging.info("[Captions] mode enabled=%s", enabled)
        tc = getattr(self, "timeline_container", None)
        if tc is not None and hasattr(tc, "sync_collapsed_proxy_chrome"):
            try:
                tc.sync_collapsed_proxy_chrome()
            except Exception:
                logging.debug("[Captions] proxy chrome sync failed", exc_info=True)
        if save_prefs and hasattr(self, "save_preferences"):
            try:
                self.save_preferences()
            except Exception:
                logging.debug("[Captions] Could not save enable pref", exc_info=True)

    def _set_caption_autosave_visible(self, visible: bool):
        check = getattr(self, "caption_autosave_check", None)
        if check is None:
            return
        try:
            if visible:
                if not check.winfo_ismapped():
                    check.pack(side="left", padx=(10, 0), pady=1)
            else:
                check.pack_forget()
        except tk.TclError:
            pass

    def _set_prompt_autoload_visible(self, visible: bool):
        check = getattr(self, "prompt_autoload_check", None)
        if check is None:
            return
        try:
            if visible:
                if not check.winfo_ismapped():
                    check.pack(side="left", padx=(10, 0), pady=1)
            else:
                check.pack_forget()
        except tk.TclError:
            pass

    def set_bottom_panel_mode(self, mode=None, *, save_prefs=True):
        """
        Switch the bottom panel between Timeline, Captions, and Prompt.
        ``mode`` may be passed by CTkSegmentedButton as the selected value.
        """
        if mode is None:
            mode = self.bottom_panel_mode_var.get() if hasattr(self, "bottom_panel_mode_var") else "Timeline"
        if mode not in ("Timeline", "Captions", "Prompt"):
            mode = "Timeline"

        # Captions/Prompt require opt-in (View → Enable Captions and Prompt Preview)
        captions_on = True
        if hasattr(self, "captions_mode_enabled_var"):
            try:
                captions_on = bool(self.captions_mode_enabled_var.get())
            except Exception:
                captions_on = False
        if mode in ("Captions", "Prompt") and not captions_on:
            mode = "Timeline"

        prev = getattr(self, "bottom_panel_mode", "Timeline")

        # Leaving Captions with unsaved edits — respect Autosave / prompt
        if prev == "Captions" and mode != "Captions" and hasattr(self, "caption_editor"):
            if not self.caption_editor.commit_before_leave():
                if hasattr(self, "bottom_panel_mode_var"):
                    self.bottom_panel_mode_var.set("Captions")
                self.bottom_panel_mode = "Captions"
                return

        self.bottom_panel_mode = mode
        if hasattr(self, "bottom_panel_mode_var"):
            self.bottom_panel_mode_var.set(mode)

        expanded = bool(
            getattr(self, "timeline_container", None)
            and self.timeline_container.expanded
        )

        self._pack_bottom_panel_content(mode)

        if mode == "Captions" and hasattr(self, "caption_editor"):
            self.caption_editor.load_for_path(
                getattr(self, "selected_file_path", None),
                commit_previous=(prev == "Captions"),
            )
            self.ShowTWidget = False
        elif mode == "Prompt" and hasattr(self, "prompt_preview"):
            self.prompt_preview.on_selection(
                getattr(self, "selected_file_path", None),
                selected_paths=self._captionable_selected_paths(),
            )
            self.ShowTWidget = False
        else:
            self.ShowTWidget = expanded

        logging.info("[BottomPanel] mode=%s ShowTWidget=%s", mode, self.ShowTWidget)
        # Keep header title in sync with active mode
        if getattr(self, "timeline_container", None) and hasattr(self.timeline_container, "title_label"):
            try:
                self.timeline_container.title_label.configure(text=mode)
            except Exception:
                pass
        # Collapsed proxy has its own title/switch chrome
        tc = getattr(self, "timeline_container", None)
        if tc is not None and hasattr(tc, "sync_collapsed_proxy_chrome"):
            try:
                tc.sync_collapsed_proxy_chrome()
            except Exception:
                logging.debug("[BottomPanel] proxy chrome sync failed", exc_info=True)
        # If the panel is already expanded, force a layout remount — mode switch during
        # startup/splitter restore often packs Captions into a 0-height slot.
        if tc is not None and getattr(tc, "expanded", False):
            self.after_idle(self._remount_bottom_panel_content)
            self.after(100, self._remount_bottom_panel_content)
            self.after(350, self._remount_bottom_panel_content)
        if save_prefs and hasattr(self, "save_preferences"):
            try:
                self.save_preferences()
            except Exception:
                logging.debug("[BottomPanel] Could not save preferences on mode switch", exc_info=True)

    def notify_caption_selection(self, file_path):
        """Called when thumbnail selection changes — refresh Captions/Prompt if active."""
        if not getattr(self, "captions_mode_enabled_var", None) or not self.captions_mode_enabled_var.get():
            return
        mode = getattr(self, "bottom_panel_mode", "Timeline")
        if mode == "Captions":
            if not hasattr(self, "caption_editor") or self.caption_editor is None:
                return
            self.caption_editor.load_for_path(file_path)
        elif mode == "Prompt":
            if not hasattr(self, "prompt_preview") or self.prompt_preview is None:
                return
            selected_paths = self._captionable_selected_paths()
            self.prompt_preview.on_selection(file_path, selected_paths=selected_paths)

    def _captionable_selected_paths(self) -> list[str]:
        """Ordered unique captionable paths from current thumbnail selection."""
        from caption_editor_widget import is_captionable_path

        out: list[str] = []
        seen: set[str] = set()
        for item in getattr(self, "selected_thumbnails", None) or []:
            try:
                path = item[0]
            except (TypeError, IndexError):
                continue
            if not is_captionable_path(path):
                continue
            try:
                key = os.path.normcase(os.path.normpath(path))
            except Exception:
                key = path
            if key in seen:
                continue
            seen.add(key)
            out.append(path)
        return out


    def toggle_infopanel_menu(self, save_prefs=True, *, from_view_menu=False):
        # No-op if panel container is missing
        if hasattr(self, "info_panel_container") and self.info_panel_container:
            self.info_panel_container.toggle_panel()
            self.show_infopanel_var.set(self.info_panel_container.expanded)
            if save_prefs:
                self.save_preferences()
            if from_view_menu:
                self._demo_toast("demo_infopanel")


    def toggle_timeline_menu(self, save_prefs=True, *, from_view_menu=False):
        """
        Toggles the timeline panel and updates the menu variable.
        Saves preferences only if 'save_prefs' is True.
        """
        if hasattr(self, "timeline_container"):
            self.timeline_container.toggle_panel()
            self.show_timeline_var.set(self.timeline_container.expanded)
            
            # Only save if explicitly told to (default is True)
            if save_prefs:
                self.save_preferences()  # unified save
            if from_view_menu:
                self._demo_toast("demo_timeline")
        

    def ensure_audio_devices_loaded(self) -> None:
        """Populate ``audio_devices`` once via sounddevice (PortAudio). Call from Preferences, not at startup."""
        if getattr(self, "_audio_devices_probe_done", False):
            return
        self._audio_devices_probe_done = True
        try:
            self.audio_devices = get_audio_devices()
        except Exception as exc:
            logging.error("[AudioDevice] enumeration failed: %s", exc, exc_info=True)
            self.audio_devices = []

    def change_thumbnail_size(self,size_option):
           

            width, height = map(int, size_option.split('x'))
            self.thumbnail_size = (width, height)
            logging.debug("Thumbnail size -> %s", self.thumbnail_size)
            
            self.display_thumbnails(self.current_directory, preserve_scroll=True)
            
    def change_wide_folder_size(self,size_option):
       

        width, height = map(int, size_option.split('x'))
        self.widefolder_size = (width, height)
        logging.debug("Wide folder size -> %s", self.widefolder_size)
        
        self.display_thumbnails(self.current_directory, preserve_scroll=True)
        

    def _guard_against_dropdown_clickthrough(self, ms: float = 650.0):
        """Call after toolbar combobox selection so stray mouse-up does not activate content below."""
        self._ignore_pointer_navigation_until = time.monotonic() + (ms / 1000.0)

    def _toolbar_combo_begin(self):
        """Cancel pending tree folder debounce + block stray clicks after dropdown closes."""
        self._guard_against_dropdown_clickthrough(650.0)
        if self._debounce_job is not None:
            try:
                self.after_cancel(self._debounce_job)
            except Exception:
                pass
            self._debounce_job = None

    def change_both_thumbnail_sizes(self, size_option):
        """
        Changes BOTH the regular thumbnail size AND the wide folder size
        simultaneously based on the selection from the main toolbar ComboBox,
        then refreshes the display.

        Args:
            size_option (str): The selected size string (e.g., "320x240").
        """
        self._toolbar_combo_begin()
        try:
            # Parse the selected size string into width and height
            width, height = map(int, size_option.split('x'))
            new_size_tuple = (width, height)

            # Flag to track if any size actually changed
            size_changed = False

            # Update regular thumbnail size if different
            if self.thumbnail_size != new_size_tuple:
                logging.info(f"Toolbar ComboBox: Changing REGULAR thumbnail size to: {new_size_tuple}")
                self.thumbnail_size = new_size_tuple
                size_changed = True

            # Update wide folder size if different
            if self.widefolder_size != new_size_tuple:
                logging.info(f"Toolbar ComboBox: Changing WIDE FOLDER size to: {new_size_tuple}")
                self.widefolder_size = new_size_tuple
                size_changed = True

            # Refresh the display only if at least one size was actually changed
            if size_changed:
                self.display_thumbnails(self.current_directory, preserve_scroll=True)
            else:
                logging.info(f"Toolbar ComboBox: Both sizes are already {new_size_tuple}. No refresh needed.")

            # Optionally save preferences if needed after size change
            # self.save_preferences() # Uncomment if you want to save immediately

        except ValueError:
            # Log an error if the size string is invalid
            logging.error(f"Invalid size format received: {size_option}. Expected 'widthxheight'.")
        except Exception as e:
            # Log any other unexpected errors
            logging.error(f"Error changing both thumbnail sizes: {e}", exc_info=True)


    def show_hover_info(self, event, path):
        """Show hover info for the specified file."""
        # Destroy any existing hover popups
        if self.hover_popup:
            self.hover_popup.destroy()

        self.hover_popup = tk.Toplevel(self)
        self.hover_popup.wm_overrideredirect(True)
        self.hover_popup.geometry(f"+{event.x_root + 10}+{event.y_root + 10}")
        self.hover_popup.configure(
            bg="#2b2b2b",                  # background behind the label
            highlightbackground="#777777", # border color
            highlightthickness=1           # border width
        )

        try:
            file_info = self.get_file_info(path)
            text_to_show = file_info
        except FileNotFoundError:
            text_to_show = f"File not found:\n{path}"

        self.hover_label = tk.Label(
            self.hover_popup,
            text=text_to_show,
            justify=tk.LEFT,
            anchor="w",
            bg="#2b2b2b",     # Dark background like in Unreal
            fg="#d0d0d0",     # Light gray text
            relief="solid",
            borderwidth=1,
            font=("Segoe UI", 9),
            padx=10,
            pady=6
        )
        self.hover_label.pack()


    def hide_hover_info(self):
        if self.hover_popup:
            self.hover_popup.destroy()
        self.hover_popup = None
    
    def get_file_info(self, path):
        file_name = os.path.basename(path)
        file_size = os.path.getsize(path)
        file_mtime = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(os.path.getmtime(path)))
        keywords = self.database.get_keywords(path)  # Retrieve the keywords from the database
        rating = self.database.get_rating(path)
        file_info = f"{file_name}\nSize: {file_size} bytes\nModified: {file_mtime}\nKeywords: {keywords} \nRating: {rating}"
        return file_info

    @staticmethod
    def _shorten_path_for_tooltip(path: str, max_len: int = 72) -> str:
        if len(path) <= max_len:
            return path
        head = max_len // 2 - 2
        tail = max_len - head - 3
        return f"{path[:head]}...{path[-tail:]}"

    def _resolve_clipboard_directory_info(self, *, check_unc: bool = True):
        """Resolve a directory path from clipboard (CF_HDROP file/folder or plain text)."""
        try:
            hdrop_paths = get_clipboard_file_paths()
        except Exception:
            hdrop_paths = []
        if hdrop_paths:
            hit = resolve_directory_path_info(
                hdrop_paths[0], allow_file_parent=True, check_unc=check_unc
            )
            if hit is not None:
                return hit, "hdrop"

        try:
            raw_text = self.clipboard_get()
        except tk.TclError:
            return None, "empty"
        except Exception:
            return None, "empty"

        hit = resolve_directory_path_info(
            raw_text, allow_file_parent=True, check_unc=check_unc
        )
        return hit, ("text" if hit is not None else "invalid")

    def _apply_quick_access_directory(self, hit) -> bool:
        target = hit.path
        logging.info("Opening directory from quick access: %s (from_file=%s)", target, hit.from_file)
        try:
            if getattr(self, "quick_access_combo", None) is not None:
                self.quick_access_combo.set(target)
        except Exception:
            pass
        self.display_thumbnails(target)
        self.current_directory = target
        self.select_current_folder_in_tree()
        if hit.from_file and hasattr(self, "_clipboard_status_flash"):
            self._clipboard_status_flash(
                f"Opened file's folder: {self._shorten_path_for_tooltip(target, 64)}",
                3000,
            )
        return True

    def _open_quick_access_directory(
        self,
        raw_path: str,
        *,
        allow_file_parent: bool = True,
        notify_invalid: bool = True,
    ) -> bool:
        hit = resolve_directory_path_info(
            raw_path, allow_file_parent=allow_file_parent, check_unc=True
        )
        if hit is None:
            if notify_invalid and hasattr(self, "_clipboard_status_flash"):
                preview = (raw_path or "").strip().splitlines()[0] if (raw_path or "").strip() else ""
                if preview:
                    preview = self._shorten_path_for_tooltip(preview, 60)
                    self._clipboard_status_flash(f"Folder not found: {preview}", 3500)
                else:
                    self._clipboard_status_flash("No valid folder path to open.", 3000)
            return False

        return self._apply_quick_access_directory(hit)

    def quick_access_selected(self, event=None):
        is_key_event = isinstance(event, tk.Event)
        if not is_key_event and time.monotonic() < getattr(
            self, "_ignore_pointer_navigation_until", 0.0
        ):
            return
        selected_path = event if isinstance(event, str) else self.quick_access_combo.get()
        logging.info(f"Selected path from quick access: {selected_path}")  # Debug info
        self._open_quick_access_directory(
            selected_path, allow_file_parent=True, notify_invalid=True
        )

    def paste_and_go_directory(self):
        """One-click Paste & Go: read clipboard (text or Explorer copy), clean path, and open."""
        hit, source = self._resolve_clipboard_directory_info(check_unc=True)
        if hit is None:
            if hasattr(self, "_clipboard_status_flash"):
                msg = (
                    "Clipboard is empty."
                    if source == "empty"
                    else "Clipboard does not contain a valid folder path."
                )
                self._clipboard_status_flash(msg, 3500)
            return
        self._apply_quick_access_directory(hit)

    def get_paste_dir_tooltip_text(self) -> str:
        """Dynamic tooltip preview showing the resolved folder currently on the clipboard."""
        hit, _ = self._resolve_clipboard_directory_info(check_unc=False)
        if hit is None:
            return "Paste & Go\nClipboard has no valid folder path"
        short = self._shorten_path_for_tooltip(hit.path, 72)
        if hit.unchecked_unc:
            return f"Paste & Go (network):\n{short}"
        if hit.from_file:
            return f"Paste & Go (file's folder):\n{short}"
        return f"Paste & Go:\n{short}"
            
  
        
    def add_to_recent_directories(self, path):
        """Record a folder as most-recent (list end). Dedupes by normalized path."""
        if not path or not isinstance(path, str):
            return
        if path.startswith("virtual_library://"):
            return
        try:
            if not os.path.isdir(path):
                return
            path = os.path.normpath(path)
        except Exception:
            return

        logging.info(f"add_to_recent_directories PATH: {path}")

        want = os.path.normcase(path)
        self.recent_directories = [
            p
            for p in self.recent_directories
            if os.path.normcase(os.path.normpath(str(p))) != want
        ]
        self.recent_directories.append(path)

        limit = getattr(self, "quick_acces_history", 15) or 15
        while len(self.recent_directories) > limit:
            removed_path = self.recent_directories.pop(0)
            logging.info(f"Removed oldest entry from recent directories: {removed_path}")

        if getattr(self, "quick_access_combo", None) is not None:
            try:
                self.update_quick_access_combo(path)
            except Exception:
                logging.debug("update_quick_access_combo failed", exc_info=True)

    def update_quick_access_combo(self, path):
        # Display recent_directories in reverse order, so newest entries appear at the top
        self.quick_access_combo.configure(values=self.recent_directories[::-1])

        # Set the selected path directly (current_directory may not be updated yet at this point)
        self.quick_access_combo.set(path)
        logging.info(f"Quick access updated with path: {path}")  # Debug info


    def exit_program(self):
        """File → Exit — same path as window X / Alt+F4."""
        self.on_closing()

    def _active_close_jobs(self) -> list[str]:
        """Background jobs that would be aborted if the app exits now."""
        jobs: list[str] = []
        if getattr(self, "_batch_convert_running", False):
            jobs.append("Batch Convert")
        if getattr(self, "_birefnet_batch_running", False):
            jobs.append("Remove Background")
        if getattr(self, "_upscale_batch_running", False):
            jobs.append("Upscale")
        if getattr(self, "_fast_upscale_batch_running", False):
            jobs.append("Upscale")
        if getattr(self, "_rife_batch_running", False):
            jobs.append("RIFE")
        return jobs

    def on_closing(self):
        if getattr(self, "_closing_in_progress", False):
            return

        jobs = self._active_close_jobs()
        if jobs:
            msg = (
                "Exit Vibe Player?\n\n"
                f"Still running: {', '.join(jobs)}.\n"
                "Exiting will stop it."
            )
        else:
            msg = "Exit Vibe Player?"
        try:
            self.universal_dialog(
                title="Exit",
                message=msg,
                confirm_callback=self._finish_closing,
                confirm_text="Exit",
                cancel_text="Cancel",
            )
        except Exception:
            # If the dialog fails, do not exit — safer than closing hard.
            logging.debug("exit confirm dialog failed", exc_info=True)

    def _finish_closing(self):
        """Exit confirmed — continue after the dark dialog finishes closing."""
        if getattr(self, "_closing_in_progress", False):
            return
        try:
            self.after(10, self._proceed_close_after_confirm)
        except Exception:
            self._proceed_close_after_confirm()

    def _proceed_close_after_confirm(self):
        if getattr(self, "_closing_in_progress", False):
            return

        # Unsaved captions (Autosave / Yes-No-Cancel) before teardown.
        try:
            editor = getattr(self, "caption_editor", None)
            if editor is not None and hasattr(editor, "commit_before_leave"):
                if not editor.commit_before_leave():
                    return
        except Exception:
            logging.debug("caption commit on close failed", exc_info=True)

        self._closing_in_progress = True
        self._teardown_and_destroy()

    def _teardown_and_destroy(self):
        try:
            from ui_hang_watchdog import stop as _stop_ui_hang_watchdog

            _stop_ui_hang_watchdog()
        except Exception:
            pass
        try:
            self.stop_directory_watcher()
        except Exception:
            pass
        try:
            if hasattr(self, "capture_current_folder_scroll"):
                self.capture_current_folder_scroll()
            save_folder_scroll_state(
                getattr(self, "folder_scroll_positions", {}),
                SCROLL_STATE_FILE,
            )
        except Exception:
            logging.debug("[ScrollState] save on close failed", exc_info=True)
        try:
            # Always persist the folder currently on screen (thumb nav may not
            # have gone through the tree, which previously was the only recent writer).
            cd = getattr(self, "current_directory", None)
            if cd:
                self.add_to_recent_directories(cd)
        except Exception:
            logging.debug("ensure current_directory in recent on close failed", exc_info=True)
        save_recent_directories(self.settings_file, self.recent_directories)
        save_folder_favorites(getattr(self, "folder_favorites", []), FAVORITES_FILE)
        self.save_preferences()  # unified save
        try:
            setattr(self, "stop_requested", True)
        except Exception:
            pass
        try:
            from spandrel_worker_host import shutdown_spandrel_worker_host

            shutdown_spandrel_worker_host()
        except Exception:
            logging.debug("[Spandrel] worker shutdown on close failed", exc_info=True)
        try:
            from seedvr2_worker_host import shutdown_seedvr2_worker_host

            shutdown_seedvr2_worker_host()
        except Exception:
            logging.debug("[SeedVR2] worker shutdown on close failed", exc_info=True)
        try:
            meta_ex = getattr(self, "_meta_probe_executor", None)
            if meta_ex is not None:
                meta_ex.shutdown(wait=False, cancel_futures=True)
        except Exception:
            logging.debug("[VGrid] metadata probe executor shutdown failed", exc_info=True)

        self.destroy()

    def catalog_file_info(self, file_path):
        filename = os.path.basename(file_path)
        try:
            w, h = get_pil_image_size(file_path)
            resolution = f"{w}x{h}"
        except:
            resolution = "N/A"
        self.db.insert_file(filename, resolution)
        logging.info(f"Cataloged {filename} with resolution {resolution}")

    def pad_label(self, s: str, n: int = 1) -> str:
        """Return label padded on the left to increase gap between icon and text."""
        # non-breaking spaces keep consistent visual gap
        return ("\u00A0" * n) + s



    def _query_drive_volume_labels(self, drives=None) -> dict[str, str]:
        """Query Win32 volume labels once per drive for populate_tree()."""
        labels: dict[str, str] = {}
        if win32api is None:
            return labels
        if drives is None:
            drives = self.get_available_drives()
        for drive in drives:
            try:
                labels[drive] = str(win32api.GetVolumeInformation(drive)[0] or "")
            except Exception:
                # Optical or unready drives can raise here.
                labels[drive] = ""
        return labels

    def populate_tree(self):
        # Ensure tree is populated first
        existing_children = self.tree.get_children("")
        first_item = existing_children[0] if existing_children else None
        if first_item:
            self.tree.focus(first_item)
            self.tree.selection_set(first_item)

        # Track existing root paths so repeated populate_tree() calls (e.g.
        # refresh_tree_view fallback) never insert duplicate top-level nodes.
        existing_roots: set[str] = set()
        for child_id in existing_children:
            vals = self.tree.item(child_id, "values")
            if vals and vals[0]:
                existing_roots.add(os.path.normcase(os.path.normpath(str(vals[0]))))

        user_profile = os.path.expanduser("~")
        special_folders = {
            "Desktop": os.path.join(user_profile, "Desktop"),
            "Downloads": os.path.join(user_profile, "Downloads"),
            "Documents": os.path.join(user_profile, "Documents"),
            "Pictures": os.path.join(user_profile, "Pictures"),
            "Videos": os.path.join(user_profile, "Videos"),
        }

        # Query drive list and Win32 volume labels once for both Google Drive
        # detection and drive filtering so we do not hit GetVolumeInformation twice.
        drives = self.get_available_drives()
        drive_volumes = self._query_drive_volume_labels(drives)

        # Try to locate Google Drive and add it to the list
        gdrive_path = self.find_google_drive_path(drive_volumes=drive_volumes)
        if gdrive_path:
            special_folders["Google Drive"] = gdrive_path

        # Insert special folders; each process_directory call is deferred via
        # after(0, ...) so the Tk event loop can paint each node before
        # continuing — keeps the UI responsive while the tree is built.
        for name, path in special_folders.items():
            if os.path.exists(path):
                norm_path = os.path.normcase(os.path.normpath(path))
                if norm_path in existing_roots:
                    continue
                existing_roots.add(norm_path)

                icon = self.folder_treeicon
                if name == "Google Drive":
                    icon = self.google_icon
                elif name == "Desktop":
                    icon = self.desktop_icon
                elif name == "Downloads":
                    icon = self.downloads_icon
                elif name == "Documents":
                    icon = self.documents_icon
                elif name == "Pictures":
                    icon = self.pictures_icon
                elif name == "Videos":
                    icon = self.videos_icon
                else:
                    icon = self.folder_treeicon  # fallback

                path_hash = self.get_path_hash(path)
                root_node = self._tree_insert('', 'end', text=self.pad_label(name), image=icon, open=False, values=(path, path_hash))
                # Defer sub-directory scan so the node appears in the UI immediately
                self.after(0, lambda rn=root_node, p=path: self.process_directory(rn, p))

        for drive in drives:
            # Skip any drive that is actually Google Drive (already added above)
            if "google drive" in drive_volumes.get(drive, "").lower():
                continue

            if os.path.exists(drive):
                norm_drive = os.path.normcase(os.path.normpath(drive))
                if norm_drive in existing_roots:
                    continue
                existing_roots.add(norm_drive)

                path_hash = self.get_path_hash(drive)
                root_node = self._tree_insert('', 'end', text=self.pad_label(drive), image=self.hdd_icon, open=False, values=(drive, path_hash))
                # Defer sub-directory scan so each drive node appears immediately
                self.after(0, lambda rn=root_node, d=drive: self.process_directory(rn, d))
        


    def find_google_drive_path(self, drive_volumes: dict[str, str] | None = None):
        # Method 1: virtual drive letter (most common; Windows only)
        if drive_volumes is not None:
            for drive, volume_name in drive_volumes.items():
                if "google drive" in (volume_name or "").lower():
                    return os.path.join(drive, "My Drive")
        elif win32api is not None:
            for drive in self.get_available_drives():
                try:
                    volume_name = win32api.GetVolumeInformation(drive)[0]
                    if "google drive" in volume_name.lower():
                        # Found drive — return its root folder
                        return os.path.join(drive, "My Drive")
                except Exception:
                    # Some drives (e.g. empty DVD) can raise
                    continue

        # Method 2: standard folder under user profile (older client)
        user_profile = os.path.expanduser("~")
        potential_path = os.path.join(user_profile, "Google Drive")
        if os.path.exists(potential_path):
            return potential_path
            
        return None  # Google Drive not found


    def process_directory(self, parent, path):
        """
        Populates the given parent node with its subdirectories.
        Fetches directory contents and sorts them case-insensitively
        to ensure consistency with the grid view sorting.
        """
        started = time.perf_counter()
        # Normalize path and ensure it's a directory
        path = os.path.normcase(os.path.normpath(path))

        if not os.path.isdir(path):
            logging.info(f"[SKIP] {path} is not a directory.")
            # Open nodes must not keep a blank dummy row if the path vanished.
            self._purge_tree_dummy_children(parent)
            return

        if path.startswith("virtual_library://"):
            logging.info(f"[SKIP] {path} is virtual, ignoring.")
            return

        try:
            logging.debug("[TreeProcess] START scandir path=%s parent=%s", path, parent)
            # scandir + DirEntry.is_dir(): do not os.path.isdir() every PNG in huge
            # ComfyUI folders (that froze the UI thread on folder open/tree sync).
            with os.scandir(path) as scan:
                dir_entries = [e for e in scan if e.is_dir(follow_symlinks=False)]
            dir_entries.sort(key=lambda e: e.name.lower())
            logging.debug(
                "[TreeProcess] DONE scandir path=%s subdirs=%d elapsed=%.3fs",
                path,
                len(dir_entries),
                time.perf_counter() - started,
            )
        except Exception as e:
            logging.info(f"[ERROR] Cannot list directory: {path} → {e}")
            # Still drop the placeholder so an open folder does not show a 1-row gap.
            self._purge_tree_dummy_children(parent)
            return

        try:
            valid_subdirs = {
                os.path.normcase(os.path.normpath(e.path)): e.name for e in dir_entries
            }

            # Remove stale dummy placeholder rows under the currently opened parent.
            self._purge_tree_dummy_children(parent)

            # Drop tree nodes for subfolders removed/renamed outside the app.
            for child in list(self.tree.get_children(parent)):
                vals = self.tree.item(child, 'values')
                if not vals or not vals[0]:
                    continue
                child_path = vals[0]
                if child_path == 'dummy':
                    continue
                if str(child_path).startswith('virtual_library://'):
                    continue
                normalized_child = os.path.normcase(os.path.normpath(child_path))
                if normalized_child not in valid_subdirs:
                    self.tree.delete(child)

            existing_paths = {
                os.path.normcase(self.tree.item(child, 'values')[0])
                for child in self.tree.get_children(parent)
                if self.tree.item(child, 'values')
            }

            for full_path, name in valid_subdirs.items():
                if full_path in existing_paths:
                    continue
                is_cached = self.database.is_folder_cached(full_path)
                icon = self.folder_treeicon_green if is_cached else self.folder_treeicon
                path_hash = self.get_path_hash(full_path)

                node = self._tree_insert(
                    parent,
                    'end',
                    text=self.pad_label(name),
                    image=icon,
                    open=False,
                    values=(full_path, path_hash),
                )

                # Always insert a dummy so the expand chevron appears. Do NOT
                # scandir each child here — folders full of media (no / late
                # subdirs) freeze the UI thread for seconds (see TreeProcess SLOW).
                # Opening the node runs process_directory, which removes the dummy
                # and fills real children (or leaves the folder empty).
                if not self.tree.get_children(node):
                    self.tree.insert(node, 'end', text='', values=('dummy',))

            elapsed = time.perf_counter() - started
            if elapsed >= 0.20:
                logging.info(
                    "[TreeProcess] SLOW path=%s subdirs=%d children=%d elapsed=%.3fs",
                    path,
                    len(dir_entries),
                    len(self.tree.get_children(parent)),
                    elapsed,
                )

        except Exception as e:
            logging.error(f"Unexpected error in process_directory for {path}: {e}")


    def get_path_hash(self, path):
        """Generate a consistent hash for a file or folder path."""
        normalized_path = os.path.normcase(os.path.abspath(path))  # Normalize path
        return hashlib.md5(normalized_path.encode('utf-8')).hexdigest()


    # when we want to refresh tree from thumbnail window we need to get path.. 
    def get_selected_thumbnail_path(self, event):
        canvas_item = self.scrollable_frame.winfo_containing(event.x_root, event.y_root)
        if canvas_item:
            for video_file in self.video_files:
                if video_file['path'] == canvas_item.find_withtag("current")[0]:
                    logging.info(f"get_selected_thumbnail_path: {video_file['path']}")
                    return video_file['path']
        return None


    def _on_info_panel_tab_changed(self):
        """Called when the user switches tabs in the info panel.
        Triggers video info extraction if the Video tab becomes active."""
        if not getattr(self, "info_panel", None):
            return
        active_tab = self.info_panel.tabs.get()
        if active_tab == "Video":
            file_path = getattr(self, "selected_file_path", None)
            if file_path and file_path.lower().endswith(VIDEO_FORMATS):
                self.update_video_info_if_tab_active(file_path)

    def update_video_info_if_tab_active(self, file_path):
        """Extract video info only if 'Video' tab in info panel is active.
        MediaInfo.parse() runs in a background thread so it does not block the UI."""
        if not getattr(self, "info_panel", None):
            return
        active_tab = self.info_panel.tabs.get()
        if active_tab != "Video":
            return
        if not file_path.lower().endswith(VIDEO_FORMATS):
            return

        from utils import extract_video_info

        # Reset fields to '?' so user sees we are loading
        self.info_panel.reset_video_tab()

        def _extract_in_bg():
            video_info = extract_video_info(file_path)

            def _apply():
                current_path = getattr(self, "selected_file_path", None)
                if current_path and (
                    os.path.normcase(os.path.abspath(current_path))
                    != os.path.normcase(os.path.abspath(file_path))
                ):
                    return

                # Update the cache
                if hasattr(self, "metadata_cache"):
                    if file_path in self.metadata_cache:
                        self.metadata_cache[file_path].update(video_info)
                    else:
                        self.metadata_cache[file_path] = video_info

                db_update = {}
                if video_info.get("width") and video_info.get("height"):
                    db_update["width"] = video_info["width"]
                    db_update["height"] = video_info["height"]
                if video_info.get("duration"):
                    db_update["duration"] = video_info["duration"]
                if db_update:
                    try:
                        self.database.update_file_metadata(file_path, **db_update)
                    except Exception as e:
                        logging.debug("[InfoPanel] Failed to persist video info for %s: %s", file_path, e)

                # Update the Video tab in the info panel
                if self.info_panel:
                    self.info_panel.update_video_tab(video_info)

            self.after(0, _apply)

        self._submit_panel_info_io(_extract_in_bg)

    def on_thumbnail_enter_key(self, event):
        logging.info("[DEBUG] ENTER pressed on thumbnail")
        file_path = self._primary_path_for_file_clipboard()
        if not file_path or os.path.isdir(file_path):
            logging.info("[DEBUG] No file selected or is a folder, not opening player.")
            return

        # Stop preview in InfoPanel (non-blocking; file stays on disk)
        try:
            if hasattr(self, "info_panel") and self.info_panel is not None:
                if hasattr(self.info_panel, "stop_video_preview"):
                    self.info_panel.stop_video_preview(wait=False)
                elif hasattr(self.info_panel, "preview_player") and self.info_panel.preview_player:
                    self.info_panel.preview_player.stop_video()
                logging.info("[DEBUG] Preview player stopped before opening main player.")
        except Exception as e:
            logging.info("[DEBUG] Failed to stop preview player before player open: %s", e)

        # Branch by file type
        ext = os.path.splitext(file_path)[1].lower()
        if ext in IMAGE_FORMATS or file_path.lower().endswith(IMAGE_FORMATS):
            self.open_image_viewer(file_path, os.path.basename(file_path))
        elif ext in VIDEO_FORMATS or file_path.lower().endswith(VIDEO_FORMATS):
            self.play_video_selection(file_path)
        else:
            logging.info("[DEBUG] Unsupported file type for ENTER.")


    def detect_canvas_click(self, event):
        widget1 = event.widget
        logging.info(f"Widget: {widget1}, Type: {type(widget1)}, ID: {widget1.winfo_id()}")
        # Widget under cursor at click position
        widget = event.widget.winfo_containing(event.x_root, event.y_root)
        # Not a thumbnail or its child:
        if not hasattr(widget, "file_path"):
            logging.info("[DEBUG] Clicked empty canvas, stopping preview.")
            self.stop_preview(wait=False)
            # (Optional: clear all thumbnail selection)
            # self.clear_selection()

    def _suspend_preview_for_main_player(self):
        """Stop preview and cancel debounced loads while the standalone player is open."""
        if hasattr(self, "_preview_timer") and self._preview_timer:
            try:
                self.after_cancel(self._preview_timer)
            except Exception:
                pass
            self._preview_timer = None
        if hasattr(self, "info_panel") and self.info_panel is not None:
            if hasattr(self.info_panel, "cancel_pending_preview"):
                self.info_panel.cancel_pending_preview()
        self.stop_preview(wait=False)

    def stop_preview(self, *, wait: bool = True):
        """
        Note: Safely stops any running preview (video or image).
        It first checks if the necessary objects exist and are not None before
        attempting to perform any actions on them.
        ``wait=False`` avoids blocking the UI thread on libVLC stop during navigation.
        """
        # First, a safety check to ensure the info_panel itself exists.
        if not hasattr(self, "info_panel") or self.info_panel is None:
            return  # Exit the function if there is no info_panel to work with.

        if hasattr(self.info_panel, "cancel_pending_preview"):
            try:
                self.info_panel.cancel_pending_preview()
            except Exception:
                pass

        # --- Safely handle the VIDEO preview ---
        # We check if the 'preview_player' attribute exists AND its value is not None.
        if hasattr(self.info_panel, "preview_player") and self.info_panel.preview_player is not None:
            try:
                if hasattr(self.info_panel, "stop_video_preview"):
                    self.info_panel.stop_video_preview(wait=wait)
                else:
                    self.info_panel.preview_player.stop_video()
                logging.info("Video preview stopped successfully.")
            except Exception as e:
                # Correctly log any unexpected errors using an f-string.
                logging.warning(f"An error occurred while stopping the video preview: {e}")

        # --- Safely handle the IMAGE preview ---
        # We do the same check for the image canvas.
        if hasattr(self.info_panel, "preview_canvas") and self.info_panel.preview_canvas is not None:
            try:
                # In Tkinter, it's possible for a widget to be destroyed but the attribute
                # still exists. We add an extra check for that.
                if self.info_panel.preview_canvas.winfo_exists():
                    self.info_panel.preview_canvas.destroy()
                    logging.info("Image preview canvas destroyed.")
                # Set the attribute to None to keep the state clean.
                self.info_panel.preview_canvas = None
            except Exception as e:
                # Correctly log any unexpected errors using an f-string.
                logging.warning(f"An error occurred while destroying the image preview: {e}")
        # Drop PhotoImage / PIL refs so Windows can move/delete the previewed file.
        if hasattr(self.info_panel, "_stop_preview_image_animation"):
            try:
                self.info_panel._stop_preview_image_animation()
            except Exception:
                pass
        if hasattr(self.info_panel, "preview_image_tk"):
            self.info_panel.preview_image_tk = None


    def _mark_menu_interaction(self):
        """
        Records the timestamp of the last menu interaction to prevent accidental clicks on background elements.
        """
 
        self._last_menu_interaction_time = time.time()
        active_video = getattr(self, "current_video_window", None) or getattr(self, "active_player", None)
        suppress_click = getattr(active_video, "_suppress_global_click_toggle", None)
        if callable(suppress_click):
            suppress_click(0.6)

    def _focus_back_after_dialog(self):
        """Return focus to main window after a dialog (keyword, etc.) closes."""
        try:
            self.lift()  # bring to front
            self.focus_force()
            self._last_menu_interaction_time = 0  # reset guard so first click isn't blocked
            self._restore_selection_visual()  # re-apply selection border (lost after refresh)
            logging.info("[Focus] Main window focus restored after dialog close.")
        except Exception as e:
            logging.info(f"[Focus] _focus_back_after_dialog failed: {e}")

    def _focus_video_window_after_dialog(self):
        """Return focus to currently opened video window after keyword dialog."""
        try:
            player = getattr(self, "current_video_window", None)
            vw = getattr(player, "video_window", None)
            if vw is not None and vw.winfo_exists():
                # Bring player window back above main app after dialog closes.
                try:
                    keep_topmost = getattr(player, "_keep_player_window_topmost", None)
                    if callable(keep_topmost):
                        keep_topmost()
                    else:
                        vw.attributes("-topmost", True)
                except Exception:
                    pass
                vw.lift()
                vw.focus_force()
                self._last_menu_interaction_time = 0
                logging.info("[Focus] Video window focus restored after dialog close.")
                return
        except Exception as e:
            logging.info(f"[Focus] _focus_video_window_after_dialog failed: {e}")
        self._focus_back_after_dialog()

    def _restore_selection_visual(self):
        """Re-apply selection border to all selected thumbnails. Call after refresh replaces a thumbnail."""
        if not self.selected_thumbnails:
            return
        self._prev_selected_indices = set()  # force full re-apply
        self.update_thumbnail_selection()

    def _close_remove_keyword_window(self):
        """Close remove-keyword dialog and return focus to main window."""
        if hasattr(self, "remove_keyword_window") and self.remove_keyword_window.winfo_exists():
            self.remove_keyword_window.destroy()
        self.after(150, self._focus_back_after_dialog)


    def on_thumbnail_click(self, event, file_path):
        """
        Main thumbnail click handler: single/double click or folder vs file.
        """

        # Guard check: skip if menu was recently interacted with (within 200ms)
        if time.time() - self._last_menu_interaction_time < 0.2:
            return

        # Double-Button-1 already opened the file; ignore the trailing ButtonRelease-1.
        if getattr(self, "_thumb_double_click_consumed", False):
            self._thumb_double_click_consumed = False
            for attr in ("_preview_timer", "_click_timer"):
                job = getattr(self, attr, None)
                if job is not None:
                    try:
                        self.after_cancel(job)
                    except (tk.TclError, ValueError):
                        pass
                    setattr(self, attr, None)
            return

        # After a real DnD drag, ButtonRelease still fires — must NOT schedule preview
        # of a path that may already have been moved (native crash / stale PIL load).
        if getattr(self, "_dnd_drag_happened", False):
            for attr in ("_preview_timer", "_click_timer"):
                job = getattr(self, attr, None)
                if job is not None:
                    try:
                        self.after_cancel(job)
                    except (tk.TclError, ValueError):
                        pass
                    setattr(self, attr, None)
            self._dnd_drag_happened = False
            return

        # Detect double-click BEFORE collapsing multi-selection — otherwise Play
        # only sees the clicked thumb and never builds a playlist.
        now = int(time.time() * 1000)
        if self._last_click_time and (now - self._last_click_time < self._click_interval):
            if self._click_timer:
                try:
                    self.after_cancel(self._click_timer)
                except (tk.TclError, ValueError):
                    pass
                self._click_timer = None
            self._last_click_time = 0
            self._handle_thumbnail_double_click(file_path)
            return

        # After Ctrl+A (etc.), ButtonPress skipped select on an already-selected cell so DnD can keep
        # multi-selection; on release without a real drag, collapse to the clicked thumb.
        # Use modifiers from Button-1 press (on_thumb_click / select_range), not from release:
        # Windows often clears Ctrl/Shift in the ButtonRelease-1 state after Ctrl+click, which
        # wrongly triggered collapse and left only one item selected before Delete.
        if len(self.selected_thumbnails) > 1:
            press_shift = getattr(self, "_thumb_last_press_shift", False)
            press_ctrl = getattr(self, "_thumb_last_press_ctrl", False)
            if not press_shift and not press_ctrl:
                try:
                    nfp = os.path.normcase(os.path.normpath(file_path))
                    idx = next(
                        i
                        for i, vf in enumerate(self.video_files)
                        if os.path.normcase(os.path.normpath(vf.get("path", ""))) == nfp
                    )
                except StopIteration:
                    idx = None
                if idx is not None:
                    sel_idx = {
                        t[2]
                        for t in self.selected_thumbnails
                        if isinstance(t, (list, tuple)) and len(t) > 2
                    }
                    if idx in sel_idx:
                        self.select_thumbnail(
                            idx,
                            shift=False,
                            ctrl=False,
                            trigger_preview=False,
                        )

        # Folder navigation is Double-click → display_thumbnails. Do not change
        # current_directory or expand the tree on single-click (freezes on huge dirs).
        is_folder = False
        if file_path:
            try:
                info = self.thumbnail_labels.get(file_path)
                if isinstance(info, dict) and info.get("index") is not None:
                    vi = self.video_files[info["index"]] if info["index"] < len(self.video_files) else None
                    if vi and os.path.normcase(os.path.normpath(vi.get("path", ""))) == os.path.normcase(os.path.normpath(file_path)):
                        is_folder = bool(vi.get("is_folder"))
                if not is_folder:
                    # VG wide slots store path on the widget
                    is_folder = bool(getattr(event.widget, "is_folder", False)) if event is not None else False
                if not is_folder:
                    nfp = os.path.normcase(os.path.normpath(file_path))
                    is_folder = any(
                        vf.get("is_folder")
                        and os.path.normcase(os.path.normpath(vf.get("path", ""))) == nfp
                        for vf in (self.video_files or [])
                    )
            except Exception:
                is_folder = False
        if is_folder:
            return

        now = int(time.time() * 1000)

        # --- MULTI-TIMELINE SWITCH ---
        # selected_thumbnails is already updated from on_thumb_click (Button press)
        if self.preview_on and self.info_panel:
            strips_mode = getattr(self.info_panel, "preview_mode_var", None)
            is_strips = strips_mode and strips_mode.get() == "Strips"
            selected_video_paths = [
                p for p, _, _ in self.selected_thumbnails
                if p.lower().endswith(VIDEO_FORMATS)
            ]
            logging.info(
                "[MultiTimeline] is_strips=%s  sel_count=%d  ShowTWidget=%s  "
                "has_tw=%s  tw_viewable=%s  file=%s",
                is_strips, len(selected_video_paths),
                getattr(self, "ShowTWidget", "?"),
                hasattr(self, "timeline_widget"),
                self.timeline_widget.winfo_viewable() if hasattr(self, "timeline_widget") else "N/A",
                os.path.basename(file_path),
            )
            if len(selected_video_paths) > 1 or (is_strips and selected_video_paths):
                # Multi-select always → strips; single in Strips mode → strips too
                if self._click_timer:
                    self.after_cancel(self._click_timer)
                    self._click_timer = None
                self._last_click_time = now
                self._show_multi_timeline(selected_video_paths)
                # Update bottom timeline widget for multi/strips — shows last-clicked video
                if hasattr(self, "timeline_widget") and file_path.lower().endswith(VIDEO_FORMATS):
                    tw = self.timeline_widget
                    logging.info(
                        "[MultiTimeline] TW update attempt: ShowTWidget=%s  viewable=%s  exists=%s",
                        self.ShowTWidget, tw.winfo_viewable(), tw.winfo_exists(),
                    )
                    if self.ShowTWidget and tw.winfo_exists():
                        tw.load_thumbnails(video_path=file_path)
                        tw.redraw_timeline()
                        logging.info("[MultiTimeline] TW updated OK for %s", os.path.basename(file_path))
                return
            else:
                # Back to single Video mode — restore normal panel
                if not is_strips:
                    self._show_single_preview()

        # Single-click logic (deferred)
        self._last_click_time = now
        if self._click_timer:
            self.after_cancel(self._click_timer)
        
        # Schedule single-click handler after a short delay
        self._click_timer = self.after(
            self._click_interval, 
            lambda: self._handle_thumbnail_single_click(file_path)
        )

    def _handle_thumbnail_single_click(self, file_path):
            """
            Single-click: preview and GUI updates.
            Debounced so rapid browsing does not run heavy VLC/timeline work per item.
            """
            self._click_timer = None
            
            # Cancel any pending preview if user clicked elsewhere quickly
            if hasattr(self, '_preview_timer') and self._preview_timer:
                self.after_cancel(self._preview_timer)
                self._preview_timer = None

            def load_heavy_preview():
                self._preview_timer = None  # timer fired, clear handle
                if getattr(self, "current_video_window", None) is not None or getattr(
                    self, "_preview_blocked", False
                ):
                    return

                if self.info_panel and hasattr(self.info_panel, "cancel_pending_preview"):
                    try:
                        self.info_panel.cancel_pending_preview()
                    except Exception:
                        pass

                # Stale timer after folder change / deleted ComfyUI output
                try:
                    if not os.path.isfile(file_path):
                        logging.info(
                            "[Preview] Skip missing file: %s", os.path.basename(file_path)
                        )
                        return
                except OSError:
                    return

                is_video = file_path.lower().endswith(VIDEO_FORMATS)
                is_image = file_path.lower().endswith(IMAGE_FORMATS)

                if is_video:
                    can_preview, preview_reason = self._can_attempt_video_playback(
                        file_path, for_preview=True
                    )
                    if not can_preview:
                        if hasattr(self, "status_bar") and self.status_bar:
                            self.status_bar.set_action_message(
                                preview_reason or "Video preview blocked.",
                                color="#ff6b6b",
                            )
                            self.after(4500, self.status_bar.clear_action_message)
                        return

                    logging.info(f"[DEBUG] Checking timeline conditions: ShowTWidget={self.ShowTWidget}, Has timeline_widget={hasattr(self, 'timeline_widget')}")

                    # B) Timeline widget first — no MediaInfo/VLC wait
                    if self.ShowTWidget and hasattr(self, "timeline_widget") and self.timeline_widget.winfo_viewable():
                        self.timeline_widget.load_thumbnails(video_path=file_path)
                        self.timeline_widget.redraw_timeline()

                    # A) InfoPanel Preview
                    if self.preview_on and self.info_panel:
                        self.update_video_info_if_tab_active(file_path)

                        auto_play_preview = (
                            self.info_panel.preview_auto_play_var.get()
                            if hasattr(self.info_panel, "preview_auto_play_var")
                            else True
                        )

                        if auto_play_preview:
                            # Standard path: VLC player
                            self.ensure_preview_player()
                            self.info_panel.preview_player.video_path = file_path
                            self.info_panel.start_video_preview(file_path)
                            self.active_player = self.info_panel.preview_player
                        else:
                            # Fast path: show cached thumbnail frame, skip VLC entirely
                            if hasattr(self.info_panel, "preview_player") and self.info_panel.preview_player:
                                try:
                                    self.info_panel.preview_player.stop_video()
                                except Exception:
                                    pass
                            thumb_path = self._get_cached_thumb_path(file_path)
                            if thumb_path and os.path.exists(thumb_path):
                                self.info_panel.show_image_preview(thumb_path)
                            else:
                                # Extract via PreviewIO — never Thread.start on the click path
                                # (Tk Font.__del__ + Thread.start deadlocks the UI).
                                from file_operations import create_video_thumbnail
                                def _extract_and_show():
                                    create_video_thumbnail(
                                        file_path,
                                        self.thumbnail_size,
                                        self.thumbnail_format,
                                        self.capture_method_var.get(),
                                        thumbnail_time=self.calculate_thumbnail_time(file_path),
                                        cache_enabled=self.cache_enabled,
                                        overwrite=False,
                                        cache_dir=self.thumbnail_cache_path,
                                        database=self.database,
                                    )
                                    p = self._get_cached_thumb_path(file_path)
                                    if p and os.path.exists(p):
                                        self.after(0, lambda: self.info_panel.show_image_preview(p))
                                self.info_panel._submit_preview_io(_extract_and_show)

                elif is_image:
                    self.info_panel.show_image_preview(file_path)

            # Run after 200 ms debounce (wait until rapid browsing stops)
            self._preview_timer = self.after(200, load_heavy_preview)


    def _handle_thumbnail_double_click(self, file_path):
        """
        Note: Handles the logic for a double-click event: opening the file.
        """
        if not file_path:
            return

        # Cancel deferred single-click / preview from the first click of the pair.
        for attr in ("_preview_timer", "_click_timer"):
            job = getattr(self, attr, None)
            if job is not None:
                try:
                    self.after_cancel(job)
                except (tk.TclError, ValueError):
                    pass
                setattr(self, attr, None)
        self._last_click_time = 0
        # Swallow the ButtonRelease that follows <Double-Button-1>, and block a
        # same-gesture OLE drag from stealing the click (esp. virtual grid).
        self._thumb_double_click_consumed = True
        self._dnd_drag_happened = False

        is_video = file_path.lower().endswith(VIDEO_FORMATS)
        is_image = file_path.lower().endswith(IMAGE_FORMATS)

        # Safely stop any running preview before opening the main player (non-blocking).
        if hasattr(self, "info_panel") and self.info_panel is not None:
            try:
                if hasattr(self.info_panel, "stop_video_preview"):
                    self.info_panel.stop_video_preview(wait=False)
                elif getattr(self.info_panel, "preview_player", None):
                    self.info_panel.preview_player.stop_video()
            except Exception as e:
                logging.warning(f"Error stopping preview on double-click: {e}")

        if is_video:
            self.play_video_selection(file_path)
        elif is_image:
            self.open_image_viewer(file_path, os.path.basename(file_path))


    def _get_cached_thumb_path(self, file_path):
        """Returns the disk path to the cached thumbnail JPEG for a video file, or None."""
        try:
            from file_operations import get_cache_dir_path
            cache_dir_path, _ = get_cache_dir_path(
                file_path, os.path.abspath(self.thumbnail_cache_path)
            )
            w, h = self.thumbnail_size
            cache_key = f"{os.path.basename(file_path)}_{w}x{h}.jpg"
            return os.path.normpath(os.path.join(cache_dir_path, cache_key))
        except Exception as e:
            logging.warning("[preview] _get_cached_thumb_path failed: %s", e)
            return None

    def ensure_preview_player(self):
        """Ensure the info_panel.preview_player exists and is fully initialized, including VLC instance."""
        if not hasattr(self.info_panel, "preview_player") or self.info_panel.preview_player is None:
            from video_operations import VideoPlayer
            logging.info("info_panel.preview_player was not initialized, initializing...")
            self.info_panel.preview_player = VideoPlayer(
                parent=self.info_panel.tab_preview,
                controller=self,
                video_path="",
                video_name="PreviewPlayer",
                initial_volume=0,
                 # VLC options from main app
                vlc_video_output=self.video_output_var.get(),
                vlc_audio_output=self.audio_output_var.get(),
                vlc_hw_decoding=self.hardware_decoding_var.get(),
                vlc_audio_device=self.audio_device_var.get(),
                auto_play=False,
                embed=True,
                show_video_button_bar=False,
                use_gpu_upscale=getattr(self, "gpu_upscale", False)
            )
            
            self.info_panel.preview_player.video_window.pack(fill="both", expand=True)
            
            #self.info_panel.preview_player.video_window.withdraw()

        # 🔧 NEW: Lazy init VLC instance if needed
        if not getattr(self.info_panel.preview_player, "instance", None):
            logging.info("[INFO] Initializing VLC instance for preview_player...")
            # apply_preferences() already builds the instance + player; creating them a
            # second time would orphan the first libVLC pair. _ensure_vlc_player() is a
            # no-op when both exist and only fills in whatever is missing.
            self.info_panel.preview_player.apply_preferences()
            if not self.info_panel.preview_player._ensure_vlc_player():
                logging.info("[ERROR] Failed to create VLC instance for preview_player.")
                return
            self.info_panel.preview_player._ensure_preview_muted()


    def set_active_player(self):
        """Update active player after preview is ready."""
        self.active_player = self.info_panel.preview_player
        # Add any follow-up logic after preview is ready here.

    def _ensure_multi_viewer(self):
        """Lazy-init MultiTimelineViewer inside info_panel.tab_preview."""
        if self.multi_viewer is not None and self.multi_viewer.winfo_exists():
            return
        if not getattr(self, "info_panel", None):
            return
        self.multi_viewer = MultiTimelineViewer(
            master=self.info_panel.tab_preview,
            timeline_manager=self.timeline_manager,
            controller=self,
            fg_color="transparent"
        )
        # Wire VIDEO/STRIPS mode switch callback
        if hasattr(self.info_panel, "preview_mode_switch"):
            self.info_panel.preview_mode_switch.configure(command=self._on_preview_mode_change)

    def _set_limit_checkbox_enabled(self, enabled: bool):
        """Legacy no-op: strip limit moved from preview bar to Preferences."""
        return

    def _on_preview_mode_change(self, mode):
        """VIDEO / Strips mode switch callback from info panel."""
        if not getattr(self, "info_panel", None):
            return

        # Limit checkbox only meaningful in Strips mode
        self._set_limit_checkbox_enabled(mode == "Strips")

        if mode == "Strips":
            paths = [p for p, _, _ in self.selected_thumbnails
                     if p.lower().endswith(VIDEO_FORMATS)]
            if not paths and self.selected_file_path and \
               self.selected_file_path.lower().endswith(VIDEO_FORMATS):
                paths = [self.selected_file_path]
            if paths:
                self._show_multi_timeline(paths)
        else:
            self._show_single_preview()
            if self.selected_file_path and \
               self.selected_file_path.lower().endswith(VIDEO_FORMATS):
                self._handle_thumbnail_single_click(self.selected_file_path)

    def _apply_strip_limit(self, video_paths):
        """Cap strip count when the Preferences strip limit is enabled."""
        limit_on = bool(getattr(self, "preview_window_strip_limit", True))
        if limit_on and len(video_paths) > self.timeline_strip_count:
            logging.info(
                "[MultiTimeline] Limit on: showing %d of %d videos.",
                self.timeline_strip_count, len(video_paths)
            )
            return video_paths[:self.timeline_strip_count]
        return video_paths

    def _show_multi_timeline(self, video_paths):
        """
        Hide VLC preview and show MultiTimelineViewer with film strips.
        """
        if not getattr(self, "info_panel", None):
            return

        video_paths = self._apply_strip_limit(video_paths)

        # Cancel pending debounced preview timer
        if hasattr(self, '_preview_timer') and self._preview_timer:
            self.after_cancel(self._preview_timer)
            self._preview_timer = None

        # Stop VLC preview without blocking the UI thread
        self.stop_preview(wait=False)

        # Hide VLC video_window first, then fix layout
        if getattr(self.info_panel, "preview_player", None):
            try:
                pp = self.info_panel.preview_player
                vw = pp.video_window
                vw.pack_forget()
                # Detach VLC from hwnd only when an async stop is not already in flight.
                if hasattr(pp, "_safe_clear_hwnd"):
                    pp._safe_clear_hwnd()
            except Exception:
                pass

        # Hide image preview canvas if present
        if getattr(self.info_panel, "preview_canvas", None):
            try:
                self.info_panel.preview_canvas.pack_forget()
            except Exception:
                pass

        # Force layout before showing multi_viewer (avoids VLC ghost frames)
        self.info_panel.tab_preview.update_idletasks()

        # Lazy init + show multi viewer
        self._ensure_multi_viewer()
        if self.multi_viewer:
            self.multi_viewer.pack(fill="both", expand=True, padx=2, pady=(2, 0))
            self.multi_viewer.load_videos(video_paths)

        # Sync mode switch and Limit checkbox
        if hasattr(self.info_panel, "preview_mode_var"):
            self.info_panel.preview_mode_var.set("Strips")
        if hasattr(self.info_panel, "_update_preview_zoom_button_state"):
            self.info_panel._update_preview_zoom_button_state()
        self._set_limit_checkbox_enabled(True)

    def _show_single_preview(self):
        """
        Hide MultiTimelineViewer and restore normal VLC preview panel.
        """
        if self.multi_viewer and self.multi_viewer.winfo_exists():
            self.multi_viewer.pack_forget()
            # Reset zoom — next show auto-fits to panel width
            self.multi_viewer._user_zoomed = False

        # Switch back to Video and dim Limit checkbox
        if getattr(self, "info_panel", None) and hasattr(self.info_panel, "preview_mode_var"):
            self.info_panel.preview_mode_var.set("Video")
        if getattr(self, "info_panel", None) and hasattr(self.info_panel, "_update_preview_zoom_button_state"):
            self.info_panel._update_preview_zoom_button_state()
        self._set_limit_checkbox_enabled(False)

    
    def update_cache_status(self, folder_path, is_cached=True):
        logging.info(f"Updating cache status for {folder_path} to {is_cached}")  # Debugging statement
        self.database.update_cache_status(folder_path, is_cached)
        self.refresh_folder_icon(folder_path)


    # Helper function to normalize paths
    @functools.lru_cache(maxsize=4096)
    def normalize_path(self, path):
        return os.path.normpath(path).lower()


    def _tree_insert(self, parent, index, **kwargs) -> str:
        """Wrapper around tree.insert that keeps path caches up to date."""
        item_id = self.tree.insert(parent, index, **kwargs)
        values = kwargs.get('values')
        if values and values[0] not in ('dummy',):
            key = self.normalize_path(values[0])
            self._node_path_cache[key] = item_id
            # A newly inserted path is definitely in the tree now
            self._node_missing_cache.discard(key)
        return item_id

    def find_node_by_path(self, folder_path):
        """O(1) lookup via positive cache; O(1) return for known-missing paths;
        falls back to tree traversal only once per unknown path."""
        key = self.normalize_path(folder_path)

        # 1. Positive cache hit
        item_id = self._node_path_cache.get(key)
        if item_id:
            if self.tree.exists(item_id):
                return item_id
            # Item was deleted — evict from both caches
            del self._node_path_cache[key]

        # 2. Negative cache hit — path is known NOT to be in the tree
        if key in self._node_missing_cache:
            return None

        # 3. Full traversal (runs only once per unknown path; warms caches).
        # Walk collapsed branches too — Treeview keeps children when closed, and
        # skipping them falsely poisoned the missing-cache for favorites deep links.
        for item in self.tree.get_children(''):
            node_values = self.tree.item(item, 'values')
            if node_values and node_values[0] not in ('dummy',):
                node_key = self.normalize_path(node_values[0])
                self._node_path_cache[node_key] = item
                if node_key == key:
                    return item
                if self.tree.get_children(item):
                    child_node = self.find_node_by_path_recursive(item, key)
                    if child_node:
                        return child_node

        # Path not found anywhere — remember this so next call is O(1)
        self._node_missing_cache.add(key)
        return None

    def find_node_by_path_recursive(self, parent_item, folder_path):
        key = self.normalize_path(folder_path)
        for item in self.tree.get_children(parent_item):
            node_values = self.tree.item(item, 'values')
            if node_values and node_values[0] not in ('dummy',):
                node_key = self.normalize_path(node_values[0])
                self._node_path_cache[node_key] = item
                self._node_missing_cache.discard(node_key)
                if node_key == key:
                    return item
                if self.tree.get_children(item):
                    child_node = self.find_node_by_path_recursive(item, key)
                    if child_node:
                        return child_node
        return None

    def _reveal_tree_item(self, item_id, defer_idle: bool = True):
        """Scroll the left tree so ``item_id`` is visible.

        Call after open/populate/heal — inserting siblings after an earlier
        ``see()`` pushes deep favorites out of the viewport (large folders).
        A deferred idle pass covers Tk geometry that applies after the event.
        """
        if not item_id:
            return
        try:
            if not self.tree.exists(item_id):
                return
            self.tree.see(item_id)
        except Exception:
            logging.debug("[TreeSync] see(%s) failed", item_id, exc_info=True)
            return
        if defer_idle:
            self.after_idle(lambda i=item_id: self._reveal_tree_item_idle(i))

    def _reveal_tree_item_idle(self, item_id):
        try:
            if not item_id or not self.tree.exists(item_id):
                return
            # Drop stale reveals after the user navigated elsewhere.
            if item_id not in (self.tree.selection() or ()) and self.tree.focus() != item_id:
                return
            self.tree.see(item_id)
        except Exception:
            logging.debug("[TreeSync] idle see(%s) failed", item_id, exc_info=True)


    def refresh_folder_icon(self, folder_path):
        item_id = self.find_node_by_path(folder_path)
        
        if item_id and self.tree.exists(item_id):
            # Do not change drive root icons — parent '' means top-level drive
            parent_id = self.tree.parent(item_id)
            if parent_id == '':
                return

            # Folder nodes only below drive roots
            is_cached = self.database.is_folder_cached(folder_path)
            new_icon = self.folder_treeicon_green if is_cached else self.folder_treeicon
            self.tree.item(item_id, image=new_icon)

     #This function will recursively update the icons for all nodes under the specified folder.
    def refresh_folder_icons_subtree(self, folder_path):
        item_id = self.find_node_by_path(folder_path)
        if item_id:
            self.refresh_folder_icon(folder_path)
            for child in self.tree.get_children(item_id):
                child_path = self.tree.item(child, 'values')[0]
                self.refresh_folder_icons_subtree(child_path)


    def get_available_drives(self):
        if os.name == 'nt' and win32api is not None:  # Windows
            # win32api.GetLogicalDriveStrings() is instant (no subprocess) vs
            # the old os.popen('wmic ...') which cost ~0.11s on every startup.
            drive_string = win32api.GetLogicalDriveStrings()
            drives = [d for d in drive_string.split('\000') if d]
            return drives
        else:  # Unix-like — include common removable-mount roots
            candidates = ['/', '/mnt', '/media', '/run/media']
            # /run/media/<user>/... — expand one level so USB disks appear in the tree
            run_media = '/run/media'
            if os.path.isdir(run_media):
                try:
                    for user_dir in sorted(os.listdir(run_media)):
                        user_path = os.path.join(run_media, user_dir)
                        if os.path.isdir(user_path):
                            candidates.append(user_path)
                            try:
                                for vol in sorted(os.listdir(user_path)):
                                    vol_path = os.path.join(user_path, vol)
                                    if os.path.isdir(vol_path):
                                        candidates.append(vol_path)
                            except OSError:
                                pass
                except OSError:
                    pass
            seen = set()
            drives = []
            for path in candidates:
                try:
                    real = os.path.realpath(path) if os.path.exists(path) else path
                except OSError:
                    real = path
                key = os.path.normcase(real)
                if key in seen:
                    continue
                if os.path.isdir(path):
                    seen.add(key)
                    drives.append(path)
            return drives or ['/']


    def refresh_tree_view(self, target_directory=None, _retry=0):
        """
        Refresh the tree view, focusing on the given directory or the current_directory.
        
        Args:
            target_directory (str): The directory to refresh and focus on. Defaults to current_directory.
            _retry (int): Internal guard against infinite recursion when the path is absent from the tree.
        """
        # Determine the target directory
        target_directory = target_directory or self.current_directory

        if os.path.isdir(target_directory):
            logging.info(f"Refreshing tree view for: {target_directory}")  # Debug

            # Locate the corresponding tree node
            item = self.find_node_by_path(target_directory)
            if item:
                logging.info(f"Found tree node for {target_directory}: {item}")  # Debug

                # Open parent nodes to make the target visible
                parent_item = self.tree.parent(item)
                while parent_item:
                    self.tree.item(parent_item, open=True)
                    parent_item = self.tree.parent(parent_item)

                # Select and focus on the target node
                self.tree.selection_set(item)
                self.tree.focus(item)
                self.tree.item(item, open=True)

                # Repopulate the child nodes if needed
                self.process_directory(item, target_directory)
                self._ensure_open_tree_branch_populated(item)
                self._heal_open_tree_dummy_rows()
                # see() after populate/heal — earlier see is lost when siblings are inserted
                self._reveal_tree_item(item)
            elif _retry < 1:
                logging.info(f"No tree node found for {target_directory}. Attempting to repopulate tree.")
                self.populate_tree()  # Fall back to repopulating the entire tree
                self.refresh_tree_view(target_directory, _retry=_retry + 1)
            else:
                logging.warning(
                    "No tree node found for %s after repopulate; skipping to avoid recursion.",
                    target_directory,
                )
        else:
            logging.info(f"Skipping refresh: {target_directory} is not a directory.")  # Debug

        
    def open_node(self, event):
        # TreeviewOpen can occasionally fire with stale focus; that leaves a visible
        # "dummy" row (empty gap) under the actually opened branch.
        # Resolve multiple candidates, then run a quick self-heal pass.
        candidates = []

        def _item_path(_item_id):
            if not _item_id:
                return None
            try:
                vals = self.tree.item(_item_id, "values")
                if vals and vals[0] and vals[0] != "dummy":
                    return vals[0]
            except Exception:
                return None
            return None

        # 1) Preferred: focus + selected nodes
        for item_id in [self.tree.focus(), *self.tree.selection()]:
            if item_id and item_id not in candidates:
                candidates.append(item_id)

        # 2) Mouse-trigger fallback: row under cursor
        try:
            ey = getattr(event, "y", None)
            if ey is not None:
                row_id = self.tree.identify_row(ey)
                if row_id and row_id not in candidates:
                    candidates.append(row_id)
        except Exception:
            pass

        handled_any = False
        for item_id in candidates:
            path = _item_path(item_id)
            if not path:
                continue
            handled_any = True
            if path.startswith("virtual_library://"):
                self.display_thumbnails(path)
            else:
                self.process_directory(item_id, path)

        if not handled_any:
            logging.debug("[TreeOpen] No valid node candidate to expand.")

        self._heal_open_tree_dummy_rows()

    def _purge_tree_dummy_children(self, parent):
        """Delete lazy-load dummy placeholder rows under parent (no disk I/O)."""
        if parent is None:
            return
        try:
            for child in list(self.tree.get_children(parent)):
                vals = self.tree.item(child, "values")
                if vals and vals[0] == "dummy":
                    self.tree.delete(child)
        except Exception:
            pass

    def _tree_node_has_dummy_child(self, item_id):
        try:
            for ch in self.tree.get_children(item_id):
                vals = self.tree.item(ch, "values")
                if vals and vals[0] == "dummy":
                    return True
        except Exception:
            return False
        return False

    def _populate_open_tree_node_if_dummy(self, item_id):
        """
        If an open node still has a lazy-load dummy child, replace it.
        Programmatic item(open=True) often skips <<TreeviewOpen>>, which leaves
        a blank one-row gap under the folder.
        """
        if not item_id:
            return False
        try:
            if not self.tree.item(item_id, "open"):
                return False
            vals = self.tree.item(item_id, "values")
            if not vals or not vals[0] or vals[0] in ("dummy",):
                return False
            path = vals[0]
            if str(path).startswith("virtual_library://"):
                return False
            if not self._tree_node_has_dummy_child(item_id):
                return False
            if os.path.isdir(path):
                self.process_directory(item_id, path)
            else:
                self._purge_tree_dummy_children(item_id)
            return True
        except Exception:
            logging.debug("populate_open_tree_node_if_dummy failed for %s", item_id, exc_info=True)
            return False

    def _ensure_open_tree_branch_populated(self, item_id):
        """Populate item + open ancestors that still show a dummy gap row."""
        if not item_id:
            return
        node = item_id
        while node:
            self._populate_open_tree_node_if_dummy(node)
            try:
                node = self.tree.parent(node)
            except Exception:
                break

    def _heal_open_tree_dummy_rows(self):
        """
        Repair occasional stale 'dummy' placeholders under already-open nodes.
        These placeholders render as one empty row in the left tree.
        """
        started = time.perf_counter()
        logging.debug("[TreeHeal] START")

        # Prefer the focused/selected branch so deep trees cannot miss the gap
        # under the folder the user just opened (BFS max_scan limit).
        try:
            for item_id in (self.tree.focus(), *self.tree.selection()):
                if item_id:
                    self._ensure_open_tree_branch_populated(item_id)
                    break
        except Exception:
            pass

        max_scan = 1000
        scanned = 0
        repaired = 0
        seen = set()
        queue = list(self.tree.get_children(""))

        while queue and scanned < max_scan:
            item_id = queue.pop(0)
            if item_id in seen:
                continue
            seen.add(item_id)
            scanned += 1

            try:
                queue.extend(self.tree.get_children(item_id))
            except Exception:
                continue

            if self._populate_open_tree_node_if_dummy(item_id):
                repaired += 1

        elapsed = time.perf_counter() - started
        if elapsed >= 0.20 or repaired:
            logging.info(
                "[TreeHeal] DONE scanned=%d repaired=%d remaining=%d elapsed=%.3fs",
                scanned,
                repaired,
                len(queue),
                elapsed,
            )
        else:
            logging.debug(
                "[TreeHeal] DONE scanned=%d repaired=%d remaining=%d elapsed=%.3fs",
                scanned,
                repaired,
                len(queue),
                elapsed,
            )

    
    def get_full_path(self, node):
        if not node:
            return None
        values = self.tree.item(node, "values")
        if values:
            return values[0]  # Full path is stored here
        return None
    
    def get_full_pathOld(self, node):
        path = []
        while node:
            text = self.tree.item(node)['text']
            if text:  # Ensure the text is not empty
                path.append(text)
            node = self.tree.parent(node)  # Move to the parent node
        path.reverse()  # Build the path from root to leaf
        if path:  # Ensure there is a valid path to join
            return os.path.join(*path)
        return None  # Return None if no path could be constructed

    
    def go_to_parent_directory(self):
        parent_dir = os.path.dirname(self.current_directory)
        if parent_dir != self.current_directory:  # Check if not already at the root
            self.current_directory = parent_dir
            self.display_thumbnails(self.current_directory)

    def refresh_current_directory(self, event=None):
        """Soft reload of the current folder listing (toolbar / F5). Preserves scroll.

        Also refreshes the left tree for the current folder so new/deleted
        subfolders show up without a manual collapse/expand.
        """
        dir_path = getattr(self, "current_directory", None)
        if not dir_path:
            return "break"
        self._thumb_grid_suppress_decode_until_nav = False
        clear_video_header_cache()
        logging.info("Soft refresh of current directory: %s", dir_path)

        # Tree first (sync). Suppress <<TreeviewSelect>> so selection_set inside
        # refresh_tree_view does not kick off a second folder load.
        self._suppress_tree_select_navigation = True
        try:
            if isinstance(dir_path, str) and dir_path.startswith("virtual_library://"):
                if hasattr(self, "refresh_virtual_libraries"):
                    self.refresh_virtual_libraries()
                if hasattr(self, "select_current_folder_in_tree"):
                    self.select_current_folder_in_tree()
            elif os.path.isdir(dir_path) and hasattr(self, "refresh_tree_view"):
                self.refresh_tree_view(dir_path)
        except Exception:
            logging.debug("Tree refresh during folder refresh failed", exc_info=True)
        finally:
            try:
                self.after_idle(
                    lambda: setattr(self, "_suppress_tree_select_navigation", False)
                )
            except Exception:
                self._suppress_tree_select_navigation = False

        self.display_thumbnails(dir_path, preserve_scroll=True)
        return "break"

    
        threading.Thread(target=_extract_in_bg, daemon=True).start()

    def _ensure_panel_info_io_worker(self) -> None:
        """Single background worker for panel metadata (avoid Thread.start storm on clicks)."""
        if getattr(self, "_panel_info_io_worker_started", False):
            return
        self._panel_info_io_worker_started = True

        def loop() -> None:
            while True:
                job = self._panel_info_io_queue.get()
                if job is None:
                    break
                try:
                    job()
                except Exception:
                    logging.debug("[PanelInfo] IO worker job failed", exc_info=True)

        threading.Thread(target=loop, daemon=True, name="PanelInfoIO").start()

    def _submit_panel_info_io(self, job) -> None:
        self._ensure_panel_info_io_worker()
        try:
            while True:
                self._panel_info_io_queue.get_nowait()
        except queue.Empty:
            pass
        try:
            self._panel_info_io_queue.put_nowait(job)
        except queue.Full:
            pass

    def update_panel_info(self, path):
        """Update info panel asynchronously (non-blocking)."""
        if not self.preview_on:
              return

        # Latest-click-wins token: rapid folder clicking spawns one worker per click,
        # so drop results from superseded selections instead of flickering through them.
        seq = getattr(self, "_panel_info_seq", 0) + 1
        self._panel_info_seq = seq

        # Reset Video tab immediately so stale data from previous file isn't visible
        if self.info_panel and path.lower().endswith(VIDEO_FORMATS):
            self.info_panel.reset_video_tab()

        def worker():
            try:
                # os.path.exists() can block for seconds on a stalled network drive (j:\),
                # so keep it off the UI thread to avoid freezing the app on a click.
                if not os.path.exists(path):
                    logging.info(f"[ERROR] update_panel_info: path does not exist: {path}")
                    return

                if seq != getattr(self, "_panel_info_seq", seq):
                    return  # a newer selection superseded this one

                metadata = get_file_metadata(path)
                if not isinstance(metadata, dict):
                    logging.info(f"[ERROR] Metadata for {path} is invalid: {metadata}")
                    return

                metadata["file_path"] = path
                metadata["filename"] = os.path.basename(path)

                db_entry = self.database.get_entry(path)
                if db_entry:
                    metadata["is_cached"] = db_entry.get("is_cached")
                    metadata["thumbnail_timestamp"] = db_entry.get("thumbnail_timestamp")
                    if not (metadata.get("width") and metadata.get("height")):
                        metadata["width"] = db_entry.get("width")
                        metadata["height"] = db_entry.get("height")
                    if not metadata.get("duration"):
                        metadata["duration"] = db_entry.get("duration")

                if path.lower().endswith(VIDEO_FORMATS):
                    db_update = {}
                    if not (metadata.get("width") and metadata.get("height")):
                        width, height = get_video_size(path)
                        if width and height:
                            metadata["width"] = width
                            metadata["height"] = height
                            db_update["width"] = width
                            db_update["height"] = height

                    if not metadata.get("duration"):
                        duration = get_video_duration_mediainfo(path)
                        if duration and duration > 0:
                            metadata["duration"] = duration
                            db_update["duration"] = duration

                    if db_update:
                        try:
                            self.database.update_file_metadata(path, **db_update)
                        except Exception as e:
                            logging.debug("[InfoPanel] Failed to persist panel metadata for %s: %s", path, e)

                rating = self.database.get_rating(path)
                keywords = self.database.get_keywords(path)

                metadata["rating"] = rating
                metadata["keywords"] = keywords

                if seq != getattr(self, "_panel_info_seq", seq):
                    return  # a newer selection superseded this one while we worked
                self.after(0, lambda: self.info_panel.update_info(metadata, rating, keywords)
                           if (self.info_panel and seq == getattr(self, "_panel_info_seq", seq)) else None)
            except Exception as e:
                logging.info(f"[ERROR] Failed to update panel info for {path}: {e}")

        self._submit_panel_info_io(worker)
            
    
    def _on_tree_left_click(self, event):
        """
        Keep indicator-click behavior separate from folder navigation.
        Click on arrow: expand/collapse only, keep current directory unchanged.
        Click on row text/icon: existing select/navigation flow.
        """
        try:
            item_id = self.tree.identify_row(event.y)
            element = self.tree.identify("element", event.x, event.y)
        except Exception:
            item_id = ""
            element = ""

        if item_id and element and "indicator" in str(element):
            # Expander clicks must not start OLE drag. Returning "break" skips the
            # add="+" _dnd_mark_tree_press handler, so clear any *stale* press state
            # from a previous row click — otherwise DragInit sees an old press_ts
            # (hold already "elapsed") and starts dragging the wrong folder.
            self._dnd_press_kind = None
            self._dnd_press_path = None
            self._dnd_press_ts = 0.0
            self._dnd_press_x_root = None
            self._dnd_press_y_root = None
            self._dnd_tree_press_paths = []
            try:
                is_open = bool(self.tree.item(item_id, "open"))
                self.tree.item(item_id, open=not is_open)
                path = self.get_full_path(item_id)
                if path and os.path.isdir(path) and not str(path).startswith("virtual_library://"):
                    # Refresh on expand and collapse so folders deleted outside the app disappear
                    # (one os.listdir per click — same as expand-only before).
                    self.process_directory(item_id, path)
                self._heal_open_tree_dummy_rows()
            except Exception:
                pass
            return "break"

        now = time.monotonic()
        thumb_ts = float(getattr(self, "_last_thumb_rename_scope_ts", 0.0) or 0.0)
        self._last_tree_rename_scope_ts = max(now, thumb_ts + 1e-6)
        return self.select_item(event)

    def _verify_selected_folder_cache_status_async(self, folder_path):
        """Lightweight selection-time repair for stale green folder icons."""
        if (
            not folder_path
            or str(folder_path).startswith("virtual_library://")
            or not os.path.isdir(folder_path)
        ):
            return
        try:
            if not self.database.is_folder_cached(folder_path):
                return
            norm_path = self.database.normalize_path(folder_path)
        except Exception:
            return

        now = time.monotonic()
        last_checks = getattr(self, "_folder_cache_verify_last", None)
        if last_checks is None:
            last_checks = {}
            self._folder_cache_verify_last = last_checks
        if now - float(last_checks.get(norm_path, 0.0) or 0.0) < 2.0:
            return

        inflight = getattr(self, "_folder_cache_verify_inflight", None)
        if inflight is None:
            inflight = set()
            self._folder_cache_verify_inflight = inflight
        if norm_path in inflight or len(inflight) >= 2:
            return

        last_checks[norm_path] = now
        inflight.add(norm_path)

        def worker():
            has_media = True
            try:
                allowed_extensions = VIDEO_FORMATS + IMAGE_FORMATS
                has_media = False
                for _root, _dirs, files in os.walk(folder_path):
                    if any(name.lower().endswith(allowed_extensions) for name in files):
                        has_media = True
                        break
            except Exception as e:
                logging.debug("Folder cache verify skipped for %s: %s", folder_path, e)
                has_media = True

            def apply_result():
                try:
                    inflight.discard(norm_path)
                    if has_media or not os.path.isdir(folder_path):
                        return
                    self.database.update_cache_status(folder_path, False)
                    self.refresh_folder_icon(folder_path)
                except Exception as e:
                    logging.debug("Folder cache verify apply failed for %s: %s", folder_path, e)

            self.after(0, apply_result)

        threading.Thread(target=worker, daemon=True).start()

    def select_item(self, event):
        """
        Handle selection of a tree item.
        Distinguishes between user tree navigation (loads folder) 
        and selection sync from thumbnails (updates info only).
        """
        # Guard check: skip if menu was recently interacted with
        if time.time() - self._last_menu_interaction_time < 0.2:
            return
        if time.monotonic() < getattr(self, "_ignore_pointer_navigation_until", 0.0):
            return

        selection = self.tree.selection()
        if not selection:
            return
            
        focused_item = self.tree.focus()
        item_id = focused_item if focused_item in selection else selection[0]
        path = self.get_full_path(item_id)
        if not path:
            return

        # Always update the info panel (metadata, tags, etc.)
        self.update_panel_info(path)
        self._verify_selected_folder_cache_status_async(path)

        # Programmatic tree sync (thumb → tree) must not start a folder load / debounce.
        if getattr(self, "_suppress_tree_select_navigation", False):
            return

        # 🔥 SYNC PROTECTION: Only "jump" into folder if the Treeview actually has focus.
        # This prevents the right pane from reloading when you just click a folder thumbnail.
        if self.focus_get() != self.tree:
            # We still want to update info, but we stop here to avoid jumping in
            return

        # Prevents redundant loading of the same path
        if hasattr(self, '_last_processed_path') and self._last_processed_path == path:
            return
        self._last_processed_path = path

        self.stop_preview()

        if os.path.isdir(path) or path.startswith("virtual_library://"):
            # Debounce: cancel any pending load scheduled within the last 150ms.
            # This prevents redundant loads when the user rapidly clicks through folders.
            if self._debounce_job is not None:
                self.after_cancel(self._debounce_job)
            self._debounce_job = self.after(150, lambda p=path: self._start_loading_folder(p))
            self.add_to_recent_directories(path)
            self.save_tree_state()
    
    
    def _start_loading_folder(self, path):
        """
        Calls the main display function to refresh thumbnails.
        """
        self._debounce_job = None
        if time.monotonic() < getattr(self, "_ignore_pointer_navigation_until", 0.0):
            return
        if getattr(self, "_suppress_tree_select_navigation", False):
            return
        self.display_thumbnails(path)
            
   
    def sort_thumbnails(
        self,
        files_list,
        sort_option=None,
        filter_option=None,
        sort_reverse=None,
        render_id=None,
    ):
        """sort_option, filter_option, sort_reverse: pass when called from worker thread (avoids Tkinter from non-main thread)."""
        if sort_option is None:
            sort_option = self.sort_option.get()
        if filter_option is None:
            filter_option = self.filter_option.get()
        if sort_reverse is None:
            sort_reverse = bool(getattr(self, "sort_reverse", False))

        # Reverse is a toggle in the dropdown, never a sort key.
        if sort_option and ("Reverse order" in str(sort_option) or str(sort_option).startswith("↕")):
            sort_option = getattr(self, "_last_sort_key", None) or "Filename"

        # Filter files based on the filter option before DB/header probing
        if filter_option == "Images":
            files_list = [f for f in files_list if f['path'].lower().endswith(IMAGE_FORMATS)]
        elif filter_option == "Videos":
            files_list = [f for f in files_list if f['path'].lower().endswith(VIDEO_FORMATS)]

        rating_by_path: dict[str, int] = {}
        area_by_path: dict[str, int] = {}
        if sort_option in ("Rating", "Dimensions"):
            paths = [f["path"] for f in files_list if not f.get("is_folder")]
            try:
                bulk = self.database.get_entries_bulk(paths) if paths else {}
            except Exception:
                bulk = {}

            def _bulk_rec(path: str):
                try:
                    norm = self.database.normalize_path(path)
                except Exception:
                    norm = path
                rec = bulk.get(norm) if bulk else None
                if rec is None:
                    try:
                        rec = self.database.get_entry(path)
                    except Exception:
                        rec = None
                return rec

            if sort_option == "Rating":
                for path in paths:
                    rec = _bulk_rec(path)
                    try:
                        rating_by_path[path] = int((rec or {}).get("rating") or 0)
                    except (TypeError, ValueError):
                        rating_by_path[path] = 0
            else:
                # Dimensions: DB first (instant). Missing rows are probed once via
                # probe_video_header_fast / PIL and persisted in bulk so subsequent sorts are instant.
                missing: list[tuple[str, dict | None]] = []
                for path in paths:
                    rec = _bulk_rec(path)
                    try:
                        w = int((rec or {}).get("width") or 0)
                        h = int((rec or {}).get("height") or 0)
                    except (TypeError, ValueError):
                        w = h = 0
                    if w > 0 and h > 0:
                        area_by_path[path] = w * h
                    else:
                        missing.append((path, rec))

                pending_db_updates: list[dict] = []
                for path, rec in missing:
                    if render_id is not None and getattr(self, "_render_id", None) != render_id:
                        if pending_db_updates:
                            try:
                                self.database.update_file_metadata_bulk(pending_db_updates)
                            except Exception:
                                pass
                            pending_db_updates.clear()
                        break

                    area = 0
                    lower = path.lower()
                    try:
                        if lower.endswith(IMAGE_FORMATS):
                            w, h = get_pil_image_size(path)
                            w, h = int(w or 0), int(h or 0)
                            if w > 0 and h > 0:
                                area = w * h
                                pending_db_updates.append({"path": path, "width": w, "height": h})
                        else:
                            w, h, dur = probe_video_header_fast(path)
                            if w > 0 and h > 0:
                                area = w * h
                                upd: dict = {"path": path, "width": w, "height": h}
                                if dur > 0 and not (rec or {}).get("duration"):
                                    upd["duration"] = dur
                                pending_db_updates.append(upd)
                    except Exception:
                        pass
                    area_by_path[path] = area

                    if len(pending_db_updates) >= 64:
                        try:
                            self.database.update_file_metadata_bulk(pending_db_updates)
                        except Exception:
                            pass
                        pending_db_updates.clear()

                if pending_db_updates:
                    try:
                        self.database.update_file_metadata_bulk(pending_db_updates)
                    except Exception:
                        pass

        def sort_key(f):
            if f['is_folder']:
                return (0, f['name'].lower())  # Folders come first
            else:
                try:
                    path = f['path']
                    if sort_option == "Filename":
                        return (1, f['name'].lower())
                    elif sort_option == "Size":
                        size = f.get("_size")
                        if size is None:
                            size = os.path.getsize(path)
                        return (1, size)
                    elif sort_option == "Date":
                        mtime = f.get("_mtime")
                        if mtime is None:
                            mtime = os.path.getmtime(path)
                        return (1, mtime)
                    elif sort_option == "Dimensions":
                        return (1, area_by_path.get(path, 0), f['name'].lower())
                    elif sort_option == "File Type":
                        return (1, os.path.splitext(path)[-1].lower())
                    elif sort_option == "Rating":
                        # Highest rating first; unrated (0) last. Tie-break by name.
                        return (1, -rating_by_path.get(path, 0), f['name'].lower())
                    else:
                        return (1, f['name'].lower())
                except Exception as e:
                    logging.info(f"Error sorting {f['name']} by {sort_option}: {e}")
                    return (1, f['name'].lower())

        # Filter files based on the selected rating
        if hasattr(self, 'selected_rating') and self.selected_rating > 0:
            files_list = [
                f for f in files_list 
                if (record := self.database.get_entry(f['path'])) and record.get('rating', 0) == self.selected_rating
            ]

        sorted_list = sorted(files_list, key=sort_key)
        if sort_reverse:
            folders = [f for f in sorted_list if f.get("is_folder")]
            files = [f for f in sorted_list if not f.get("is_folder")]
            files.reverse()
            return folders + files
        return sorted_list

 
    def get_video_dimensions(self, file_path):
        lower = file_path.lower()
        if lower.endswith(IMAGE_FORMATS):
            try:
                return get_pil_image_size(file_path)
            except Exception:
                return 0, 0
        w, h, _dur = probe_video_header_fast(file_path)
        return w, h


    #function to synchronize, if i slect folder in thumb view so will be synced in left tree
    def select_current_folder_in_tree(self):
        self._tree_sync_after_id = None
        cd = getattr(self, "current_directory", None)
        if not cd or not isinstance(cd, str):
            return

        # virtual_library:// is not a real FS path — os.path.isdir() is False, but the
        # node must stay selected in the left tree (clearing it looks like a deselect bug).
        is_virtual = cd.startswith("virtual_library://")
        if not is_virtual and not os.path.isdir(cd):
            logging.info(
                "%s is a file, not a directory. Skipping folder synchronization.",
                cd,
            )
            self.tree.selection_remove(self.tree.selection())
            return

        sync_started = time.perf_counter()
        logging.debug("[TreeSync] START path=%s", cd)
        # Block <<TreeviewSelect>> from treating programmatic sync as user navigation.
        self._suppress_tree_select_navigation = True
        reveal_item = None
        try:
            item = self.find_node_by_path(cd)
            logging.info("SELECT TREE ITEM:  %s: %s", cd, item)
            if item:
                if not is_virtual:
                    parent_item = self.tree.parent(item)
                    while parent_item:
                        self.tree.item(parent_item, open=True)
                        parent_item = self.tree.parent(parent_item)

                self.tree.selection_set(item)
                self.tree.focus(item)
                if not is_virtual:
                    # Only expand when collapsed — re-open fires <<TreeviewOpen>> and
                    # process_directory, which is expensive on folders full of media.
                    if not self.tree.item(item, "open"):
                        self.tree.item(item, open=True)
                    # Programmatic open=True often skips <<TreeviewOpen>>; populate this
                    # branch immediately so a leftover dummy does not show as a blank row.
                    self._ensure_open_tree_branch_populated(item)
                reveal_item = item
            else:
                logging.info("Node for %s not found in tree.", cd)
                # Stale negative cache can block a retry after expand inserts nodes.
                try:
                    self._node_missing_cache.discard(self.normalize_path(cd))
                except Exception:
                    pass
                self.expand_tree_to_path(cd, select_final_node=True)
                reveal_item = self.find_node_by_path(cd) or self.tree.focus()
            if not is_virtual:
                # Safety net for any other open nodes that still show a dummy gap.
                # Must run BEFORE see() — populate inserts siblings and shifts rows.
                self._heal_open_tree_dummy_rows()
            # see() after open/populate/heal so favorites in large folders stay in view.
            if reveal_item:
                self._reveal_tree_item(reveal_item)
            elapsed = time.perf_counter() - sync_started
            if elapsed >= 0.20:
                logging.info(
                    "[TreeSync] SLOW path=%s item=%s elapsed=%.3fs",
                    cd,
                    reveal_item or item,
                    elapsed,
                )
            else:
                logging.debug(
                    "[TreeSync] DONE path=%s item=%s elapsed=%.3fs",
                    cd,
                    reveal_item or item,
                    elapsed,
                )
        finally:
            self.after_idle(
                lambda: setattr(self, "_suppress_tree_select_navigation", False)
            )


def launch_only():
    root = ctk.CTk()
    app = VideoThumbnailPlayer(root)
    # root.mainloop() intentionally skipped


def profile_visible_thumbnails():
    logging.info("Benchmark: two-folder load...")
    
    root = ctk.CTk()
    app = VideoThumbnailPlayer(root)
    root.update_idletasks() 

    logging.info("--- Load folder 1: c:\\Images\\videos ---")
    app.display_thumbnails("c:\\Images\\videos")

    # Then load second folder (clears previous thumbnails)
    logging.info("--- Load folder 2: c:\\Images\\Foto_Srilanka_2020 ---")
    app.display_thumbnails("c:\\Images\\Foto_Srilanka_2020")

    logging.info("Waiting for thread pool to finish...")
    app.executor.shutdown(wait=True)
    logging.info("Profiling run finished.")




def profile_grid_render():
    root = ctk.CTk()
    app = VideoThumbnailPlayer(root)

    def delayed_display():
        app.display_thumbnails("c:\\Images\\Foto_Srilanka_2020")
        logging.info("Grid rendering done.")
        root.after(2000, root.destroy)

    root.after(100, delayed_display)
    root.mainloop()


