"""
Shared utilities for Vibe Player.

Provides ``ThumbnailCache``, video metadata helpers (``get_video_size``,
``extract_video_info``), Tk menu helpers, and SRT subtitle parsing.
"""

from __future__ import annotations

from collections import OrderedDict
import json
import logging
import os
import re
import subprocess
import threading
import tkinter as tk
from tkinter import Menu
from typing import Any, Callable, NamedTuple
from urllib.parse import unquote

import cv2
from pymediainfo import MediaInfo

_OPENCV_FRAGILE_VIDEO_EXTS = (
    ".wmv",
    ".avi",
    ".mpg",
    ".mpeg",
    ".vob",
    ".m2v",
    ".m1v",
    ".ts",
    ".mts",
    ".m2ts",
)

# libmediainfo keeps process-wide option state; serialize MediaInfo.parse() calls
# across UI/InfoPanel/background probe threads.
_mediainfo_lock = threading.Lock()
_VIDEO_HEADER_CACHE_MAX = 20_000
_video_header_cache: OrderedDict[str, tuple[int, int, float]] = OrderedDict()
_video_header_cache_lock = threading.Lock()


def _norm_header_cache_key(path: str) -> str:
    try:
        return os.path.normcase(os.path.abspath(path))
    except Exception:
        return path


def _store_video_header_cache(key: str, value: tuple[int, int, float]) -> None:
    with _video_header_cache_lock:
        _video_header_cache[key] = value
        _video_header_cache.move_to_end(key)
        while len(_video_header_cache) > _VIDEO_HEADER_CACHE_MAX:
            _video_header_cache.popitem(last=False)


class Tooltip:
    """Lightweight tooltip for compact icon controls."""

    def __init__(self, widget, text, delay_ms=500, anchor="center"):
        self.widget = widget
        self.text = text
        self.delay_ms = delay_ms
        self.anchor = anchor          # "center" (výchozí) nebo "w" (k levé hraně widgetu)
        self.tip_window = None
        self._show_job = None
        self.widget.bind("<Enter>", self._schedule, add="+")
        self.widget.bind("<Leave>", self._hide, add="+")
        self.widget.bind("<ButtonPress>", self._hide, add="+")

    def _schedule(self, _event=None):
        """Zobrazení tooltipu s malým zpožděním, aby neblikal při přejíždění myší."""
        self._cancel_scheduled()
        if self.delay_ms and self.delay_ms > 0:
            self._show_job = self.widget.after(self.delay_ms, self._show)
        else:
            self._show()

    def _cancel_scheduled(self):
        if self._show_job is not None:
            try:
                self.widget.after_cancel(self._show_job)
            except Exception:
                pass
            self._show_job = None

    def _resolve_text(self):
        """Text může být statický řetězec nebo callable vracející řetězec
        (užitečné, když se obsah mění za běhu, např. cesta k aktuálnímu videu)."""
        text = self.text
        if callable(text):
            try:
                text = text()
            except Exception:
                text = ""
        return text or ""

    def _show(self, _event=None):
        if self.tip_window is not None:
            return

        text = self._resolve_text()
        if not text:
            return

        self.tip_window = tw = tk.Toplevel(self.widget)
        tw.withdraw()
        tw.overrideredirect(True)
        tw.configure(bg="#0f1115", highlightbackground="#6b7280", highlightthickness=1)
        try:
            tw.attributes("-topmost", True)
        except tk.TclError:
            pass

        tk.Label(
            tw,
            text=text,
            bg="#0f1115",
            fg="#ffffff",
            relief="flat",
            borderwidth=0,
            padx=8,
            pady=4,
            font=("Segoe UI", 9),
        ).pack()
        tw.update_idletasks()

        x, y = self._position_for(tw.winfo_reqwidth(), tw.winfo_reqheight())
        tw.geometry(f"+{x}+{y}")
        tw.deiconify()
        tw.lift()

    def _hide(self, _event=None):
        self._cancel_scheduled()
        if self.tip_window is not None:
            self.tip_window.destroy()
            self.tip_window = None

    def _position_for(self, tip_width: int, tip_height: int) -> tuple[int, int]:
        widget_x = self.widget.winfo_rootx()
        widget_y = self.widget.winfo_rooty()
        widget_w = self.widget.winfo_width()
        widget_h = self.widget.winfo_height()

        monitor_x, monitor_y, monitor_w, monitor_h = self._monitor_bounds(
            widget_x + widget_w // 2,
            widget_y + widget_h // 2,
        )
        margin = 8

        if self.anchor == "w":
            # Zarovnání k levé hraně widgetu (text v širokém labelu je vlevo).
            x = widget_x
        else:
            x = widget_x + (widget_w - tip_width) // 2
        min_x = monitor_x + margin
        max_x = monitor_x + monitor_w - tip_width - margin
        if max_x < min_x:
            max_x = min_x
        x = max(min_x, min(x, max_x))

        above_y = widget_y - tip_height - 6
        below_y = widget_y + widget_h + 6
        monitor_bottom = monitor_y + monitor_h
        if above_y >= monitor_y + margin:
            y = above_y
        elif below_y + tip_height <= monitor_bottom - margin:
            y = below_y
        else:
            y = max(monitor_y + margin, min(below_y, monitor_bottom - tip_height - margin))
        return int(x), int(y)

    def _monitor_bounds(self, x: int, y: int) -> tuple[int, int, int, int]:
        try:
            from screeninfo import get_monitors

            monitors = get_monitors()
            for monitor in monitors:
                if monitor.x <= x < monitor.x + monitor.width and monitor.y <= y < monitor.y + monitor.height:
                    return monitor.x, monitor.y, monitor.width, monitor.height
            if monitors:
                nearest = min(
                    monitors,
                    key=lambda m: (
                        max(m.x - x, 0, x - (m.x + m.width)) ** 2
                        + max(m.y - y, 0, y - (m.y + m.height)) ** 2
                    ),
                )
                return nearest.x, nearest.y, nearest.width, nearest.height
        except Exception:
            pass

        try:
            return (
                self.widget.winfo_vrootx(),
                self.widget.winfo_vrooty(),
                self.widget.winfo_vrootwidth(),
                self.widget.winfo_vrootheight(),
            )
        except tk.TclError:
            return 0, 0, self.widget.winfo_screenwidth(), self.widget.winfo_screenheight()


def _get_local_ffprobe_path() -> str:
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    candidates = [
        os.path.join(repo_root, "tools", "ffmpeg", "bin", "ffprobe.exe"),
        os.path.join(repo_root, "tools", "ffmpeg", "ffprobe.exe"),
        os.path.abspath(os.path.join("tools", "ffmpeg", "bin", "ffprobe.exe")),
        os.path.abspath(os.path.join("tools", "ffmpeg", "ffprobe.exe")),
    ]
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return "ffprobe"


def file_fingerprint(path: str) -> tuple[int, int] | None:
    """Return (mtime_ns, size) for cache invalidation, or None if unreadable."""
    try:
        st = os.stat(path)
        mtime_ns = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)))
        return (mtime_ns, int(st.st_size))
    except OSError:
        return None


def _extract_thumb_size(thumbnail: Any) -> tuple[int, int] | None:
    """Return (width, height) from a CTkImage or PIL Image if available."""
    if thumbnail is None:
        return None
    candidate = getattr(getattr(thumbnail, "_light_image", None), "size", None)
    if candidate is None:
        candidate = getattr(thumbnail, "size", None)
    if isinstance(candidate, (tuple, list)) and len(candidate) == 2:
        try:
            return (int(candidate[0]), int(candidate[1]))
        except (TypeError, ValueError):
            return None
    return None


class ThumbnailCache:
    """Thread-safe bounded LRU in-memory cache for video/image thumbnails."""

    _instance: ThumbnailCache | None = None

    def __new__(cls, *args: Any, **kwargs: Any) -> ThumbnailCache:
        if not cls._instance:
            cls._instance = super(ThumbnailCache, cls).__new__(cls)
            cls._instance._lock = threading.RLock()
            cls._instance.cache = OrderedDict()
            cls._instance.fingerprints: dict[str, tuple[int, int]] = {}
            cls._instance.sizes: dict[str, tuple[int, int]] = {}
            cls._instance.maxsize = 2500
            cls._instance.cache_dir: str | None = None
            cls._instance.stats = {"hits": 0, "misses": 0}
            cls._instance.cache_read_times: list[float] = []
        return cls._instance

    def __init__(
        self,
        maxsize: int | None = None,
        cache_dir: str | None = None,
        **kwargs: Any,
    ) -> None:
        with self._lock:
            if cache_dir is not None:
                self.cache_dir = cache_dir
            if maxsize is not None:
                self.maxsize = max(1, int(maxsize))
                while len(self.cache) > self.maxsize:
                    evicted_key, _ = self.cache.popitem(last=False)
                    self.fingerprints.pop(evicted_key, None)
                    self.sizes.pop(evicted_key, None)

    def get(
        self,
        path: str,
        memory_cache: bool = True,
        verify_stat: bool = True,
        expected_size: tuple[int, int] | None = None,
    ) -> Any:
        """Return cached thumbnail if present, matching size, and optionally matching stat.

        UI-thread scroll/render hot paths pass ``verify_stat=False`` to avoid
        synchronous ``os.stat()`` stalls; worker generation leaves ``verify_stat=True``.
        """
        if not memory_cache:
            return None

        exp_size: tuple[int, int] | None = None
        if expected_size is not None and len(expected_size) == 2:
            try:
                exp_size = (int(expected_size[0]), int(expected_size[1]))
            except (TypeError, ValueError):
                exp_size = None

        with self._lock:
            if path not in self.cache:
                self.stats["misses"] += 1
                return None

            entry = self.cache[path]
            if exp_size is not None:
                stored_size = self.sizes.get(path) or _extract_thumb_size(entry)
                if stored_size is not None and stored_size != exp_size:
                    self.cache.pop(path, None)
                    self.fingerprints.pop(path, None)
                    self.sizes.pop(path, None)
                    self.stats["misses"] += 1
                    return None

            stored_fp = self.fingerprints.get(path)
            if not verify_stat or stored_fp is None:
                self.cache.move_to_end(path)
                self.stats["hits"] += 1
                return entry

        # Perform filesystem stat outside the lock so UI lookups never stall on I/O.
        base_path = str(path).split("\x00", 1)[0]
        current_fp = file_fingerprint(base_path)

        with self._lock:
            if current_fp is None or current_fp != stored_fp:
                if self.fingerprints.get(path) == stored_fp:
                    self.cache.pop(path, None)
                    self.fingerprints.pop(path, None)
                    self.sizes.pop(path, None)
                self.stats["misses"] += 1
                return None

            if path in self.cache:
                entry = self.cache[path]
                if exp_size is not None:
                    stored_size = self.sizes.get(path) or _extract_thumb_size(entry)
                    if stored_size is not None and stored_size != exp_size:
                        self.cache.pop(path, None)
                        self.fingerprints.pop(path, None)
                        self.sizes.pop(path, None)
                        self.stats["misses"] += 1
                        return None
                self.cache.move_to_end(path)
                self.stats["hits"] += 1
                return entry

            self.stats["misses"] += 1
            return None

    def set(
        self,
        path: str,
        thumbnail: Any,
        memory_cache: bool = True,
        fingerprint: tuple[int, int] | None = None,
        size: tuple[int, int] | None = None,
    ) -> None:
        """Store a thumbnail with LRU eviction and optional size/fingerprint metadata."""
        if not memory_cache:
            return

        if fingerprint is None:
            base_path = str(path).split("\x00", 1)[0]
            fingerprint = file_fingerprint(base_path)

        norm_size: tuple[int, int] | None = None
        if size is not None and len(size) == 2:
            try:
                norm_size = (int(size[0]), int(size[1]))
            except (TypeError, ValueError):
                norm_size = None
        if norm_size is None:
            norm_size = _extract_thumb_size(thumbnail)

        with self._lock:
            self.cache[path] = thumbnail
            self.cache.move_to_end(path)
            if fingerprint is not None:
                self.fingerprints[path] = fingerprint
            else:
                self.fingerprints.pop(path, None)
            if norm_size is not None:
                self.sizes[path] = norm_size
            else:
                self.sizes.pop(path, None)

            while len(self.cache) > self.maxsize:
                evicted_key, _ = self.cache.popitem(last=False)
                self.fingerprints.pop(evicted_key, None)
                self.sizes.pop(evicted_key, None)

    def clear(self) -> None:
        """Clear the memory cache and reset statistics."""
        with self._lock:
            self.cache.clear()
            self.fingerprints.clear()
            self.sizes.clear()
            self.reset_stats()
        logging.info("ThumbnailCache memory cache cleared.")

    def discard_path(self, path: str) -> None:
        """Thread-safely remove exact and suffixed cache entries for a single path."""
        if not path:
            return
        try:
            target_norm = os.path.normcase(os.path.normpath(path))
        except Exception:
            target_norm = str(path)
        with self._lock:
            for direct in (path, target_norm):
                self.cache.pop(direct, None)
                self.fingerprints.pop(direct, None)
                self.sizes.pop(direct, None)
            for key in list(self.cache.keys()):
                base = str(key).split("\x00", 1)[0]
                try:
                    base_norm = os.path.normcase(os.path.normpath(base))
                except Exception:
                    base_norm = base
                if base_norm == target_norm:
                    self.cache.pop(key, None)
                    self.fingerprints.pop(key, None)
                    self.sizes.pop(key, None)

    def discard_under_directory(
        self, folder_path: str, normalize_path: Callable[[str], str]
    ) -> None:
        """Remove cached thumbnails whose path lies under folder_path (inclusive)."""
        if not folder_path:
            return
        try:
            norm_root = normalize_path(folder_path)
        except Exception:
            norm_root = os.path.normcase(os.path.normpath(folder_path))
        prefix = norm_root + os.sep
        removed = 0
        with self._lock:
            for key in list(self.cache.keys()):
                sk = str(key)
                base_path = sk.split("\x00", 1)[0]
                try:
                    nk = normalize_path(base_path)
                except Exception:
                    nk = os.path.normcase(os.path.normpath(base_path))
                if nk == norm_root or nk.startswith(prefix):
                    self.cache.pop(key, None)
                    self.fingerprints.pop(key, None)
                    self.sizes.pop(key, None)
                    removed += 1
        if removed:
            logging.info(
                "ThumbnailCache discarded %d in-memory entries under %s",
                removed,
                folder_path,
            )

    def cache_stats(self) -> dict[str, Any]:
        """Return cache statistics for debugging."""
        with self._lock:
            memory_usage_kb = sum(
                thumb.nbytes / 1024
                for thumb in self.cache.values()
                if hasattr(thumb, "nbytes")
            )
            hits = self.stats["hits"]
            misses = self.stats["misses"]
            avg_read_time_ms = (
                (sum(self.cache_read_times) / len(self.cache_read_times) * 1000)
                if self.cache_read_times
                else 0
            )
        return {
            "hits": hits,
            "misses": misses,
            "memory_usage_kb": memory_usage_kb,
            "avg_read_time_ms": avg_read_time_ms,
        }

    def reset_stats(self) -> None:
        """Reset hit/miss counters."""
        with self._lock:
            self.stats = {"hits": 0, "misses": 0}


def get_video_size(video_path: str) -> tuple[int | None, int | None]:
    """
    Return ``(width, height)`` for a video file.

    Uses ffprobe first, then OpenCV as a fallback.
    """
    try:
        startupinfo = None
        if os.name == "nt":
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW

        cmd = [
            _get_local_ffprobe_path(),
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-of",
            "json",
            video_path,
        ]

        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            startupinfo=startupinfo,
            timeout=2,
        )

        if result.stdout:
            info = json.loads(result.stdout)
            if "streams" in info and len(info["streams"]) > 0:
                width = int(info["streams"][0].get("width", 0))
                height = int(info["streams"][0].get("height", 0))
                if width > 0 and height > 0:
                    return width, height
    except Exception:
        pass

    if os.path.splitext(video_path)[1].lower() in _OPENCV_FRAGILE_VIDEO_EXTS:
        return None, None

    cap = None
    try:
        cap = cv2.VideoCapture(video_path)
        if not cap.isOpened():
            raise ValueError(f"Cannot open video file: {video_path}")

        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        return width, height
    except Exception as e:
        logging.error("Error getting video size for %s: %s", video_path, e)
        return None, None
    finally:
        if cap is not None:
            try:
                cap.release()
            except Exception:
                pass


def clear_video_header_cache() -> None:
    """Clear the session video header cache (e.g. on manual folder refresh)."""
    with _video_header_cache_lock:
        _video_header_cache.clear()


def is_video_header_cached(video_path: str) -> bool:
    """Return True if ``video_path`` already has a cached header entry (including 0x0)."""
    if not video_path or not isinstance(video_path, str):
        return False
    key = _norm_header_cache_key(video_path)
    with _video_header_cache_lock:
        return key in _video_header_cache


def get_cached_video_dimensions(video_path: str) -> tuple[int, int] | None:
    """Pure O(1) memory lookup; returns ``(width, height)`` when cached and > 0, else None."""
    if not video_path or not isinstance(video_path, str):
        return None
    key = _norm_header_cache_key(video_path)
    with _video_header_cache_lock:
        entry = _video_header_cache.get(key)
        if entry is None:
            return None
        w, h, _ = entry
        if w > 0 and h > 0:
            return w, h
        return None


def probe_video_header_fast(video_path: str) -> tuple[int, int, float]:
    """Return ``(width, height, duration_s)`` for any video container with caching.

    Uses in-process ``MediaInfo.parse`` first (~3-5 ms) and falls back to
    ``get_video_size`` (ffprobe/OpenCV) only when MediaInfo yields no dimensions.
    Negative results ``(0, 0, 0.0)`` are cached for existing files so corrupt or
    audio-only files are not re-probed repeatedly.
    """
    if not video_path or not isinstance(video_path, str):
        return 0, 0, 0.0

    key = _norm_header_cache_key(video_path)
    with _video_header_cache_lock:
        cached = _video_header_cache.get(key)
        if cached is not None:
            _video_header_cache.move_to_end(key)
            return cached

    if not os.path.isfile(video_path):
        return 0, 0, 0.0

    width = 0
    height = 0
    duration = 0.0

    try:
        with _mediainfo_lock:
            info = MediaInfo.parse(video_path)
        general_track = next((t for t in info.tracks if t.track_type == "General"), None)
        video_track = next((t for t in info.tracks if t.track_type == "Video"), None)

        if video_track is not None:
            raw_w = getattr(video_track, "width", None)
            raw_h = getattr(video_track, "height", None)
            if raw_w and raw_h:
                width = int(raw_w)
                height = int(raw_h)

        raw_dur = getattr(general_track, "duration", None) if general_track else None
        if not raw_dur and video_track is not None:
            raw_dur = getattr(video_track, "duration", None)
        if raw_dur:
            try:
                duration = float(raw_dur) / 1000.0
            except (TypeError, ValueError):
                duration = 0.0
    except Exception as e:
        logging.debug("MediaInfo header probe failed for %s: %s", video_path, e)

    if width <= 0 or height <= 0:
        try:
            fb_w, fb_h = get_video_size(video_path)
            if fb_w and fb_h:
                width = int(fb_w)
                height = int(fb_h)
        except Exception as e:
            logging.debug("Fallback get_video_size failed for %s: %s", video_path, e)

    if width <= 0 or height <= 0:
        width = 0
        height = 0
    if duration <= 0.0:
        duration = 0.0

    result = (width, height, duration)
    _store_video_header_cache(key, result)
    return result


def create_menu(app: Any, parent: Any) -> Menu:
    """
    Build a themed Tkinter menu and wrap add_* so menu use triggers the app's
    interaction guard when present.
    """
    menu = Menu(parent, tearoff=0)
    menu.configure(
        background=app.BackroundColor,
        foreground=app.thumb_TextColor,
        activebackground="#404040",
        activeforeground="white",
        relief="sunken",
        activeborderwidth=0,
        borderwidth=0,
        font=("Helvetica", 12),
        # Checkmarks / radio dots stay visible on dark menu backgrounds (Windows Tk).
        selectcolor="#d0d0d0",
    )

    def wrap_method(original_method: Any) -> Any:
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            original_command = kwargs.get("command")
            if original_command:
                def wrapped_command(*a: Any, **kw: Any) -> Any:
                    if hasattr(app, "_mark_menu_interaction"):
                        app._mark_menu_interaction()
                    return original_command(*a, **kw)

                kwargs["command"] = wrapped_command
            return original_method(*args, **kwargs)

        return wrapper

    menu.add_command = wrap_method(menu.add_command)
    menu.add_checkbutton = wrap_method(menu.add_checkbutton)
    menu.add_radiobutton = wrap_method(menu.add_radiobutton)

    return menu


def extract_video_info(file_path: str) -> dict[str, Any]:
    """Extract video/audio metadata (codec, fps, bitrate, color, audio) via pymediainfo."""
    result: dict[str, Any] = {
        "width": None,
        "height": None,
        "duration": None,
        "codec": None,
        "fps": None,
        "bitrate": None,
        "compression": None,
        "bit_depth": None,
        "color_space": None,
        "chroma_subsampling": None,
        "audio_codec": None,
        "audio_channels": None,
        "audio_sample_rate": None,
        "audio_bitrate": None,
        "scan_type": None,
        "encoder_library": None,
        "compression_ratio": None,
    }

    try:
        with _mediainfo_lock:
            info = MediaInfo.parse(file_path)
        general_track = next((t for t in info.tracks if t.track_type == "General"), None)
        video_track = next((t for t in info.tracks if t.track_type == "Video"), None)
        audio_track = next((t for t in info.tracks if t.track_type == "Audio"), None)

        duration = getattr(general_track, "duration", None) if general_track else None
        if not duration and video_track:
            duration = getattr(video_track, "duration", None)
        if duration:
            try:
                result["duration"] = float(duration) / 1000.0
            except (TypeError, ValueError):
                pass

        if video_track:
            width = getattr(video_track, "width", None)
            height = getattr(video_track, "height", None)
            result["width"] = int(width) if width else None
            result["height"] = int(height) if height else None
            result["codec"] = video_track.codec_id or video_track.codec or video_track.format
            result["fps"] = float(video_track.frame_rate) if video_track.frame_rate else None
            result["bitrate"] = int(video_track.bit_rate) if video_track.bit_rate else None
            result["compression"] = video_track.compression_mode or None

            bit_depth = getattr(video_track, "bit_depth", None)
            result["bit_depth"] = int(bit_depth) if bit_depth else None
            result["color_space"] = (
                getattr(video_track, "color_primaries", None)
                or getattr(video_track, "colour_primaries", None)
            )
            result["chroma_subsampling"] = getattr(video_track, "chroma_subsampling", None)

            result["scan_type"] = getattr(video_track, "scan_type", None)
            result["encoder_library"] = (
                getattr(video_track, "writing_library", None)
                or getattr(video_track, "encoded_library", None)
            )

            try:
                w = int(video_track.width or 0)
                h = int(video_track.height or 0)
                fps = result["fps"] or 0
                depth = result["bit_depth"] or 8
                actual_br = result["bitrate"] or 0
                if w and h and fps and actual_br:
                    uncompressed = w * h * fps * depth * 1.5
                    result["compression_ratio"] = round(uncompressed / actual_br, 1)
            except Exception:
                pass

        if audio_track:
            result["audio_codec"] = (
                getattr(audio_track, "codec_id", None)
                or getattr(audio_track, "commercial_name", None)
                or getattr(audio_track, "format", None)
            )
            ch = getattr(audio_track, "channel_s", None)
            if ch is not None:
                ch = int(ch)
                result["audio_channels"] = {
                    1: "Mono",
                    2: "Stereo",
                    6: "5.1",
                    8: "7.1",
                }.get(ch, f"{ch} ch")
            sr = getattr(audio_track, "sampling_rate", None)
            result["audio_sample_rate"] = f"{int(sr) // 1000} kHz" if sr else None
            result["audio_bitrate"] = int(audio_track.bit_rate) if audio_track.bit_rate else None

    except Exception as e:
        logging.error("Failed to extract media info from %s: %s", file_path, e)

    if result["width"] and result["height"]:
        _store_video_header_cache(
            _norm_header_cache_key(file_path),
            (
                int(result["width"]),
                int(result["height"]),
                float(result["duration"] or 0.0),
            ),
        )

    return result


def parse_srt_file(path: str) -> list[dict[str, Any]]:
    """Parse a simple SRT file into a list of dicts with ``start`` (seconds) and ``text``."""
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        content = f.read()

    pattern = re.compile(
        r"(\d+)\s+(\d{2}:\d{2}:\d{2},\d{3}) --> .*?\s+(.*?)\s*(?=\d+\s+\d{2}|\Z)",
        re.DOTALL,
    )
    subtitles: list[dict[str, Any]] = []
    for match in pattern.finditer(content):
        start_time_str = match.group(2).replace(",", ".")
        text = match.group(3).strip()
        h, m, s = map(float, start_time_str.split(":"))
        start_seconds = h * 3600 + m * 60 + s
        subtitles.append({"start": start_seconds, "text": text})
    return subtitles


class ResolvedDirectoryPath(NamedTuple):
    """Result of smart directory path resolution from user input / clipboard."""

    path: str
    from_file: bool = False
    unchecked_unc: bool = False


_INVISIBLE_PATH_CHARS_RE = re.compile(
    r"[\ufeff\u200b-\u200f\u202a-\u202e\u2060\u2066-\u2069\x00-\x08\x0b\x0c\x0e-\x1f]"
)
_QUOTE_CHARS = "\"'`\u201c\u201d\u201e\u2018\u2019\u00ab\u00bb"
_BRACKET_PAIRS = (("(", ")"), ("[", "]"), ("{", "}"), ("<", ">"))
_ALL_EDGE_BRACKETS = "()[]{}<>"
_TRAILING_JUNK = ",;."
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:(?:[\\/]|$)")
_EMBEDDED_WIN_PATH_RE = re.compile(
    r"([A-Za-z]:[\\/][^\r\n<>|*?\"]*|\\\\[^\\/\s]+[\\/][^\r\n<>|*?\"]*)"
)


def _strip_invisible_path_chars(text: str) -> str:
    cleaned = _INVISIBLE_PATH_CHARS_RE.sub("", text)
    return cleaned.replace("\u00a0", " ")


def _looks_like_explicit_path(candidate: str) -> bool:
    """Require an absolute / drive / UNC / home / env-var path so random words never match CWD."""
    if not candidate:
        return False
    if candidate.startswith(("\\\\", "//", "~")):
        return True
    if _WIN_DRIVE_RE.match(candidate):
        return True
    if candidate.lower().startswith("file://"):
        return True
    if os.name != "nt" and candidate.startswith("/"):
        return True
    if "%" in candidate:
        expanded = os.path.expandvars(candidate)
        if expanded != candidate and (
            os.path.isabs(expanded) or _WIN_DRIVE_RE.match(expanded)
        ):
            return True
    return False


def _normalize_path_candidate(raw: str) -> str:
    s = raw.strip()
    if not s:
        return ""

    # Handle file:// / file:/// URIs copied from browsers or Electron apps.
    low = s.lower()
    if low.startswith("file://"):
        body = s[7:]
        if body.lower().startswith("localhost/"):
            body = body[len("localhost") :]
        body = unquote(body)
        if os.name == "nt":
            if len(body) >= 3 and body[0] == "/" and body[2] == ":" and body[1].isalpha():
                body = body[1:]
            elif not body.startswith("/") and "/" in body:
                # file://server/share/dir -> \\server\share\dir
                body = "\\\\" + body
        s = body

    # Expand ~ and %ENV% variables.
    if s.startswith("~"):
        s = os.path.expanduser(s)
    if "%" in s:
        s = os.path.expandvars(s)

    if os.name == "nt":
        is_unc = s.startswith("\\\\") or s.startswith("//")
        s = s.replace("/", "\\")
        if is_unc:
            rest = re.sub(r"\\{2,}", r"\\", s.lstrip("\\"))
            s = "\\\\" + rest
        else:
            s = re.sub(r"\\{2,}", r"\\", s)
        # Bare drive letter "E:" -> "E:\" so we don't resolve relative to that drive's CWD.
        if len(s) == 2 and s[0].isalpha() and s[1] == ":":
            s = s + "\\"

    return s


def _probe_directory_candidate(
    candidate: str,
    *,
    allow_file_parent: bool = True,
    check_unc: bool = True,
    seen: set[str] | None = None,
) -> ResolvedDirectoryPath | None:
    if not candidate or len(candidate) > 4096:
        return None
    if not _looks_like_explicit_path(candidate):
        return None

    norm = _normalize_path_candidate(candidate)
    if not norm:
        return None

    if seen is not None:
        key = norm.lower() if os.name == "nt" else norm
        if key in seen:
            return None
        seen.add(key)

    if os.name == "nt" and norm.startswith("\\\\") and not check_unc:
        # Avoid blocking the UI on offline UNC shares during hover tooltip previews.
        parts = [p for p in norm.lstrip("\\").split("\\") if p]
        if len(parts) >= 2:
            return ResolvedDirectoryPath(path=os.path.normpath(norm), from_file=False, unchecked_unc=True)
        return None

    try:
        if os.path.isdir(norm):
            return ResolvedDirectoryPath(path=os.path.normpath(norm), from_file=False)
        if allow_file_parent and os.path.isfile(norm):
            parent = os.path.dirname(os.path.normpath(norm))
            if parent and os.path.isdir(parent):
                return ResolvedDirectoryPath(path=parent, from_file=True)
    except OSError:
        return None
    return None


def _strip_quotes_and_spaces(text: str) -> str:
    s = text.strip()
    for _ in range(4):
        prev = s
        s = s.strip().strip(_QUOTE_CHARS).strip()
        if s == prev:
            break
    return s


def _resolve_single_line(
    line: str,
    *,
    allow_file_parent: bool = True,
    check_unc: bool = True,
    seen: set[str],
) -> ResolvedDirectoryPath | None:
    # Step 1: Exact text after trimming whitespace and invisible characters.
    # Protects real folder names containing brackets/parens like "E:\Filmy (2024)".
    base = _strip_invisible_path_chars(line).strip()
    if not base:
        return None

    hit = _probe_directory_candidate(
        base, allow_file_parent=allow_file_parent, check_unc=check_unc, seen=seen
    )
    if hit is not None:
        return hit

    # Step 2: Strip surrounding/unmatched quotes & backticks + spaces.
    unquoted = _strip_quotes_and_spaces(base)
    hit = _probe_directory_candidate(
        unquoted, allow_file_parent=allow_file_parent, check_unc=check_unc, seen=seen
    )
    if hit is not None:
        return hit

    # Step 3: Iteratively peel paired outer brackets, stray leading/trailing brackets,
    # quotes, and trailing punctuation (",", ";", ".").
    cur = unquoted
    for _ in range(8):
        progressed = False

        # 3a. Peel paired outer brackets e.g. (E:\Filmy (2024)) -> E:\Filmy (2024)
        # First probe single-side trims so "(E:\Filmy (2024)" keeps its real trailing ")".
        for open_b, close_b in _BRACKET_PAIRS:
            if len(cur) >= 2 and cur[0] == open_b and cur[-1] == close_b:
                for side_try in (
                    _strip_quotes_and_spaces(cur[1:]),
                    _strip_quotes_and_spaces(cur[:-1]),
                ):
                    hit = _probe_directory_candidate(
                        side_try,
                        allow_file_parent=allow_file_parent,
                        check_unc=check_unc,
                        seen=seen,
                    )
                    if hit is not None:
                        return hit
                nxt = _strip_quotes_and_spaces(cur[1:-1])
                if nxt != cur:
                    cur = nxt
                    progressed = True
                    hit = _probe_directory_candidate(
                        cur, allow_file_parent=allow_file_parent, check_unc=check_unc, seen=seen
                    )
                    if hit is not None:
                        return hit

        # 3b. Peel stray leading bracket / quote / whitespace
        if cur and cur[0] in _ALL_EDGE_BRACKETS + _QUOTE_CHARS + " \t":
            nxt = _strip_quotes_and_spaces(cur[1:])
            if nxt != cur:
                cur = nxt
                progressed = True
                hit = _probe_directory_candidate(
                    cur, allow_file_parent=allow_file_parent, check_unc=check_unc, seen=seen
                )
                if hit is not None:
                    return hit

        # 3c. Peel stray trailing bracket / punctuation / quote / whitespace
        if cur and cur[-1] in _ALL_EDGE_BRACKETS + _TRAILING_JUNK + _QUOTE_CHARS + " \t":
            nxt = _strip_quotes_and_spaces(cur[:-1])
            if nxt != cur:
                cur = nxt
                progressed = True
                hit = _probe_directory_candidate(
                    cur, allow_file_parent=allow_file_parent, check_unc=check_unc, seen=seen
                )
                if hit is not None:
                    return hit

        if not progressed:
            break

    # Step 4: Missing closing bracket at the end of a folder name (e.g. "E:\Filmy (2024").
    for candidate_root in (unquoted, cur):
        if not candidate_root:
            continue
        leaf = os.path.basename(candidate_root.rstrip("\\/"))
        for open_b, close_b in _BRACKET_PAIRS:
            diff = leaf.count(open_b) - leaf.count(close_b)
            if 0 < diff <= 2:
                repaired = candidate_root + (close_b * diff)
                hit = _probe_directory_candidate(
                    repaired, allow_file_parent=allow_file_parent, check_unc=check_unc, seen=seen
                )
                if hit is not None:
                    return hit

    # Step 5: Extract embedded Windows drive or UNC path from surrounding text
    # (e.g. 'cd "E:\foo\bar"', 'Folder: E:\foo\bar (12 items)').
    for match in _EMBEDDED_WIN_PATH_RE.finditer(base):
        sub = _strip_quotes_and_spaces(match.group(1))
        if not sub:
            continue
        # Test full match and progressively trimmed trailing brackets/punctuation/spaces.
        trim_cur = sub
        for _ in range(8):
            hit = _probe_directory_candidate(
                trim_cur, allow_file_parent=allow_file_parent, check_unc=check_unc, seen=seen
            )
            if hit is not None:
                return hit
            if trim_cur and trim_cur[-1] in _ALL_EDGE_BRACKETS + _TRAILING_JUNK + _QUOTE_CHARS + " \t":
                trim_cur = _strip_quotes_and_spaces(trim_cur[:-1])
            else:
                break
        # Also handle trailing parenthetical note like "E:\foo\bar (12 files)"
        paren_idx = sub.rfind(" (")
        if paren_idx > 2:
            hit = _probe_directory_candidate(
                sub[:paren_idx].strip(),
                allow_file_parent=allow_file_parent,
                check_unc=check_unc,
                seen=seen,
            )
            if hit is not None:
                return hit

    # Step 6: Last-resort cleanup of accidental spaces around backslashes ("E:\foo \ bar").
    if os.name == "nt" and cur and "\\" in cur:
        collapsed = re.sub(r"\s*\\\s*", r"\\", cur)
        if collapsed != cur:
            hit = _probe_directory_candidate(
                collapsed, allow_file_parent=allow_file_parent, check_unc=check_unc, seen=seen
            )
            if hit is not None:
                return hit

    return None


def resolve_directory_path_info(
    raw: str | None,
    *,
    allow_file_parent: bool = True,
    check_unc: bool = True,
) -> ResolvedDirectoryPath | None:
    """Resolve messy user/clipboard input into an existing directory path.

    Tries exact trimmed text first (preserving valid folder names that contain
    spaces or brackets), then applies progressively looser repairs (quotes,
    slanted/doubled slashes, ``file://`` URLs, stray/missing brackets, embedded
    paths). Only accepts a repaired candidate if it exists on disk.
    """
    if not raw or not isinstance(raw, str):
        return None

    snippet = raw[:8192]
    lines = [ln for ln in snippet.splitlines() if _strip_invisible_path_chars(ln).strip()]
    if not lines:
        return None

    seen: set[str] = set()
    for line in lines[:5]:
        hit = _resolve_single_line(
            line,
            allow_file_parent=allow_file_parent,
            check_unc=check_unc,
            seen=seen,
        )
        if hit is not None:
            return hit
    return None


def resolve_directory_path(
    raw: str | None,
    *,
    allow_file_parent: bool = True,
) -> str | None:
    """Return an existing normalized directory path from messy input, or None."""
    hit = resolve_directory_path_info(raw, allow_file_parent=allow_file_parent, check_unc=True)
    return hit.path if hit is not None else None
