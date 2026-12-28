"""
VLC-backed video player, audio device listing, and GPU vendor hint for Vibe Player.

``VideoPlayer`` handles playback, seek, volume, bookmarks, loop regions, and playlist hooks;
supports embedded preview mode for the info panel.
"""

from __future__ import annotations

import queue
import threading
import tkinter as tk
from tkinter import PhotoImage, ttk

import chardet
import customtkinter as ctk
import vlc
from pynput import mouse
from PIL import Image, ImageGrab, ImageOps, ImageTk
from screeninfo import get_monitors

from file_operations import *
from playlist import PlaylistManager
import tempfile
import os
import subprocess
import time
import tkinter.font as tkfont
import sys
import ctypes
# from gui_elements import create_menu
from utils import create_menu
from gui_elements import (
    append_rating_submenu,
    format_hud_rating_suffix,
    rating_vlc_marquee_color,
    _current_file_rating,
)
from hotkeys import DEFAULT_HOTKEYS, DOCUMENTED_EXTRA_HOTKEYS, menu_accel
from external_apps import append_external_apps_cascade
import logging

import tkinterdnd2 as dnd
from vtp_constants import VIDEO_FORMATS
from vtp_mixin_dnd import VtpDndMixin
from bookmark_manager import BookmarkManager, DEFAULT_BOOKMARK_COLOR

_audio_devices_cache = None
_VLC_INSTANCE_INIT_LOCK = threading.Lock()

_LEGACY_MPEG_PLAYBACK_EXTS = (
    ".mpg",
    ".mpeg",
    ".vob",
    ".m2v",
    ".m1v",
    ".ts",
    ".mts",
    ".m2ts",
)


def _log_vlc_timing(label: str, start_time: float) -> None:
    logging.info("[VLC TIMING] %s: %.3fs", label, time.perf_counter() - start_time)


def _log_player_timing(label: str, start_time: float) -> None:
    logging.info("[VideoPlayer TIMING] %s: %.3fs", label, time.perf_counter() - start_time)


def _spawn_daemon_thread(target, *, name: str) -> None:
    """
    Start a dedicated daemon thread via ``tk_font_gc_fix.spawn_daemon``.

    Why: Keeps ``threading.Thread.start()`` off the Tk main thread (avoiding bootstrap GC
    deadlocks against Tcl) while still giving potentially blocking/long-lived VLC work its
    own daemon thread so shared ``UiSpawn`` workers are never starved.
    """
    try:
        from tk_font_gc_fix import spawn_daemon as _ui_spawn_daemon

        _ui_spawn_daemon(target, name=name)
    except Exception:
        threading.Thread(target=target, name=name, daemon=True).start()


def _vlc_stop_in_background(player) -> threading.Event:
    """
    Start ``player.stop()`` on a daemon thread. Never call this on the UI thread
    synchronously, and never pump Tk ``update()`` while waiting — a timer callback
    (timeline ``get_time``) can deadlock with ``libvlc_media_player_stop``.
    """
    done = threading.Event()
    if player is None:
        done.set()
        return done

    def _run() -> None:
        try:
            player.stop()
        except Exception as exc:
            logging.info("[Cleanup][VLC] background player.stop() failed: %s", exc)
        finally:
            done.set()

    _spawn_daemon_thread(_run, name="vlc-stop")
    return done


def _vlc_stop_with_timeout(player, *, timeout_s: float = 1.5) -> bool:
    """Wait briefly for background stop. No Tk pumping. Returns True if finished."""
    done = _vlc_stop_in_background(player)
    if done.wait(timeout=max(0.05, float(timeout_s))):
        return True
    logging.error(
        "[Cleanup][VLC] player.stop() timed out after %.1fs — continuing "
        "(D3D11/HW decode teardown still running in background)",
        timeout_s,
    )
    return False


def _vlc_release_chain_in_background(player, instance=None) -> threading.Event:
    """
    stop -> media detach -> player.release -> instance.release on a daemon thread.

    Returns an Event that is set once ``player.release()`` has completed (and before
    ``instance.release()``). Destroying the parent Tk HWND before libVLC finishes
    tearing down its D3D11/DXVA2 video output causes 0xC0000005 access violations.
    """
    hwnd_safe = threading.Event()
    if player is None:
        hwnd_safe.set()
        if instance is not None:
            def _release_only_instance() -> None:
                try:
                    instance.release()
                except Exception as exc:
                    logging.info("[Cleanup][VLC] orphan instance.release() failed: %s", exc)

            _spawn_daemon_thread(_release_only_instance, name="vlc-release-chain")
        return hwnd_safe

    def _run() -> None:
        try:
            try:
                vlc_state = getattr(vlc, "State", None)
                try:
                    st = player.get_state()
                except Exception:
                    st = None
                ended_states = (
                    (
                        vlc_state.Ended,
                        vlc_state.Stopped,
                        vlc_state.Error,
                        vlc_state.NothingSpecial,
                    )
                    if vlc_state is not None
                    else ()
                )
                already_ended = st in ended_states
                if not already_ended:
                    if vlc_state is not None and st == vlc_state.Paused:
                        # Unpausing before stop avoids paused D3D11/DXVA2 stop stalls on Windows;
                        # mute first so resuming for teardown never emits an audio blip.
                        try:
                            player.audio_set_mute(True)
                        except Exception:
                            pass
                        try:
                            player.set_pause(0)
                        except Exception:
                            pass
                    try:
                        player.stop()
                    except Exception:
                        pass
                try:
                    m = player.get_media()
                    if m is not None:
                        player.set_media(None)
                        m.release()
                except Exception:
                    pass
                try:
                    player.release()
                except Exception:
                    pass
            finally:
                hwnd_safe.set()

            if instance is not None:
                try:
                    instance.release()
                except Exception:
                    pass
        except Exception as exc:
            logging.info("[Cleanup][VLC] background release chain failed: %s", exc)

    _spawn_daemon_thread(_run, name="vlc-release-chain")
    return hwnd_safe


def _vlc_release_player_in_background(
    player,
    instance=None,
    *,
    done_event: threading.Event | None = None,
) -> threading.Event:
    """Release an already-stopped retired MediaPlayer (and optional Instance) off the UI thread."""
    done = done_event if done_event is not None else threading.Event()

    def _run() -> None:
        try:
            try:
                if player is not None:
                    try:
                        player.release()
                    except Exception as exc:
                        logging.info("[Cleanup][VLC] retired player.release() failed: %s", exc)
            finally:
                done.set()
            if instance is not None:
                try:
                    instance.release()
                except Exception as exc:
                    logging.info("[Cleanup][VLC] retired instance.release() failed: %s", exc)
        except Exception as exc:
            logging.info("[Cleanup][VLC] retired release failed: %s", exc)

    _spawn_daemon_thread(_run, name="vlc-release-retired")
    return done


class _VlcAsyncStop:
    """
    Coordinate background ``player.stop()`` + media detach/release for a single MediaPlayer.

    Why: Calling ``set_media()`` or ``set_hwnd(0)`` while ``libvlc_media_player_stop`` is still
    running on a background thread deadlocks on libVLC's ``object_lock`` vs Win32 D3D11 HWND
    messages. If stop exceeds the budget, the caller retires this coordinator and replaces the
    ``MediaPlayer`` instead of touching the wedged one again.
    """

    def __init__(self, player) -> None:
        self.player = player
        self.done = threading.Event()
        self.release_done = threading.Event()
        self.started_mono = time.monotonic()
        self._lock = threading.Lock()
        self._retired = False
        self._release_instance = None
        self._worker_finished = False

    def start(self) -> None:
        """Spawn the background stop/media-release work on its own dedicated daemon thread."""
        player = self.player

        def _run() -> None:
            try:
                if player is not None:
                    try:
                        player.stop()
                    except Exception as exc:
                        logging.info("[Cleanup][VLC] background player.stop() failed: %s", exc)
                    try:
                        m = player.get_media()
                        if m is not None:
                            player.set_media(None)
                            m.release()
                    except Exception as exc:
                        logging.info("[Cleanup][VLC] background media detach/release failed: %s", exc)
            finally:
                with self._lock:
                    self._worker_finished = True
                    should_release_player = self._retired
                    inst_to_release = self._release_instance if self._retired else None
                    self._release_instance = None
                self.done.set()
                if should_release_player:
                    try:
                        if player is not None:
                            try:
                                player.release()
                            except Exception as exc:
                                logging.info("[Cleanup][VLC] retired player.release() failed: %s", exc)
                    finally:
                        self.release_done.set()
                if inst_to_release is not None:
                    try:
                        inst_to_release.release()
                    except Exception as exc:
                        logging.info("[Cleanup][VLC] retired instance.release() failed: %s", exc)

        _spawn_daemon_thread(_run, name="vlc-stop")

    def retire(self, release_instance=None) -> threading.Event:
        """Mark this player retired so it is released once background stop finishes (or now if done)."""
        with self._lock:
            was_retired = self._retired
            self._retired = True
            if release_instance is not None:
                self._release_instance = release_instance
            already_done = self._worker_finished
            inst_now = self._release_instance if already_done else None
            if already_done:
                self._release_instance = None
        if already_done and not was_retired:
            _vlc_release_player_in_background(
                self.player,
                inst_now,
                done_event=self.release_done,
            )
        return self.release_done


def _dnd_tk_surface(widget):
    """Plain Tk widget for tkinterdnd2 (CustomTkinter hosts use ``_canvas``)."""
    if widget is None:
        return None
    if hasattr(widget, "drop_target_register"):
        return widget
    inner = getattr(widget, "_canvas", None)
    if inner is not None and hasattr(inner, "drop_target_register"):
        return inner
    return None


def get_gpu_vendor() -> str:
    """
    Detects the GPU vendor by querying Windows WMI.

    Returns 'NVIDIA', 'AMD', or 'OTHER' based on the installed GPU name.
    Falls back to 'OTHER' if detection fails.
    """
    try:
        result = subprocess.run(
            ["wmic", "path", "win32_VideoController", "get", "name"],
            capture_output=True, text=True, timeout=5
        )
        output = result.stdout.upper()
        if "NVIDIA" in output:
            return "NVIDIA"
        if "AMD" in output or "RADEON" in output:
            return "AMD"
    except Exception as e:
        logging.warning(f"[GPU] Failed to detect GPU vendor: {e}")
    return "OTHER"

def get_audio_devices():
    """
    Returns a cached list of AUDIO OUTPUT devices.
    If the cache is empty, it queries the sounddevice library.
    """
    global _audio_devices_cache
    if _audio_devices_cache is None:
        try:
            import sounddevice as sd
            all_devices = sd.query_devices()
            # Filter only devices that have output channels
            _audio_devices_cache = [
                d for d in all_devices if d['max_output_channels'] > 0
            ]
            logging.info(f"[AudioDevice] Found and filtered {len(_audio_devices_cache)} output devices.")
        except Exception as e:
            logging.info(f"[AudioDevice] Failed to query devices: {e}")
            _audio_devices_cache = []
    return _audio_devices_cache


# Windows-only libVLC modules — passing these on Linux makes vlc.Instance() return None.
_WIN_ONLY_VOUT = frozenset({"direct3d11", "direct3d9", "glwin32"})
_WIN_ONLY_AOUT = frozenset({"waveout", "directsound", "wasapi", "mmdevice"})
_WIN_ONLY_HW = frozenset({"dxva2", "d3d11va"})


def embed_vlc_window(player, window_id: int) -> None:
    """Attach libVLC output to a Tk window id (HWND / X11 / Cocoa)."""
    if player is None:
        return
    wid = int(window_id or 0)
    if sys.platform == "win32":
        player.set_hwnd(wid)
    elif sys.platform == "darwin" and hasattr(player, "set_nsobject"):
        player.set_nsobject(wid)
    elif hasattr(player, "set_xwindow"):
        player.set_xwindow(wid)
    elif hasattr(player, "set_hwnd"):
        player.set_hwnd(wid)


def _build_vlc_options(
    *,
    video_path: str | None,
    controller,
    video_output: str,
    audio_output: str,
    hardware_decoding: str,
    audio_device: str,
    use_gpu_upscale: bool,
    log_precheck: bool = True,
) -> tuple[list[str], bool, str, str]:
    is_windows = sys.platform == "win32"
    legacy_mpeg_profile = (
        os.path.splitext(str(video_path or ""))[1].lower()
        in _LEGACY_MPEG_PLAYBACK_EXTS
    )
    effective_video_output = "direct3d9" if legacy_mpeg_profile else video_output
    effective_hw_decoding = "none" if legacy_mpeg_profile else hardware_decoding
    # GPU upscale path forces D3D11 — Windows only.
    effective_gpu_upscale = bool(use_gpu_upscale) and not legacy_mpeg_profile and is_windows

    if not is_windows:
        # Drop Windows-only modules that crash libvlc_new on Linux/macOS.
        if (effective_video_output or "").lower() in _WIN_ONLY_VOUT:
            effective_video_output = ""
        if (effective_hw_decoding or "").lower() in _WIN_ONLY_HW:
            effective_hw_decoding = "any"
        if (audio_output or "").lower() in _WIN_ONLY_AOUT:
            audio_output = "default"

    if log_precheck:
        logging.info("--- [VLC PRE-CHECK] ---")
        logging.info(f"  > Video Output: {effective_video_output or '(auto)'}")
        logging.info(f"  > Audio Output: {audio_output}")
        logging.info(f"  > HW Decoding: {effective_hw_decoding}")
        logging.info(f"  > Audio Device: {audio_device}")
        logging.info(f"  > GPU Upscale: {effective_gpu_upscale}")
        if legacy_mpeg_profile:
            logging.info(
                "[VLC Legacy] Using stable MPEG profile for %s: direct3d9 + software decode, filters disabled.",
                os.path.basename(str(video_path or "")),
            )
        logging.info("-------------------------")

    if effective_gpu_upscale:
        gpu_start = time.perf_counter()
        gpu_vendor = get_gpu_vendor()
        _log_vlc_timing("get_gpu_vendor", gpu_start)
        logging.info(f"[GPU Upscale] Detected vendor: {gpu_vendor}. Enabling GPU upscaling mode.")
        # RTX Video Super Resolution requires the D3D11VA hardware decoder specifically.
        # --avcodec-hw=any may fall back to the older DXVA2 path which bypasses RTX VSR.
        # d3d11va keeps decoded frames in GPU memory as D3D11 textures, which is the
        # prerequisite for the NVIDIA driver to intercept and apply Super Resolution.
        # AMD FSR similarly needs the D3D11 presentation path.
        vlc_options = [
            '--vout=direct3d11',
            '--avcodec-hw=d3d11va',
            '--file-logging',
            '--logfile=vlc-log.txt',
        ]
        logging.info(f"[GPU Upscale] Args: --vout=direct3d11 --avcodec-hw=d3d11va  (vendor={gpu_vendor})")
    else:
        vlc_options = [
            '--file-logging',
            '--logfile=vlc-log.txt',
        ]
        if effective_video_output:
            vlc_options.insert(0, f'--vout={effective_video_output}')
        if effective_hw_decoding:
            vlc_options.insert(1 if effective_video_output else 0, f'--avcodec-hw={effective_hw_decoding}')

    # Optional video quality filters configured in app preferences.
    # VLC accepts multiple filters as a colon-separated chain.
    filter_chain = []
    if not legacy_mpeg_profile and getattr(controller, "vlc_enable_postproc", False):
        filter_chain.append("postproc")
        postproc_q = int(getattr(controller, "vlc_postproc_quality", 6))
        postproc_q = max(0, min(6, postproc_q))
        vlc_options.append(f'--postproc-q={postproc_q}')
    if not legacy_mpeg_profile and getattr(controller, "vlc_enable_gradfun", False):
        filter_chain.append("gradfun")
    if filter_chain:
        vlc_options.append(f'--video-filter={":".join(filter_chain)}')
    if not legacy_mpeg_profile and getattr(controller, "vlc_enable_deinterlace", False):
        vlc_options.append('--deinterlace=1')
    if getattr(controller, "vlc_skiploopfilter_disable", False):
        vlc_options.append('--avcodec-skiploopfilter=0')

    has_explicit_device = bool(audio_device and str(audio_device).strip())

    if is_windows:
        if audio_output and audio_output not in ("", "default", "directsound"):
            if audio_output in ("wasapi", "mmdevice") and not has_explicit_device:
                vlc_options.append('--aout=waveout')
                logging.info(
                    "[VLC Audio] '%s' bez explicitního zařízení -> fallback na waveout",
                    audio_output,
                )
            else:
                vlc_options.append(f'--aout={audio_output}')
        elif audio_output == 'directsound' and has_explicit_device:
            vlc_options.append('--aout=directsound')
        else:
            vlc_options.append('--aout=waveout')
            logging.info("[VLC Audio] Používám waveout (nejkompatibilnější, nevyžaduje exkluzivní přístup)")

        if audio_output == 'directsound' and has_explicit_device:
            vlc_options.append(f'--directx-audio-device={audio_device}')
    else:
        # Let libVLC pick pulse/alsa unless the user explicitly chose a Linux module.
        if audio_output and audio_output not in ("", "default"):
            vlc_options.append(f'--aout={audio_output}')
            logging.info("[VLC Audio] Using explicit aout=%s", audio_output)
        else:
            logging.info("[VLC Audio] Using libVLC default audio output (Linux/macOS)")

    return vlc_options, effective_gpu_upscale, effective_video_output or "", effective_hw_decoding


def prewarm_vlc_instance(
    *,
    controller,
    video_output: str,
    audio_output: str,
    hardware_decoding: str,
    audio_device: str,
    use_gpu_upscale: bool,
) -> None:
    warmup_start = time.perf_counter()
    logging.info("[VLC Warmup] Starting background libVLC warm-up.")
    try:
        vlc_options, _, _, _ = _build_vlc_options(
            video_path=None,
            controller=controller,
            video_output=video_output,
            audio_output=audio_output,
            hardware_decoding=hardware_decoding,
            audio_device=audio_device,
            use_gpu_upscale=use_gpu_upscale,
            log_precheck=False,
        )
        logging.info("[VLC Warmup] Creating VLC instance with command: %s", " ".join(vlc_options))
        with _VLC_INSTANCE_INIT_LOCK:
            instance_start = time.perf_counter()
            instance = vlc.Instance(*vlc_options)
            _log_vlc_timing("warmup vlc.Instance", instance_start)
        if instance:
            try:
                instance.release()
            except Exception as exc:
                logging.debug("[VLC Warmup] instance.release failed: %s", exc)
        _log_vlc_timing("warmup total", warmup_start)
        logging.info("[VLC Warmup] Finished background libVLC warm-up.")
    except Exception as exc:
        _log_vlc_timing("warmup failed", warmup_start)
        logging.warning("[VLC Warmup] Background libVLC warm-up failed: %s", exc, exc_info=True)


class VideoPlayer:
    def __init__(self, parent, controller, video_path, video_name, initial_volume, 
                 vlc_video_output, vlc_audio_output, vlc_hw_decoding, vlc_audio_device,
                 auto_play=False, subtitles_enabled=False, playlist_manager=None, embed=False,
                 show_video_button_bar=True, use_gpu_upscale=False, mute_embed=None):
        init_start = time.perf_counter()
        logging.info(
            "[VideoPlayer Init] start name=%s path=%s embed=%s auto_play=%s",
            video_name,
            video_path,
            embed,
            auto_play,
        )
            
        #assign variables from other libraries, for example from video_operations.py
        self.parent = parent
        self.controller = controller    # <--- Ulož si controller!
        self.current_volume = initial_volume  # load saved volume when video player is opened and closed
        # self.hud_enabled = self.controller.video_show_hud
        self.loop_start = None
        self.loop_end = None
        self.loop_active = False
        self.show_video_button_bar = show_video_button_bar
        self.playlist_manager = playlist_manager
        self.video_path = video_path
        self.video_name = video_name
        self.auto_play = auto_play
        self.subtitles_enabled = subtitles_enabled 
        self.is_repeating = False
        self.playing = False
        self.embed = embed
        # Preview embeds are silent; compare Reference passes mute_embed=False.
        self.mute_embed = bool(embed) if mute_embed is None else bool(mute_embed)
        self.current_speed = 1.0
        
        self.is_fullscreen = False
        self.previous_geometry = ""
        self.listener = None  # Initialize the listener as None
        self.bookmarks = []
        if video_path:
            self.bookmark_file = self._get_sidecar_bookmark_path(video_path)
            bookmarks_start = time.perf_counter()
            self.load_bookmarks()
            _log_player_timing("load_bookmarks", bookmarks_start)
        else:
            self.bookmark_file = None

        
        # Use grab_set to capture all events
        # self.video_window.grab_set()
        self.last_position = 0  # Variable to store the last played position
        self.controls_frame_visible = False

        # Initialize VLC settings attributes
        self.video_output = vlc_video_output
        self.audio_output = vlc_audio_output
        self.hardware_decoding = vlc_hw_decoding
        self.audio_device = vlc_audio_device
        self.use_gpu_upscale = use_gpu_upscale
        self.timeline_widget = None
        self._loaded_video_path = None
        self._duration_retry_count = 0
        self._bookmark_nav_anchor = None
        self._bookmark_nav_anchor_set_at = 0.0
        self._bookmark_nav_grace_seconds = 1.5
        self.slider_hover_popup = None
        self.slider_hover_label = None
        theme_start = time.perf_counter()
        self._init_cinematic_theme()
        _log_player_timing("_init_cinematic_theme", theme_start)

        window_start = time.perf_counter()
        if embed:
            self.video_window = tk.Frame(parent, bg="black")
            self.video_window.pack(fill="both", expand=True)
            self.video_window.bind("<Configure>", self.on_panel_resize)
        
        else:
        
            self.video_window = ctk.CTkToplevel(self.parent)
            self.video_window.title((video_name or "").lower())
            self.video_window.geometry("800x600")
            self.video_window.configure(fg_color=self.surface_dim)
            self._configure_window_chrome()
            self._apply_acrylic_if_available()
            # Make sure the video window is raised above all other windows

        _log_player_timing("window shell", window_start)

        stack_start = time.perf_counter()
        self.video_area = ctk.CTkFrame(self.video_window, fg_color="black")
        self.video_area.pack(side=ctk.TOP, fill=ctk.BOTH, expand=True)

        # Single stack so VLC host + Tk overlay occupy the same pixel rect (pack would split 50/50).
        self._video_stack = ctk.CTkFrame(self.video_area, fg_color="black")
        self._video_stack.pack(fill=ctk.BOTH, expand=True)

        # VLC is created lazily on first play (see _ensure_vlc_player). Do not call
        # create_vlc_instance() here — it blocks the Tk thread and the old code
        # wrongly logged "Failed to create VLC instance" whenever self.instance was still None.
        self.instance = None
        self.player = None
        _log_player_timing("video stack widgets", stack_start)

        # pynput runs on a worker thread — never touch Tk from that thread (not even .after()).
        # Bridge mouse events through a queue; _pynput_queue_pump runs only on the Tk main thread.
        self._pynput_bridge_dead = False
        self._pynput_queue: queue.Queue[tuple[str, int, int]] = queue.Queue(maxsize=256)
        self._pynput_pump_job = None
        self._cached_player_owner_hwnd: int | None = None
        self._opening_raise_guard = False
        self._open_full_app_hover_throttle_ts = 0.0
        self._popup_menu_active = False
        self._ignore_global_click_until = 0.0
        self._ignore_next_global_lmb_after_menu = False
        self._ignore_next_global_lmb_after_menu_until = 0.0
        self._timer_after_id = None
        self._slider_poll_after_id = None
        self._opening_raise_after_id = None
        self._open_full_app_overlay_hide_job = None
        self._cleaning_up = False
        self._cleanup_done = False
        self._vlc_stop_timed_out = False
        self._vlc_async_stop = None
        self._preview_mute_after_ids = []
        self._embed_audio_after_ids = []
        self._display_first_frame_pause_after_id = None
        self._media_end_handled_path = None
        self._playlist_advance_in_progress = False
        self._saw_playing_since_media_load = False
        self._media_load_mono = 0.0
        self._fast_poll_until = 0.0

        self.global_listener = None
        pynput_start = time.perf_counter()
        # Embed (preview / compare) has no player-window fullscreen chrome — skip global mouse.
        if not embed:
            self._start_global_mouse_listener_async()
            try:
                self._pynput_pump_job = self.video_window.after(25, self._pynput_queue_pump)
            except Exception:
                self._pynput_pump_job = None
        else:
            self._pynput_pump_job = None
        _log_player_timing("pynput bridge setup", pynput_start)

        label_start = time.perf_counter()
        self.video_label = ctk.CTkLabel(self._video_stack, text="")
        self.video_label.place(relx=0, rely=0, relwidth=1, relheight=1)

        # Full-window fallback when VLC has no decoded video plane (corrupt / black output).
        self._broken_playback_overlay = ctk.CTkLabel(self._video_stack, text="", fg_color="black")
        self._broken_playback_overlay.place_forget()
        self._broken_playback_overlay_img = None
        self._broken_playback_overlay_active = False
        self._broken_check_after_ids = []
        self._broken_decode_check_gen = 0
        self.open_full_app_overlay_button = None
        self._setup_open_full_app_overlay()
        _log_player_timing("video labels", label_start)

        icons_start = time.perf_counter()
        self.load_icons()
        _log_player_timing("load_icons", icons_start)

        dnd_start = time.perf_counter()
        self._setup_video_playback_dnd()
        _log_player_timing("playback dnd setup", dnd_start)






        controls_start = time.perf_counter()
        if not embed:
            
            
            # --- TOOLBAR/SUBFRAME (slider/timer atd.) ---
            self.controls_frame = ctk.CTkFrame(
                self.video_window,
                fg_color=self.surface_low,
                corner_radius=0,
                border_width=0,
            )
            self.controls_frame.pack(side=ctk.BOTTOM, fill=ctk.X, padx=0, pady=0)

            logging.info("Video label created and packed.")  # Debug
                            # Replace ttk.Frame with CTkFrame
            self.sub_frame = ctk.CTkFrame(self.controls_frame, fg_color="transparent")
            # sub frame is frame only for timer and slider, so both will be packed in same row
            self.sub_frame.pack(fill=ctk.X, side=ctk.TOP, padx=8, pady=(4, 2))
            
                                         # Add a label to show the timer (current time / total duration)
            self.timer_label = ctk.CTkLabel(
                self.sub_frame,
                text="00:00 / 00:00",
                text_color=self.cyan,
                font=self.telemetry_font,
            )
            self.timer_label.pack(side=ctk.LEFT, padx=(0, 8))
            # Tall hit strip so clicks/drags work above/below the 2px scrubber (same idea as volume bar).
            self.timeline_hit_host = ctk.CTkFrame(
                self.sub_frame,
                fg_color="transparent",
                height=22,
                cursor="hand2",
            )
            self.timeline_hit_host.pack(side=ctk.LEFT, fill=ctk.X, expand=True, padx=(0, 8))
            self.timeline_hit_host.pack_propagate(False)

            self._slider_percent = 0.0
            self._slider_thumb_visible = False
            self.slider_track_color = self.outline_soft
            self.slider_progress_color = self.primary
            self.slider_thumb_color = self.primary
            self.slider_canvas = tk.Canvas(
                self.timeline_hit_host,
                height=28,
                bg=self.surface_low,
                bd=0,
                highlightthickness=0,
                relief="flat",
                cursor="hand2",
            )
            self.slider_canvas.pack(fill=ctk.X, expand=True, pady=(7, 7))
            self.slider_canvas.bind("<Configure>", lambda e: self.render_slider(self._slider_percent))
            self.slider_canvas.bind("<Enter>", self.show_slider_thumb)
            self.slider_canvas.bind("<Leave>", self.hide_slider_thumb)
            self.slider_canvas.bind("<Motion>", self.update_slider_hover_time_popup)
            self.slider_canvas.bind("<Button-1>", self._timeline_drag)
            self.slider_canvas.bind("<B1-Motion>", self._timeline_drag)
            self.slider_canvas.bind("<ButtonRelease-1>", self.slider_update)

            self.loop_bar_canvas = tk.Canvas(
                self.sub_frame,
                height=2,
                highlightthickness=0,
                bd=0,
                bg=self.surface_low,
                cursor="hand2",
            )

            self.loop_bar_canvas.place(in_=self.slider_canvas, relx=0, rely=1.05, relwidth=1.0)
            self.loop_bar_canvas.bind("<Configure>", lambda e: self.draw_loop_bar())
            self.slider_canvas.bind("<Configure>", lambda e: self.draw_loop_bar(), add="+")

            for _w in (self.timeline_hit_host, self.loop_bar_canvas):
                _w.bind("<Enter>", self.show_slider_thumb)
                _w.bind("<Motion>", self.update_slider_hover_time_popup)
                _w.bind("<Button-1>", self._timeline_drag)
                _w.bind("<B1-Motion>", self._timeline_drag)
                _w.bind("<ButtonRelease-1>", self.slider_update)
            self.render_slider(0.0)
            _log_player_timing("control frame base", controls_start)
         

        
        # Bind Shift+T to generate a thumbnail
        self.video_window.bind('<Shift-T>', self.generate_thumbnail)
        # Bind Shift+C to save the current frame as an image
        self.video_window.bind('<Shift-C>', lambda e: self.save_frame_as_image())
        def hk(action_name, default):
            hmap = getattr(self.controller, "hotkeys_map", None) or {}
            return hmap.get(action_name, default)

        def consume_shortcut(callback):
            def handler(event):
                callback()
                return "break"
            return handler

        def fullscreen_on_f(event=None):
            # Tk bare "f" also matches Ctrl+F; leave Ctrl+F for global Search.
            if event is not None and (getattr(event, "state", 0) & 0x4):
                return
            self.toggle_fullscreen(event)

        self.video_window.bind("<Control-w>", lambda e: self.close_video_player())
        if callable(getattr(self.controller, "open_library", None)):
            self.video_window.bind("<Control-l>", lambda e: self.controller.open_library())
            self.video_window.bind("<Control-L>", lambda e: self.controller.open_library())
        self.video_window.bind(hk("video_fullscreen", "f"), fullscreen_on_f)
        self.video_window.bind("<Shift-F>", self.toggle_fullscreen)
        self.video_window.bind("<Alt-Return>", self.toggle_fullscreen)
        self.video_window.bind("<Alt-KP_Enter>", self.toggle_fullscreen)
        self.video_window.bind(hk("video_windowed_mode", "<Escape>"), self._handle_escape_key)
        self.video_window.bind("<Double-Button-1>", self.toggle_fullscreen)
        self.video_window.bind("<Motion>", self._handle_player_motion_for_slider_popup, add="+")
                # Bring the video player to the top
        self.video_window.bind("<Shift-B>", lambda e: self.add_bookmark())                
        

        # Loop bindings when this window has focus
        self.video_window.bind("<Shift-S>", lambda e: self.controller.set_loop_start_shortcut())
        self.video_window.bind("<Shift-E>", lambda e: self.controller.set_loop_end_shortcut())
        self.video_window.bind("<Shift-L>", lambda e: self.controller.toggle_loop_shortcut())
        self.video_window.bind("<Alt-Right>", consume_shortcut(self.skip_to_next_bookmark))
        self.video_window.bind("<Alt-Left>", consume_shortcut(self.skip_to_previous_bookmark))
        self.video_window.bind("<Control-Right>", lambda e: self.skip_to_next_cut())
        self.video_window.bind("<Control-Left>", lambda e: self.skip_to_previous_cut())
        self.video_window.bind("<Shift-Right>", consume_shortcut(lambda: self.long_seek(direction=1)))
        self.video_window.bind("<Shift-Left>", consume_shortcut(lambda: self.long_seek(direction=-1)))
        self.video_window.bind(
            hk("video_frame_forward", "<period>"),
            consume_shortcut(lambda: self.frame_step(direction=1)),
        )
        self.video_window.bind(
            hk("video_frame_backward", "<comma>"),
            consume_shortcut(lambda: self.frame_step(direction=-1)),
        )

        # Speed bindings when this window has focus
        self.video_window.bind("<greater>", lambda e: self.speed_step(+1))
        self.video_window.bind("<less>",    lambda e: self.speed_step(-1))
                
        
        if self.player:
            if self.embed and getattr(self, "mute_embed", True):
                self._ensure_preview_muted()
            elif self.embed:
                self._ensure_embed_audio()
            else:
                self.player.audio_set_volume(self.current_volume)
        
        
        if self.show_video_button_bar:
            volume_setup_start = time.perf_counter()
            self.setup_volume_slider()
            _log_player_timing("setup_volume_slider", volume_setup_start)
        
        # self.video_window.bind("<Shift-S>", self.set_loop_start)
        # self.video_window.bind("<Shift-E>", self.set_loop_end)
        # self.video_window.bind("<Shift-L>", self.clear_loop)


        if self.show_video_button_bar:
            buttons_start = time.perf_counter()
            self.create_buttons()
            self._bind_video_context_menu()
            _log_player_timing("create_buttons/context menu", buttons_start)


        self.video_window.bind("<Configure>", self.on_resize)
        self.video_window.bind("<Configure>", self._on_video_window_configure_sync, add="+")
        if not embed:
            self.video_window.protocol("WM_DELETE_WINDOW", self.close_video_player)

         # TOTO PŘIDEJ: Navázání událostí pro focus okna
        self.video_window.bind("<FocusIn>", self.on_focus_in)
        self.video_window.bind("<FocusOut>", self.on_focus_out)

        self.video_window.focus_set()
        _log_player_timing("__init__ total", init_start)
        
        # if self.video_path:  
            # if self.auto_play:
                # self.play_video()
            # else:
                # self.display_first_frame()
    
    def _refresh_bookmark_marker_views(self):
        """Lightweight delayed refresh for bookmark markers after player startup."""
        if getattr(self, "_cleaning_up", False):
            return

        timeline = getattr(self, "timeline_widget", None)
        if timeline is None:
            timeline = getattr(self.controller, "timeline_widget", None)

        if timeline is not None:
            try:
                if hasattr(timeline, "winfo_exists") and not timeline.winfo_exists():
                    timeline = None
            except tk.TclError:
                timeline = None

        if timeline is not None:
            try:
                timeline.update_bookmarks()
                timeline.redraw_timeline()
            except Exception as e:
                logging.info("[Bookmark] timeline marker refresh failed: %s", e)
        else:
            logging.info("[Bookmark] timeline widget is not available for marker refresh.")

        self.update_loop_bar_display()


    # SOUBOR: video_operations.py

    def show_and_play(self):
        """
        Zobrazí okno a spustí přehrávání. Volá se až poté, co je __init__ hotový
        a okno je plně připraveno operačním systémem.
        """
        if not self.embed:
            self._begin_opening_raise_guard()
            self.raise_player_window()
            try:
                w = self.video_window.winfo_toplevel()
                w.after(50, self.raise_player_window)
                w.after(350, self.raise_player_window)
            except Exception:
                pass
        if self.video_path:
            if self.auto_play:
                self.play_video()
            else:
                self.display_first_frame()

    def _begin_opening_raise_guard(self) -> None:
        """Ignore transient FocusOut while main app/timeline steals focus during open."""
        self._opening_raise_guard = True
        try:
            self._opening_raise_after_id = self.video_window.after(600, self._end_opening_raise_guard)
        except Exception:
            self._opening_raise_guard = False
            self._opening_raise_after_id = None

    def _end_opening_raise_guard(self) -> None:
        self._opening_raise_guard = False

    def _keep_player_window_topmost(self) -> None:
        """Keep the standalone player above the main app while it is open."""
        if self.embed or getattr(self, "_cleaning_up", False) or getattr(self, "is_fullscreen", False):
            return
        try:
            if not self.video_window.winfo_exists():
                return
            top = self.video_window.winfo_toplevel()
            try:
                current = top.attributes("-topmost")
                if str(current).lower() in ("1", "true"):
                    return
            except Exception:
                pass
            top.attributes("-topmost", True)
        except Exception as exc:
            logging.debug("[Focus] keep_player_window_topmost: %s", exc)

    def raise_player_window(self) -> None:
        """Bring the standalone player above the main app (CTk parent often stays on top)."""
        if self.embed or getattr(self, "_cleaning_up", False):
            return
        try:
            if not self.video_window.winfo_exists():
                return
        except Exception:
            return
        top = self.video_window.winfo_toplevel()
        try:
            top.deiconify()
            top.lift()
            self._keep_player_window_topmost()
            top.focus_force()
        except Exception as exc:
            logging.debug("[Focus] raise_player_window Tk: %s", exc)
        if sys.platform == "win32":
            try:
                hwnd = self._get_player_native_hwnd(log=False, refresh=True)
                if hwnd:
                    user32 = ctypes.windll.user32
                    SW_SHOW = 5
                    user32.ShowWindow(hwnd, SW_SHOW)
                    user32.SetForegroundWindow(hwnd)
            except Exception as exc:
                logging.debug("[Focus] raise_player_window Win32: %s", exc)

    def _setup_video_playback_dnd(self):
        """Drop video files onto the playback area (Explorer or in-app); always COPY semantics."""
        targets = []
        for w in (self.video_label, self._video_stack, self.video_area, self.video_window):
            surf = _dnd_tk_surface(w)
            if surf is not None and surf not in targets:
                targets.append(surf)
        if not targets:
            return
        for surf in targets:
            try:
                surf.drop_target_register(dnd.DND_FILES)
                surf.dnd_bind("<<Drop>>", self._dnd_on_video_playback_drop)
                surf.dnd_bind("<<DropPosition>>", self._dnd_on_video_playback_drop_position)
            except Exception as e:
                logging.warning("[DnD] video playback drop target failed: %s", e)

    def _dnd_on_video_playback_drop_position(self, event):
        # COPY only: never treat as file-manager MOVE (would delete source on internal drags).
        return dnd.COPY

    def _dnd_on_video_playback_drop(self, event):
        paths = VtpDndMixin._dnd_parse_paths(event.data)
        videos = [
            p
            for p in paths
            if isinstance(p, str) and os.path.isfile(p) and p.lower().endswith(VIDEO_FORMATS)
        ]
        if not videos:
            return
        if len(videos) > 1:
            pm = getattr(self.controller, "playlist_manager", None)
            if pm is not None:
                added = pm.add_to_playlist(videos[1:])
                if added > 0:
                    ctrl = self.controller
                    sb = getattr(ctrl, "status_bar", None)
                    if sb is not None:
                        msg = (
                            "Added 1 video to playlist."
                            if added == 1
                            else f"Added {added} videos to playlist."
                        )
                        sb.set_action_message(msg)
                        try:
                            ctrl.after(4500, sb.clear_action_message)
                        except Exception:
                            pass
        self._load_dropped_video_path(videos[0])

    def _load_dropped_video_path(self, path: str):
        if not path or not os.path.isfile(path):
            return
        name = os.path.basename(path)
        if self.player and self.instance:
            self.safe_switch_video(path, name)
            return
        self.video_path = path
        self.video_name = name
        self.bookmark_file = self._get_sidecar_bookmark_path(path)
        try:
            self.load_bookmarks()
        except Exception:
            self.bookmarks = []
        try:
            if not self.embed:
                self.video_window.title((name or "").lower())
        except Exception:
            pass
        self.play_video()

    def _cancel_after_id_list(self, attr: str) -> None:
        vw = getattr(self, "video_window", None)
        ids = list(getattr(self, attr, []) or [])
        setattr(self, attr, [])
        if vw is None or not ids:
            return
        for aid in ids:
            try:
                if vw.winfo_exists():
                    vw.after_cancel(aid)
            except Exception:
                pass

    def _cancel_playback_timers_for_stop(self) -> None:
        """Cancel timers that call into libVLC for the current playback session."""
        vw = getattr(self, "video_window", None)
        for name in (
            "_timer_after_id",
            "_slider_poll_after_id",
            "_display_first_frame_pause_after_id",
        ):
            aid = getattr(self, name, None)
            setattr(self, name, None)
            if not aid or vw is None:
                continue
            try:
                if vw.winfo_exists():
                    vw.after_cancel(aid)
            except Exception:
                pass
        self._cancel_after_id_list("_preview_mute_after_ids")
        self._cancel_after_id_list("_embed_audio_after_ids")
        try:
            self._cancel_broken_decode_checks()
        except Exception:
            pass

    def _is_vlc_stop_in_flight(self) -> bool:
        """True while a background ``player.stop()`` is still running for ``self.player``."""
        st = getattr(self, "_vlc_async_stop", None)
        if st is None:
            return False
        if st.done.is_set():
            if self._vlc_async_stop is st:
                self._vlc_async_stop = None
            return False
        return True

    def _begin_async_stop(self, *, detach_hwnd: bool = True) -> _VlcAsyncStop | None:
        """
        Start non-blocking libVLC stop + media release without blocking the Tk UI thread.

        Detaches the HWND first while the Tk main loop remains free to pump Win32 D3D11
        teardown messages, avoiding the ``set_media``/``stop`` AB-BA deadlock on Windows.
        """
        self._cancel_playback_timers_for_stop()
        self.playing = False
        player = getattr(self, "player", None)
        if player is None:
            self._loaded_video_path = None
            return None

        existing = getattr(self, "_vlc_async_stop", None)
        if existing is not None:
            if not existing.done.is_set():
                return existing
            self._vlc_async_stop = None

        if detach_hwnd:
            try:
                logging.info("[Cleanup][VLC] before detach embed window")
                embed_vlc_window(player, 0)
                logging.info("[Cleanup][VLC] after detach embed window")
            except Exception as e:
                logging.info("[Cleanup][VLC] detach embed window failed: %s", e)

        try:
            st = player.get_state()
        except Exception as e:
            logging.info("[Cleanup][VLC] player.get_state() failed: %s", e)
            st = None

        already_ended = st in (
            vlc.State.Ended,
            vlc.State.Stopped,
            vlc.State.Error,
            vlc.State.NothingSpecial,
        )
        if already_ended:
            # Skip stop() on already-Ended players (often hangs on Windows) and release Media now.
            try:
                m = player.get_media()
                if m is not None:
                    player.set_media(None)
                    m.release()
            except Exception as e:
                logging.info("[Cleanup][VLC] media detach/release failed: %s", e)
            self._loaded_video_path = None
            self._vlc_stop_timed_out = False
            return None

        if st == vlc.State.Paused:
            try:
                player.set_pause(0)
            except Exception as e:
                logging.info("[Cleanup][VLC] player.set_pause(0) failed: %s", e)

        state = _VlcAsyncStop(player)
        self._vlc_async_stop = state
        self._loaded_video_path = None
        state.start()
        return state

    def stop_video_async(self, *, detach_hwnd: bool = True) -> _VlcAsyncStop | None:
        """Public non-blocking stop helper for interactive UI switches."""
        return self._begin_async_stop(detach_hwnd=detach_hwnd)

    def _retire_wedged_player(self, *, recreate: bool = True) -> bool:
        """
        Abandon a wedged ``MediaPlayer`` whose ``stop()`` timed out and optionally create a fresh one.

        Retires the stuck player in the background so ``set_media`` / ``set_hwnd`` are never
        called on a player holding libVLC's internal lock.
        """
        old_stop = getattr(self, "_vlc_async_stop", None)
        old_player = getattr(self, "player", None)
        self._vlc_async_stop = None
        self.player = None
        self.playing = False
        self._loaded_video_path = None
        self._vlc_stop_timed_out = False

        if old_stop is not None:
            old_stop.retire()
        elif old_player is not None:
            _vlc_release_chain_in_background(old_player, None)

        if not recreate:
            return True

        if not self.instance:
            return self._ensure_vlc_player()

        try:
            self.player = self.instance.media_player_new()
            if self.embed and getattr(self, "mute_embed", True):
                self._ensure_preview_muted()
            elif self.embed:
                self._ensure_embed_audio()
            logging.warning("[VLC] Retired wedged MediaPlayer and created a fresh replacement.")
            return True
        except Exception as exc:
            logging.error("[VLC] Failed to create replacement MediaPlayer: %s", exc)
            self.player = None
            return False

    def _ensure_player_ready_for_media(self, *, wait_timeout_s: float = 0.8) -> bool:
        """Ensure ``self.player`` has no in-flight stop before calling ``set_media()``."""
        st = getattr(self, "_vlc_async_stop", None)
        if st is not None:
            if not st.done.is_set():
                remaining = max(0.05, float(wait_timeout_s) - (time.monotonic() - st.started_mono))
                st.done.wait(timeout=remaining)
            if not st.done.is_set():
                logging.error(
                    "[VLC] In-flight stop did not finish within %.1fs — retiring wedged MediaPlayer",
                    wait_timeout_s,
                )
                return self._retire_wedged_player(recreate=True)
            if self._vlc_async_stop is st:
                self._vlc_async_stop = None
        return self._ensure_vlc_player()

    def _cancel_all_scheduled_callbacks(self) -> None:
        """Cancel Tk after() jobs that touch VLC — otherwise teardown races cause 0xC0000005."""
        self._cancel_playback_timers_for_stop()
        vw = getattr(self, "video_window", None)

        def _cancel_attr(attr: str) -> None:
            aid = getattr(self, attr, None)
            setattr(self, attr, None)
            if not aid or vw is None:
                return
            try:
                if vw.winfo_exists():
                    vw.after_cancel(aid)
            except Exception:
                pass

        for name in (
            "_pynput_pump_job",
            "_opening_raise_after_id",
            "_open_full_app_overlay_hide_job",
        ):
            _cancel_attr(name)

    def _cancel_broken_decode_checks(self) -> None:
        for aid in getattr(self, "_broken_check_after_ids", []) or []:
            try:
                self.video_window.after_cancel(aid)
            except Exception:
                pass
        self._broken_check_after_ids = []

    def _hide_broken_playback_overlay(self) -> None:
        ov = getattr(self, "_broken_playback_overlay", None)
        if ov is None:
            return
        try:
            ov.place_forget()
        except Exception:
            pass
        self._broken_playback_overlay_active = False

    def _playback_has_video_dimensions(self) -> bool:
        if not self.player:
            return False
        vg = getattr(self.player, "video_get_size", None)
        if not callable(vg):
            return False
        try:
            for i in range(8):
                try:
                    wh = vg(i)
                except Exception:
                    continue
                if wh and len(wh) >= 2 and int(wh[0]) > 0 and int(wh[1]) > 0:
                    return True
        except Exception:
            return False
        return False

    def _show_broken_playback_overlay(self) -> None:
        if getattr(self, "_broken_playback_overlay_active", False):
            return
        ctrl = getattr(self, "controller", None)
        if ctrl is None or not hasattr(ctrl, "_broken_video_placeholder_pil"):
            return
        try:
            self._video_stack.update_idletasks()
            aw = max(int(self._video_stack.winfo_width()), 360)
            ah = max(int(self._video_stack.winfo_height()), 240)
            pil = ctrl._broken_video_placeholder_pil(size=(aw, ah))
            self._broken_playback_overlay_img = ctk.CTkImage(
                light_image=pil, dark_image=pil, size=(aw, ah)
            )
            self._broken_playback_overlay.configure(
                image=self._broken_playback_overlay_img, text=""
            )
            try:
                self._broken_playback_overlay.place_forget()
            except Exception:
                pass
            self._broken_playback_overlay.place(relx=0, rely=0, relwidth=1, relheight=1)
            self._broken_playback_overlay.lift()
            self._broken_playback_overlay.update_idletasks()
            self._broken_playback_overlay_active = True
            logging.info(
                "[BrokenOverlay] shown aw=%s ah=%s (VLC video stays underneath Tk overlay)",
                aw,
                ah,
            )
        except Exception as e:
            logging.info("[BrokenOverlay] failed: %s", e, exc_info=True)

    def _schedule_decode_placeholder_checks(self) -> None:
        """If VLC never exposes a video bitmap (common on badly damaged MP4), show the same red-on-black card as in the grid."""
        self._cancel_broken_decode_checks()
        self._hide_broken_playback_overlay()
        self._broken_decode_check_gen = int(getattr(self, "_broken_decode_check_gen", 0)) + 1
        gen = self._broken_decode_check_gen
        a1 = self.video_window.after(750, lambda: self._decode_placeholder_probe(gen, strict=False))
        a2 = self.video_window.after(1900, lambda: self._decode_placeholder_probe(gen, strict=True))
        self._broken_check_after_ids = [a1, a2]
        logging.info("[BrokenOverlay] scheduled probes gen=%s ids=%s", gen, self._broken_check_after_ids)

    def _decode_placeholder_probe(self, generation: int, strict: bool = False) -> None:
        if getattr(self, "_cleaning_up", False) or self._is_vlc_stop_in_flight():
            return
        if generation != getattr(self, "_broken_decode_check_gen", 0):
            return
        if getattr(self, "_broken_playback_overlay_active", False):
            return
        if not self.player:
            return
        try:
            st = self.player.get_state()
        except Exception:
            st = None
        try:
            dur = int(self.player.get_length())
        except Exception:
            dur = -1
        has_dims = self._playback_has_video_dimensions()
        logging.info(
            "[BrokenOverlay] probe gen=%s strict=%s state=%s dur_ms=%s has_dims=%s",
            generation,
            strict,
            st,
            dur,
            has_dims,
        )
        if st == vlc.State.Error:
            self._show_broken_playback_overlay()
            return
        if has_dims:
            return
        # Still resolving/demuxing — do not false-positive "broken" (slow disks / odd names).
        if st in (vlc.State.Opening, vlc.State.Buffering):
            logging.info("[BrokenOverlay] still opening/buffering — skip")
            return
        if not strict:
            return

        # Final pass: no decoded video plane. Duration 0 is typical for badly damaged MP4
        # even while VLC state stays "Playing" with a black D3D surface.
        if dur <= 0:
            logging.info("[BrokenOverlay] strict: duration unknown/zero -> overlay")
            self._show_broken_playback_overlay()
            return

        if st in (
            vlc.State.Playing,
            vlc.State.Paused,
            vlc.State.Ended,
        ):
            logging.info("[BrokenOverlay] strict: state=%s no dims -> overlay", st)
            self._show_broken_playback_overlay()
    
    def show_hud(self, force=False):
        """
        Zobrazí Overlay HUD (Info) přímo v obraze pomocí OSD funkce VLC.
        Je to bezpečné, neinvazivní a funguje i ve Fullscreenu.
        ``force=True`` ukáže marquee i když je video HUD vypnutý (např. po změně ratingu).
        """
            
        if not force and not getattr(self.controller, "video_show_hud", True):
            return
        if not self.player:
            return    
            
     

        try:
            # 1. Získání informací
            # Index (např. [1/12])
            index_str = ""
            pm = self._get_playlist_manager()
            if pm and pm.playlist:
                current = pm.current_playing_index + 1
                total = len(pm.playlist)
                index_str = f"[{current}/{total}] "
            elif self.controller.video_files:
                 # Fallback for folder
                 current = self.controller.current_video_index + 1
                 total = len(self.controller.video_files)
                 index_str = f"[{current}/{total}] "

            name = self.video_name
            rating = _current_file_rating(self.controller, self.video_path)
            rating_str = format_hud_rating_suffix(rating)
            # Keep name lowercased; rating suffix keeps menu colors via marquee tint.
            full_text = f"{index_str}{name}".lower() + rating_str

            # 2. Poslání do VLC (Marquee - běžící text, ale my ho zastavíme)
            # Konstanty pro VLC Marquee (aby to fungovalo i bez importu vlc enumů)
            _Enable = 0
            _Text = 1
            _Color = 2
            _Opacity = 3
            _Position = 4
            _Size = 30
            _Timeout = 7

            # Zapnout Marquee
            self.player.video_set_marquee_int(_Enable, 1)
            
            # Nastavit text
            self.player.video_set_marquee_string(_Text, full_text)
            
            # Nastavení vzhledu — rating barva (1=modrá … 5=červená), jinak šedá
            self.player.video_set_marquee_int(_Color, rating_vlc_marquee_color(rating))
            self.player.video_set_marquee_int(_Opacity, 200)     # Průhlednost (0-255)
            self.player.video_set_marquee_int(_Size, 24)         # Velikost písma (px)
            self.player.video_set_marquee_int(_Timeout, 3000)    # Zmizí za 3000 ms (3s)
            
            # Pozice: 5 = Vlevo nahoře (TopLeft), 6 = Vpravo nahoře, 10 = Vpravo dole
            self.player.video_set_marquee_int(_Position, 5) 
            
        except Exception as e:
            logging.info(f"[HUD] Chyba při zobrazování OSD: {e}")


    def show_gpu_upscale_diagnostics(self):
        """
        Displays a diagnostic dialog with GPU upscaling status information.
        Checks VLC version, active video output, hardware decoding, GPU vendor,
        and provides actionable tips if RTX VSR / FSR appears inactive.
        """
        import tkinter.messagebox as mb

        vlc_version = vlc.libvlc_get_version().decode("utf-8") if hasattr(vlc, "libvlc_get_version") else "unknown"
        gpu_vendor = get_gpu_vendor()

        upscale_enabled = getattr(self, "use_gpu_upscale", False)
        vout = "--vout=direct3d11" if upscale_enabled else f"--vout={self.video_output}"
        hw_dec = "d3d11va (for RTX VSR)" if upscale_enabled else self.hardware_decoding
        player_state = str(self.player.get_state()) if self.player else "no player"

        # Check VLC version meets minimum requirement (3.0.19)
        try:
            ver_parts = [int(x) for x in vlc_version.split(".")[:3]]
            vlc_ok = ver_parts >= [3, 0, 19]
        except Exception:
            vlc_ok = False
        vlc_status = "OK" if vlc_ok else f"TOO OLD – need 3.0.19+, you have {vlc_version}"

        lines = [
            f"VLC version:        {vlc_version}  [{vlc_status}]",
            f"GPU vendor:         {gpu_vendor}",
            f"GPU Upscale flag:   {'ENABLED' if upscale_enabled else 'disabled'}",
            f"Video output arg:   {vout}",
            f"HW decoding arg:    {hw_dec}",
            f"Player state:       {player_state}",
            "",
            "── RTX VSR checklist ─────────────────────────────────",
            f"{'✅' if vlc_ok else '❌'} VLC 3.0.19+ installed",
            f"{'✅' if upscale_enabled else '❌'} GPU Upscale enabled in Preferences",
            f"{'✅' if gpu_vendor == 'NVIDIA' else '⚠️'} NVIDIA GPU detected ({gpu_vendor})",
            "",
            "⚠️  NVIDIA Control Panel steps required:",
            "   Video → Adjust video image settings",
            "   → RTX video enhancement → Super Resolution → ON",
            "   → Quality: 4 (Ultra Quality)",
            "",
            "⚠️  RTX VSR only activates when:",
            "   • Video resolution < display resolution (e.g. 1080p on 4K screen)",
            "   • VLC uses D3D11VA HW decoding (not software/dxva2)",
            "   • VLC renders via Direct3D11 output",
            "",
            "Tip: check vlc-log.txt for detailed VLC errors.",
        ]

        report = "\n".join(lines)
        logging.info("[GPU Diag]\n" + report)

        mb.showinfo("GPU Upscaling Diagnostics", report)


    def load_vlc_preferences(self):
        # Load VLC preferences
        if os.path.exists("settings.json"):
            with open("settings.json", "r") as pref_file:
                settings = json.load(pref_file)
                if isinstance(settings, dict):
                    self.video_output = settings.get("video_output", self.video_output) or self.video_output
                    self.audio_output = settings.get("audio_output", self.audio_output) or self.audio_output
                    self.hardware_decoding = settings.get("hardware_decoding", self.hardware_decoding) or self.hardware_decoding
                    self.audio_device = settings.get("audio_device", self.audio_device) or self.audio_device
                   
        logging.info(f"Loaded VLC Settings: video_output={self.video_output}, audio_output={self.audio_output}, hardware_decoding={self.hardware_decoding}, audio_device={self.audio_device}")

    # def load_vlc_preferences(self):
        # Load VLC preferences
        # if os.path.exists("settings.json"):
            # with open("settings.json", "r") as pref_file:
                # settings = json.load(pref_file)
                # for entry in settings:
                    # if isinstance(entry, dict):
                        # self.video_output = entry.get("video_output", self.video_output) or self.video_output
                        # self.audio_output = entry.get("audio_output", self.audio_output) or self.audio_output
                        # self.hardware_decoding = entry.get("hardware_decoding", self.hardware_decoding) or self.hardware_decoding
                        # self.audio_device = entry.get("audio_device", self.audio_device) or self.audio_device
        # logging.info(f"Loaded VLC Settings: video_output={self.video_output}, audio_output={self.audio_output}, hardware_decoding={self.hardware_decoding}, audio_device={self.audio_device}")
    
    # _audio_devices_cache = None

    # def get_audio_devices():
        # """Returns a cached list of audio output devices via sounddevice."""
        # global _audio_devices_cache
        # if _audio_devices_cache is None:
            # try:
                # import sounddevice as sd
                # _audio_devices_cache = sd.query_devices()
            # except Exception as e:
                # logging.info(f"[AudioDevice] Failed to query devices: {e}")
                # _audio_devices_cache = []
        # return _audio_devices_cache
    
    
    def on_focus_in(self, event=None):
        """Když okno získá focus, nastaví se jako 'vždy nahoře'."""
        if getattr(self, "_cleaning_up", False):
            return
        # Keep focus events passive. Re-applying -topmost from FocusIn can trigger
        # rapid FocusOut/FocusIn churn between Tk and the embedded VLC HWND on Windows.
        logging.info("[Focus] Video player získal focus, je v popředí.")

    def on_focus_out(self, event=None):
        """Když okno ztratí focus, nepřebíjej appkové dialogy."""
        if getattr(self, "_cleaning_up", False):
            return
        if getattr(self, "_opening_raise_guard", False):
            return
        logging.info("[Focus] Video player ztratil focus, topmost stav ponechán.")

    def on_panel_resize(self, event=None):
        if getattr(self, "_cleaning_up", False) or self._is_vlc_stop_in_flight():
            return
        embed_target = getattr(self, "video_label", self.video_window)
        if self.playing:
            self._safe_set_hwnd(embed_target)
        elif hasattr(self, "show_placeholder"):
            # Pokud video neběží, překresli čistě černou
            self.show_placeholder()

    # def toggle_loop_shortcut(self, event=None):
        # logging.info("[DEBUG] toggle_loop_shortcut triggered")
        
        # Toggle loop in TIMELINE WIDGET
        # if hasattr(self, "timeline_widget") and self.timeline_widget:
            # self.timeline_widget.toggle_loop()

        # Toggle loop bar in VIDEO WINDOW
        # if hasattr(self, "current_video_window") and self.current_video_window:
            # vp = self.current_video_window
            # if hasattr(self.timeline_widget, "loop_mode"):
                # is_on = self.timeline_widget.loop_mode
                # logging.info(f"[DEBUG] toggle_loop_shortcut → loop_mode = {is_on}, updating video window bar")
                # if is_on:
                    # vp.draw_loop_bar()
                # else:
                    # vp.clear_loop()


    @staticmethod
    def _bookmark_display_color(value) -> str:
        color = BookmarkManager._normalize_hex_color(value)
        if BookmarkManager.is_custom_bookmark_color(color):
            return color
        return DEFAULT_BOOKMARK_COLOR

    def _get_progress_bar_bookmarks(self, duration_s: float) -> list:
        """Merge player + timeline bookmarks for seek-bar markers (time, name, color)."""
        if duration_s <= 0:
            return []

        merged: dict[float, dict] = {}

        def add_entry(raw_time, name, color):
            try:
                tf = max(0.0, min(float(raw_time), duration_s))
            except (TypeError, ValueError):
                return
            key = round(tf, 3)
            name_str = str(name or "").strip() or "Bookmark"
            norm_color = VideoPlayer._bookmark_display_color(color)
            prev = merged.get(key)
            if prev is None:
                merged[key] = {"time": tf, "name": name_str, "color": norm_color}
                return
            if norm_color != DEFAULT_BOOKMARK_COLOR and prev["color"] == DEFAULT_BOOKMARK_COLOR:
                prev["color"] = norm_color
            if name_str != "Bookmark" and prev["name"] == "Bookmark":
                prev["name"] = name_str

        for b in getattr(self, "bookmarks", []) or []:
            if not isinstance(b, dict):
                continue
            t = b.get("time")
            if t is None:
                continue
            name = b.get("name") if b.get("name") is not None else b.get("label", "")
            add_entry(t, name, b.get("color"))

        timeline = getattr(self, "timeline_widget", None)
        if timeline and hasattr(timeline, "markers"):
            for m in getattr(timeline, "markers", []) or []:
                if not isinstance(m, dict) or m.get("type") != "bookmark":
                    continue
                t = m.get("timestamp")
                if t is None:
                    continue
                name = m.get("label") if m.get("label") is not None else m.get("name", "")
                add_entry(t, name, m.get("color"))

        return sorted(merged.values(), key=lambda e: e["time"])

    def _get_bookmark_seek_times(self) -> list[float]:
        """Use the same merged bookmark source that is drawn on the player seek bar."""
        duration_s = 0.0
        if self.player:
            try:
                duration_s = max(0.0, float(self.player.get_length() or 0) / 1000.0)
            except Exception:
                duration_s = 0.0

        if duration_s > 0:
            return sorted({
                round(float(bm["time"]), 3)
                for bm in self._get_progress_bar_bookmarks(duration_s)
                if isinstance(bm, dict) and bm.get("time") is not None
            })

        times = set()

        def add_time(raw_time):
            try:
                times.add(round(max(0.0, float(raw_time)), 3))
            except (TypeError, ValueError):
                pass

        for b in getattr(self, "bookmarks", []) or []:
            if isinstance(b, dict):
                add_time(b.get("time"))

        timeline = getattr(self, "timeline_widget", None)
        if timeline and hasattr(timeline, "markers"):
            for m in getattr(timeline, "markers", []) or []:
                if isinstance(m, dict) and m.get("type") == "bookmark":
                    add_time(m.get("timestamp"))

        return sorted(times)

    def _clear_bookmark_nav_anchor(self):
        self._bookmark_nav_anchor = None
        self._bookmark_nav_anchor_set_at = 0.0

    def _bookmark_navigation_base_time(self) -> float:
        """Stable base for repeated bookmark jumps despite VLC seek/playback drift."""
        current_time = 0.0
        if self.player:
            try:
                current_time = max(0.0, float(self.player.get_time()) / 1000.0)
            except Exception:
                current_time = 0.0

        anchor = getattr(self, "_bookmark_nav_anchor", None)
        if anchor is None:
            return current_time

        try:
            anchor_time = max(0.0, float(anchor))
        except (TypeError, ValueError):
            self._clear_bookmark_nav_anchor()
            return current_time

        set_at = float(getattr(self, "_bookmark_nav_anchor_set_at", 0.0) or 0.0)
        recently_jumped = set_at > 0 and (time.monotonic() - set_at) <= 3.0
        still_near_anchor = abs(current_time - anchor_time) <= float(getattr(self, "_bookmark_nav_grace_seconds", 1.5))
        if recently_jumped or still_near_anchor:
            return anchor_time

        self._clear_bookmark_nav_anchor()
        return current_time

    def _jump_to_bookmark_time(self, timestamp: float):
        target = max(0.0, float(timestamp))
        self.player.set_time(int(target * 1000))
        self.last_position = int(target * 1000)
        self._bookmark_nav_anchor = target
        self._bookmark_nav_anchor_set_at = time.monotonic()
        self._sync_seek_ui(target)

    def _slider_canvas_local_x(self, event) -> int | None:
        canvas = getattr(self, "slider_canvas", None)
        if canvas is None or not canvas.winfo_exists():
            return None
        try:
            w = canvas.winfo_width()
            if getattr(event, "widget", None) is canvas:
                local_x = event.x
            else:
                local_x = event.x_root - canvas.winfo_rootx()
        except Exception:
            return None
        if w <= 1:
            return None
        return int(local_x)

    def _slider_track_geometry(self):
        """Return (width, left_pad, right_pad, usable) for the seek bar hit area."""
        canvas = getattr(self, "slider_canvas", None)
        if canvas is None or not canvas.winfo_exists():
            return None
        try:
            w = canvas.winfo_width()
            h = canvas.winfo_height()
        except tk.TclError:
            return None
        if w <= 1:
            return None
        thumb_r = max(3, (h - 6) // 2)
        left_pad = thumb_r + 1
        right_pad = max(left_pad + 1, w - thumb_r - 1)
        usable = max(1, right_pad - left_pad)
        return w, left_pad, right_pad, usable

    def _bookmark_at_slider_x(self, local_x: int, hit_px: int = 8):
        if not getattr(self, "player", None):
            return None
        try:
            duration_ms = int(self.player.get_length() or 0)
        except Exception:
            return None
        if duration_ms <= 0:
            return None
        duration_s = duration_ms / 1000.0
        geom = self._slider_track_geometry()
        if not geom:
            return None
        _w, left_pad, right_pad, usable = geom
        x = max(left_pad, min(local_x, right_pad))
        bookmarks = self._get_progress_bar_bookmarks(duration_s)
        best = None
        best_dist = float(hit_px) + 1.0
        for bm in bookmarks:
            bx = left_pad + (bm["time"] / duration_s) * usable
            dist = abs(x - bx)
            if dist <= hit_px and dist < best_dist:
                best_dist = dist
                best = bm
        return best

    def _timeline_matches_current_video(self, timeline):
        timeline_path = getattr(timeline, "video_path", None)
        if not timeline_path or not getattr(self, "video_path", None):
            return False
        return self._normalized_media_path(timeline_path) == self._normalized_media_path(self.video_path)

    def _loop_visual_timelines(self):
        """Return live timeline widgets for this player/video."""
        candidates = (
            getattr(self, "timeline_widget", None),
            getattr(self.controller, "timeline_widget", None),
            getattr(self.parent, "timeline_widget", None),
            getattr(self.controller, "timeline_window", None),
            getattr(self.parent, "timeline_window", None),
        )
        timelines = []
        seen = set()
        for timeline in candidates:
            if timeline is None or id(timeline) in seen:
                continue
            seen.add(id(timeline))
            try:
                if hasattr(timeline, "winfo_exists") and not timeline.winfo_exists():
                    continue
            except tk.TclError:
                continue
            if hasattr(timeline, "segments") and self._timeline_matches_current_video(timeline):
                timelines.append(timeline)
        return timelines

    def _refresh_loop_timelines(self, timelines):
        for timeline in timelines:
            try:
                if hasattr(timeline, "save_segments_for_path"):
                    timeline.save_segments_for_path(getattr(timeline, "video_path", None))
                if hasattr(timeline, "redraw_timeline"):
                    timeline.redraw_timeline()
            except Exception as e:
                logging.info("[LoopCut] timeline refresh failed: %s", e)

    def draw_loop_bar(self):
        self.loop_bar_canvas.delete("all")
        if not self.player:
            return

        duration_ms = self.player.get_length()
        if duration_ms <= 0:
            return

        duration_s = duration_ms / 1000.0
        canvas_width = max(1, self.loop_bar_canvas.winfo_width())

        # Draw bookmark ticks even when loop mode is off (per-bookmark custom colors).
        for bm in self._get_progress_bar_bookmarks(duration_s):
            x_b = int((bm["time"] / duration_s) * canvas_width)
            # 2px marker for visibility on tiny (height=2) canvas.
            self.loop_bar_canvas.create_line(x_b, 0, x_b, 2, fill=bm["color"], width=2)

        if not self.loop_active:
            # Keep loop-specific overlays hidden when loop is off, but keep bookmark ticks.
            return

        timeline = next(iter(self._loop_visual_timelines()), None)

        # Draw all saved segments first as subtle inactive guides.
        if timeline and hasattr(timeline, "segments"):
            for seg in timeline.segments:
                if not isinstance(seg, dict):
                    continue
                start = seg.get("start")
                end = seg.get("end")
                if start is None or end is None:
                    continue
                try:
                    seg_start = max(0.0, min(float(start), duration_s))
                    seg_end = max(0.0, min(float(end), duration_s))
                except (TypeError, ValueError):
                    continue
                left = min(seg_start, seg_end)
                right = max(seg_start, seg_end)
                if right <= left:
                    continue
                x1 = int((left / duration_s) * canvas_width)
                x2 = int((right / duration_s) * canvas_width)
                if x2 <= x1:
                    continue
                self.loop_bar_canvas.create_line(x1, 2, x2, 2, fill="#444455", width=2)

        # Keep the currently active loop visually dominant in orange.
        if self.loop_start is None or self.loop_end is None:
            return
        left = min(float(self.loop_start), float(self.loop_end))
        right = max(float(self.loop_start), float(self.loop_end))
        if right <= left:
            return
        x1 = int((max(0.0, min(left, duration_s)) / duration_s) * canvas_width)
        x2 = int((max(0.0, min(right, duration_s)) / duration_s) * canvas_width)
        if x2 <= x1:
            return
        self.loop_bar_canvas.create_line(x1, 2, x2, 2, fill="#FFA500", width=5)



    # Soubor: video_operations.py
    # Uvnitř třídy VideoPlayer

    def set_loop_start(self, event=None):
        if not self.player:
            return
        new_start = self.player.get_time() / 1000.0
        timelines = self._loop_visual_timelines()
        for timeline in timelines:
            self._ensure_active_segment_for_shortcut(new_start, boundary="start", timeline=timeline)
        self.loop_start = new_start
        for timeline in timelines:
            # Keep timeline segment model in sync with player shortcut updates.
            timeline.loop_start = new_start
        self.loop_active = True
        logging.info(f"[🔁] Loop START nastaven: {self.loop_start:.2f}s. Smyčka je aktivní.")
        self._show_loop_cut_osd("Loop / Cut Start set")
        self.update_loop_bar_display() # <-- ZMĚNA

        # PŘIDAT: Informuj timeline, aby se překreslila
        self._refresh_loop_timelines(timelines)

    def set_loop_end(self, event=None):
        if not self.player:
            return
        new_end = self.player.get_time() / 1000.0
        timelines = self._loop_visual_timelines()
        for timeline in timelines:
            self._ensure_active_segment_for_shortcut(new_end, boundary="end", timeline=timeline)
        self.loop_end = new_end
        for timeline in timelines:
            # Keep timeline segment model in sync with player shortcut updates.
            timeline.loop_end = new_end
        self.loop_active = True
        logging.info(f"[🔁] Loop END nastaven: {self.loop_end:.2f}s. Smyčka je aktivní.")
        self._show_loop_cut_osd("Loop / Cut End set")
        self.update_loop_bar_display() # <-- ZMĚNA
      
        # PŘIDAT: Informuj timeline, aby se překreslila
        self._refresh_loop_timelines(timelines)

    def _ensure_active_segment_for_shortcut(self, new_time, boundary="start", far_threshold=2.0, timeline=None):
        if timeline is None:
            timelines = self._loop_visual_timelines()
            timeline = timelines[0] if timelines else None
        if not timeline or not hasattr(timeline, "segments"):
            return
        active_idx = getattr(timeline, "active_segment_index", None)
        has_active = isinstance(active_idx, int) and 0 <= active_idx < len(timeline.segments)
        create_new = not has_active

        # Keep the existing active segment unless the shortcut target is clearly far away.
        # Also keep the same segment when user is defining the opposite boundary right after.
        if has_active:
            seg = timeline.segments[active_idx]
            if isinstance(seg, dict):
                start = seg.get("start")
                end = seg.get("end")
                if start is not None and end is not None:
                    try:
                        left = min(float(start), float(end))
                        right = max(float(start), float(end))
                        # If segment is still near-zero, user is most likely finishing
                        # the second boundary of the same Loop / Cut via shortcuts.
                        if (right - left) <= 0.15:
                            create_new = False
                            left = right = min(float(start), float(end))
                        if boundary == "end" and self.loop_start is not None:
                            left = min(left, float(self.loop_start))
                            right = max(right, float(self.loop_start))
                        elif boundary == "start" and self.loop_end is not None:
                            left = min(left, float(self.loop_end))
                            right = max(right, float(self.loop_end))
                        if create_new:
                            create_new = (new_time < (left - far_threshold)) or (new_time > (right + far_threshold))
                    except (TypeError, ValueError):
                        create_new = True
                else:
                    create_new = True
            else:
                create_new = True

        if create_new:
            start = max(0.0, float(new_time))
            timeline.segments.append({"start": start, "end": start})
            timeline.active_segment_index = len(timeline.segments) - 1
            if hasattr(timeline, "_log_segments_state"):
                timeline._log_segments_state(f"shortcut created at {start:.3f}s")

    def _show_loop_cut_osd(self, text: str):
        if not self.player:
            return
        try:
            _Enable = 0
            _Text = 1
            _Timeout = 7
            self.player.video_set_marquee_int(_Enable, 1)
            self.player.video_set_marquee_string(_Text, text)
            self.player.video_set_marquee_int(_Timeout, 1500)
        except Exception as e:
            logging.info(f"[LoopCutOSD] Failed to show OSD: {e}")



    def toggle_loop(self, event=None):
        """
        Toggles the internal loop state and seeks to the start if activated.
        Also ensures the loop bar display is updated.
        """
        _prev_loop = getattr(self, "loop_active", False)
        self.loop_active = not _prev_loop
        logging.info(f"[VideoPlayer] Loop is now: {'ACTIVE' if self.loop_active else 'INACTIVE'}")

        # When turning loop ON, prefer the active timeline segment as source of truth.
        # This keeps playback loop behavior aligned with current segment selection.
        if self.loop_active:
            self._sync_loop_bounds_from_timeline_active_segment()

        # If loop was just activated, seek to the start.
        if self.loop_active and self.loop_start is not None:
            if hasattr(self, "player") and self.player:
                start_time_ms = int(self.loop_start * 1000)
                self.player.set_time(start_time_ms)
                logging.info(f"[VideoPlayer] Seeked to loop start: {self.loop_start:.2f}s")
        
        # --- THIS IS THE KEY LINE ---
        # Always update the visual loop bar display, regardless of state change.
        self.update_loop_bar_display()

    def _sync_loop_bounds_from_timeline_active_segment(self):
        timelines = self._loop_visual_timelines()
        timeline = timelines[0] if timelines else None
        if not timeline or not hasattr(timeline, "segments"):
            return
        idx = getattr(timeline, "active_segment_index", None)
        if not isinstance(idx, int) or not (0 <= idx < len(timeline.segments)):
            return
        seg = timeline.segments[idx]
        if not isinstance(seg, dict):
            return
        start = seg.get("start")
        end = seg.get("end")
        if start is None or end is None:
            return
        try:
            start = float(start)
            end = float(end)
        except (TypeError, ValueError):
            return
        if end <= start:
            return
        self.loop_start = start
        self.loop_end = end

    def _refresh_loop_state_after_video_switch(self, keep_enabled=False):
        # Clear stale visuals first; new bounds are applied below if available.
        self.loop_start = None
        self.loop_end = None
        self.loop_active = bool(keep_enabled)
        if keep_enabled:
            self._sync_loop_bounds_from_timeline_active_segment()
            if self.loop_start is None or self.loop_end is None:
                # No valid segment in the new video -> disable loop cleanly.
                self.loop_active = False
        self.update_loop_bar_display()




    # def clear_loop(self, event=None):
        # self.loop_start = None
        # self.loop_end = None
        # self.loop_active = False # <-- Vypnout smyčku
        # logging.info("🔁 Smyčka byla zrušena.")
        # self.draw_loop_bar()



    # Soubor: video_operations.py
    # Uvnitř třídy VideoPlayer

# Soubor: video_operations.py
# Uvnitř třídy VideoPlayer

    def set_loop_start_from_timeline(self, new_time):
        """Metoda volaná z timeline widgetu při dragování."""
        duration_s = self.player.get_length() / 1000.0
        min_dist = max(0.1, duration_s * 0.01) if duration_s > 0 else 0.1
        
        self.loop_start = min(new_time, self.loop_end - min_dist)
        self.redraw_timeline_widget() # Okamžitě překreslí timeline pro plynulou odezvu

    def set_loop_end_from_timeline(self, new_time):
        """Metoda volaná z timeline widgetu při dragování."""
        duration_s = self.player.get_length() / 1000.0
        min_dist = max(0.1, duration_s * 0.01) if duration_s > 0 else 0.1

        self.loop_end = max(new_time, self.loop_start + min_dist)
        self.redraw_timeline_widget() # Okamžitě překreslí timeline pro plynulou odezvu

    def redraw_timeline_widget(self):
        """Pomocná funkce pro překreslení timeline."""
        if hasattr(self, 'timeline_widget') and self.timeline_widget:
            self.timeline_widget.redraw_timeline()

    def update_loop_bar_display(self):
            """
            Vynutí překreslení zelené čáry smyčky pod hlavním posuvníkem.
            Tuto metodu je bezpečné volat z externích widgetů.
            """
            if hasattr(self, 'loop_bar_canvas') and self.loop_bar_canvas.winfo_exists():
                self.draw_loop_bar()
                # On fresh player start VLC can report 0 duration briefly.
                # Retry a few times so bookmark ticks appear immediately.
                try:
                    duration_ms = int(self.player.get_length()) if self.player else 0
                except Exception:
                    duration_ms = 0
                if duration_ms <= 0:
                    retries = int(getattr(self, "_loop_bar_refresh_retries", 0))
                    if retries < 8:
                        self._loop_bar_refresh_retries = retries + 1
                        try:
                            self.video_window.after(250, self.update_loop_bar_display)
                        except Exception:
                            pass
                else:
                    self._loop_bar_refresh_retries = 0



    # SOUBOR: video_operations.py

    def create_vlc_instance(self):
        """
        Creates a VLC instance with robust audio parameter validation
        to prevent errors and ghost instances.

        If self.use_gpu_upscale is True, forces Direct3D11 output and enables
        GPU upscaling (NVIDIA RTX Super Resolution or AMD FSR) with full
        hardware acceleration via --avcodec-hw=any.
        Requires VLC 3.0.19+ and GPU drivers with upscaling enabled in the
        NVIDIA Control Panel or AMD Software. A player restart is needed
        when this setting is toggled.
        """
        vlc_options, effective_gpu_upscale, effective_video_output, effective_hw_decoding = _build_vlc_options(
            video_path=self.video_path,
            controller=self.controller,
            video_output=self.video_output,
            audio_output=self.audio_output,
            hardware_decoding=self.hardware_decoding,
            audio_device=self.audio_device,
            use_gpu_upscale=self.use_gpu_upscale,
        )

        complete_vlc_command = " ".join(vlc_options)
        logging.info(f"Creating VLC instance with command: {complete_vlc_command}")

        # Safe instance creation with fallback.
        # If GPU upscale args fail, retry with standard settings so playback is not blocked.
        try:
            lock_wait_start = time.perf_counter()
            with _VLC_INSTANCE_INIT_LOCK:
                _log_vlc_timing("vlc.Instance primary lock wait", lock_wait_start)
                instance_start = time.perf_counter()
                instance = vlc.Instance(*vlc_options)
            _log_vlc_timing("vlc.Instance primary", instance_start)
            if instance:
                return instance
            raise RuntimeError("vlc.Instance() returned None")
        except Exception as e:
            _log_vlc_timing("vlc.Instance primary failed", instance_start)
            logging.error(f"[VLC] Error creating instance: {e}")
            if effective_gpu_upscale:
                logging.warning("[GPU Upscale] GPU upscale instance failed. Falling back to standard VLC settings.")
                fallback_options = [
                    '--file-logging',
                    '--logfile=vlc-log.txt',
                ]
                if effective_video_output:
                    fallback_options.insert(0, f'--vout={effective_video_output}')
                if effective_hw_decoding:
                    fallback_options.append(f'--avcodec-hw={effective_hw_decoding}')
                if sys.platform == "win32":
                    fallback_options.append('--aout=waveout')
                if getattr(self.controller, "vlc_enable_postproc", False):
                    postproc_q = int(getattr(self.controller, "vlc_postproc_quality", 6))
                    postproc_q = max(0, min(6, postproc_q))
                    fallback_options.append(f'--postproc-q={postproc_q}')
                filter_chain = []
                if getattr(self.controller, "vlc_enable_postproc", False):
                    filter_chain.append("postproc")
                if getattr(self.controller, "vlc_enable_gradfun", False):
                    filter_chain.append("gradfun")
                if filter_chain:
                    fallback_options.append(f'--video-filter={":".join(filter_chain)}')
                if getattr(self.controller, "vlc_enable_deinterlace", False):
                    fallback_options.append('--deinterlace=1')
                if getattr(self.controller, "vlc_skiploopfilter_disable", False):
                    fallback_options.append('--avcodec-skiploopfilter=0')
                try:
                    fallback_lock_wait_start = time.perf_counter()
                    with _VLC_INSTANCE_INIT_LOCK:
                        _log_vlc_timing("vlc.Instance fallback lock wait", fallback_lock_wait_start)
                        fallback_start = time.perf_counter()
                        instance = vlc.Instance(*fallback_options)
                    _log_vlc_timing("vlc.Instance fallback", fallback_start)
                    if instance:
                        logging.info("[VLC] Fallback instance created successfully.")
                        return instance
                except Exception as e2:
                    _log_vlc_timing("vlc.Instance fallback failed", fallback_start)
                    logging.error(f"[VLC] Fallback instance also failed: {e2}")
            return None

    def _ensure_vlc_player(self) -> bool:
        """Lazily create VLC Instance and MediaPlayer (must run on the Tk main thread)."""
        if self.instance and self.player:
            return True
        ensure_start = time.perf_counter()
        if not self.instance:
            self.instance = self.create_vlc_instance()
            if not self.instance:
                logging.error("[VLC] Failed to create VLC instance.")
                return False
        if not self.player:
            player_start = time.perf_counter()
            self.player = self.instance.media_player_new()
            _log_vlc_timing("media_player_new", player_start)
        if self.embed and getattr(self, "mute_embed", True):
            self._ensure_preview_muted()
        elif self.embed:
            self._ensure_embed_audio()
        _log_vlc_timing("_ensure_vlc_player total", ensure_start)
        return True

    @staticmethod
    def _is_remote_media_mrl(mrl: str) -> bool:
        """True for network/stream locations (not local filesystem paths)."""
        lower = (mrl or "").strip().lower()
        if not lower:
            return False
        return lower.startswith((
            "http://", "https://", "rtsp://", "rtsps://", "rtp://",
            "udp://", "mms://", "mmsh://", "dvd://", "vcd://", "cdda://",
            "screen://", "dshow://", "v4l2://", "smb://", "ftp://", "sftp://",
            "file://",  # already a location URI — use media_new / location API
        ))

    def _create_media(self, path, *options):
        """
        Create libVLC media for a local path or remote MRL.

        python-vlc's ``media_new()`` treats any string with ``:`` after index 1 as a
        URL (``media_new_location``). On Linux that breaks legal filenames such as
        ``clip (9:16).mp4`` or ``Title: subtitle.mp4``. Always use ``media_new_path``
        for local files — safe on Windows too (``C:\\...`` already went through path).
        """
        if not self.instance:
            raise RuntimeError("VLC instance is not initialized")
        mrl = str(path or "")
        if mrl and not self._is_remote_media_mrl(mrl) and hasattr(self.instance, "media_new_path"):
            media = self.instance.media_new_path(os.path.normpath(mrl))
        else:
            media = self.instance.media_new(mrl)
        for opt in options:
            if opt is None or opt == "":
                continue
            media.add_option(str(opt))
        return media

    def _apply_preview_media_options(self, media) -> None:
        """Disable audio track for muted embedded preview media."""
        if not self.embed or not getattr(self, "mute_embed", True) or media is None:
            return
        for opt in (":no-audio", "no-audio"):
            try:
                media.add_option(opt)
            except Exception:
                pass

    def _ensure_preview_muted(self) -> None:
        """Keep muted embeds silent (call after play(); VLC may reset volume)."""
        if getattr(self, "_cleaning_up", False) or self._is_vlc_stop_in_flight():
            return
        if not self.embed or not getattr(self, "mute_embed", True):
            return
        if not getattr(self, "player", None):
            return
        self.current_volume = 0
        try:
            self.player.audio_set_mute(True)
        except Exception:
            pass
        try:
            self.player.audio_set_volume(0)
        except Exception:
            pass

    def _ensure_embed_audio(self) -> None:
        """Restore volume for embeds that intentionally keep audio (e.g. compare Reference)."""
        if getattr(self, "_cleaning_up", False) or self._is_vlc_stop_in_flight():
            return
        if not self.embed or getattr(self, "mute_embed", True):
            return
        if not getattr(self, "player", None):
            return
        vol = int(getattr(self, "current_volume", 100) or 0)
        try:
            self.player.audio_set_mute(False)
        except Exception:
            pass
        try:
            self.player.audio_set_volume(max(0, min(100, vol)))
        except Exception:
            pass

    def _schedule_preview_mute_retries(self) -> None:
        """Re-apply mute shortly after play(); some VLC builds briefly output audio."""
        if not self.embed or not getattr(self, "mute_embed", True):
            return
        self._cancel_after_id_list("_preview_mute_after_ids")
        self._ensure_preview_muted()
        win = getattr(self, "video_window", None)
        if win is None:
            return
        ids = []
        for delay in (50, 150, 400):
            try:
                ids.append(win.after(delay, self._ensure_preview_muted))
            except Exception:
                pass
        self._preview_mute_after_ids = ids

    def _schedule_embed_audio_retries(self) -> None:
        """Re-apply volume after play for unmuted embeds."""
        if not self.embed or getattr(self, "mute_embed", True):
            return
        self._cancel_after_id_list("_embed_audio_after_ids")
        self._ensure_embed_audio()
        win = getattr(self, "video_window", None)
        if win is None:
            return
        ids = []
        for delay in (50, 150, 400):
            try:
                ids.append(win.after(delay, self._ensure_embed_audio))
            except Exception:
                pass
        self._embed_audio_after_ids = ids

    def apply_preferences(self):
        # Retire any prior instance/player cleanly so an in-flight stop is never orphaned.
        old_stop = getattr(self, "_vlc_async_stop", None)
        old_player = getattr(self, "player", None)
        old_instance = getattr(self, "instance", None)
        self._vlc_async_stop = None
        self.player = None
        self.instance = None
        self._loaded_video_path = None
        if old_stop is not None:
            old_stop.retire(release_instance=old_instance)
        elif old_player is not None:
            try:
                embed_vlc_window(old_player, 0)
            except Exception:
                pass
            _vlc_release_chain_in_background(old_player, old_instance)
        elif old_instance is not None:
            _vlc_release_player_in_background(None, old_instance)

        self.load_vlc_preferences()
        self.instance = self.create_vlc_instance()
        if self.instance:
            self.player = self.instance.media_player_new()
            logging.info("VLC settings applied and new instance created.")  # Debug
        else:
            logging.info("Failed to apply VLC preferences.")  # Debug

    def add_bookmark(self):
        """
        Ask for name and add bookmark at current playback time using app's universal dialog.
        """
        if not self.player:
            return

        current_time = self.player.get_time() / 1000
        default_name = f"Bookmark {len(self.bookmarks)+1}"

        def on_confirm(name):
            name = name.strip()
            if name:
                if len(self.bookmarks) < 500:
                    self.bookmarks.append({"name": name, "time": current_time})
                    self.save_bookmarks()
                    logging.info(f"Added bookmark: {name} @ {current_time}s")
                    logging.info("[DEBUG] ⟳ refresh bookmark markers kvůli novému bookmarku")
                    self._refresh_bookmark_marker_views()
                    ctrl = getattr(self, "controller", None)
                    if ctrl and hasattr(ctrl, "refresh_bookmark_manager_if_open"):
                        try:
                            ctrl.refresh_bookmark_manager_if_open(self.video_path)
                        except Exception as e:
                            logging.info("[Bookmark] manager refresh failed after add: %s", e)

        # Use the controller's universal_dialog
        if hasattr(self.controller, 'universal_dialog'):
            self.controller.universal_dialog(
                title="Add Bookmark",
                message="Enter bookmark name:",
                confirm_callback=on_confirm,
                input_field=True,
                default_input=default_name,
                modal=False,
            )
        else:
            logging.info("universal_dialog not available")

    def skip_to_next_bookmark(self):
        """Seek to the nearest bookmark after current playback time."""
        if not self.player:
            return
        sorted_times = self._get_bookmark_seek_times()
        if not sorted_times:
            logging.info("[Bookmark] No bookmarks available.")
            return

        base_time = self._bookmark_navigation_base_time()
        next_time = next((t for t in sorted_times if t > base_time + 0.001), None)
        if next_time is None:
            logging.info("[Bookmark] Already at or beyond the last bookmark.")
            return

        self._jump_to_bookmark_time(next_time)
        logging.info("[Bookmark] Jumped to next bookmark: %.2fs (base %.2fs)", next_time, base_time)

    def skip_to_previous_bookmark(self):
        """Seek to the nearest bookmark before current playback time."""
        if not self.player:
            return
        sorted_times = self._get_bookmark_seek_times()
        if not sorted_times:
            logging.info("[Bookmark] No bookmarks available.")
            return

        base_time = self._bookmark_navigation_base_time()
        prev_candidates = [t for t in sorted_times if t < base_time - 0.001]
        prev_time = prev_candidates[-1] if prev_candidates else None
        if prev_time is None:
            logging.info("[Bookmark] Already at or before the first bookmark.")
            return

        self._jump_to_bookmark_time(prev_time)
        logging.info("[Bookmark] Jumped to previous bookmark: %.2fs (base %.2fs)", prev_time, base_time)

    def _get_cut_boundaries(self):
        timeline = getattr(self, "timeline_widget", None)
        if not timeline or not hasattr(timeline, "segments"):
            return []
        boundaries = {
            float(t)
            for seg in timeline.segments
            if isinstance(seg, dict)
            for t in (seg.get("start"), seg.get("end"))
            if t is not None
        }
        return sorted(boundaries)

    def skip_to_next_cut(self):
        if not self.player:
            return
        boundaries = self._get_cut_boundaries()
        if not boundaries:
            logging.info("[Cut] No Loop / Cut boundaries available.")
            return
        current_time = max(0.0, self.player.get_time() / 1000.0)
        next_time = next((t for t in boundaries if t > current_time + 0.05), None)
        if next_time is None:
            logging.info("[Cut] Already at or beyond the last Loop / Cut boundary.")
            return
        self._clear_bookmark_nav_anchor()
        self.player.set_time(int(next_time * 1000))
        self.last_position = int(next_time * 1000)
        self._sync_seek_ui(next_time)
        logging.info("[Cut] Jumped to next Loop / Cut boundary: %.2fs", next_time)

    def skip_to_previous_cut(self):
        if not self.player:
            return
        boundaries = self._get_cut_boundaries()
        if not boundaries:
            logging.info("[Cut] No Loop / Cut boundaries available.")
            return
        current_time = max(0.0, self.player.get_time() / 1000.0)
        prev_candidates = [t for t in boundaries if t < current_time - 0.05]
        prev_time = prev_candidates[-1] if prev_candidates else None
        if prev_time is None:
            logging.info("[Cut] Already at or before the first Loop / Cut boundary.")
            return
        self._clear_bookmark_nav_anchor()
        self.player.set_time(int(prev_time * 1000))
        self.last_position = int(prev_time * 1000)
        self._sync_seek_ui(prev_time)
        logging.info("[Cut] Jumped to previous Loop / Cut boundary: %.2fs", prev_time)

    def long_seek(self, direction: int, seconds: float = 10.0):
        """Seek by a larger fixed delta. direction: +1 forward, -1 backward."""
        if not self.player:
            return
        try:
            current_ms = max(0, int(self.player.get_time()))
            duration_ms = max(0, int(self.player.get_length() or 0))
        except Exception:
            return

        delta_ms = int(max(0.1, float(seconds)) * 1000) * (1 if direction >= 0 else -1)
        target_ms = current_ms + delta_ms
        if duration_ms > 0:
            target_ms = min(max(0, target_ms), duration_ms)
        else:
            target_ms = max(0, target_ms)

        self._clear_bookmark_nav_anchor()
        self.player.set_time(target_ms)
        self.last_position = target_ms
        self._sync_seek_ui(target_ms / 1000.0)
        logging.info("[Seek] Long seek %s by %.1fs to %.2fs", "forward" if direction >= 0 else "backward", seconds, target_ms / 1000.0)

    def _get_video_fps(self) -> float:
        """Cached source FPS for frame stepping; defaults to 24 when unknown."""
        path = getattr(self, "video_path", None)
        cached = getattr(self, "_cached_fps", None)
        if (
            cached
            and cached > 0
            and getattr(self, "_cached_fps_path", None) == path
        ):
            return float(cached)

        fps = None
        if path:
            try:
                from utils import extract_video_info

                info = extract_video_info(path)
                raw = info.get("fps") if isinstance(info, dict) else None
                if raw is not None:
                    fps = float(raw)
            except Exception as e:
                logging.info("[Seek] FPS probe failed for %s: %s", path, e)
                fps = None

        if not fps or fps <= 0 or fps > 240:
            fps = 24.0
        self._cached_fps = float(fps)
        self._cached_fps_path = path
        return self._cached_fps

    def frame_step(self, direction: int):
        """Step one frame while paused. direction: +1 forward, -1 backward."""
        if not self.player:
            return
        try:
            st = self.player.get_state()
        except Exception:
            return
        if st not in (vlc.State.Playing, vlc.State.Paused):
            return

        # VLC next_frame() only advances while paused.
        if self.playing or st == vlc.State.Playing:
            self.pause_video()

        fps = self._get_video_fps()
        frame_ms = max(1, int(round(1000.0 / fps)))
        try:
            current_ms = max(0, int(self.player.get_time()))
            duration_ms = max(0, int(self.player.get_length() or 0))
        except Exception:
            return

        self._clear_bookmark_nav_anchor()

        if direction >= 0:
            used_next_frame = False
            try:
                self.player.next_frame()
                used_next_frame = True
            except Exception as e:
                logging.info("[Seek] next_frame failed: %s — falling back to seek", e)

            target_ms = current_ms + frame_ms
            if duration_ms > 0:
                target_ms = min(target_ms, duration_ms)
            if not used_next_frame:
                self.player.set_time(target_ms)
            self.last_position = target_ms
            self._sync_seek_ui(target_ms / 1000.0)
            logging.info("[Seek] Frame step forward (~%.3fs) to %.3fs", frame_ms / 1000.0, target_ms / 1000.0)
            return

        target_ms = max(0, current_ms - frame_ms)
        self.player.set_time(target_ms)
        self.last_position = target_ms
        self._sync_seek_ui(target_ms / 1000.0)
        logging.info("[Seek] Frame step backward (~%.3fs) to %.3fs", frame_ms / 1000.0, target_ms / 1000.0)



    def remove_bookmark_at(self, timestamp):
            """Removes the bookmark closest to the given timestamp (threshold 2s)."""
            threshold = 2.0 
            new_bookmarks = [b for b in self.markers if not (b["type"] == "bookmark" and abs(b["timestamp"] - timestamp) < threshold)]
            
            if len(new_bookmarks) < len(self.markers):
                # Tady pozor: self.markers obsahuje i titulky atd. Musíme aktualizovat 
                # zdroj dat v přehrávači!
                if hasattr(self.controller, 'current_video_window'):
                    player_win = self.controller.current_video_window
                    # Filtrujeme jen ty, co zbyly
                    player_win.bookmarks = [b for b in player_win.bookmarks if abs(b["time"] - timestamp) >= threshold]
                    player_win.save_bookmarks()
                    self.update_bookmarks()
                    self.redraw_timeline()
                    logging.info(f"Bookmark removed near {timestamp}s")


    def save_bookmarks(self):
        """
        Save all bookmarks to a JSON file.
        """
        if not self.bookmark_file:
            return
        bookmark_dir = os.path.dirname(self.bookmark_file)
        if bookmark_dir:
            os.makedirs(bookmark_dir, exist_ok=True)
        try:
            with open(self.bookmark_file, "w", encoding="utf-8") as f:
                json.dump(self._bookmarks_for_storage(self.bookmarks), f, indent=2)
        except Exception as e:
            logging.info(f"Failed to save bookmarks: {e}")

    def _bookmarks_for_storage(self, raw_bookmarks):
        """Normalize bookmark payload and drop legacy/auto display colors."""
        normalized = []
        for item in raw_bookmarks or []:
            if not isinstance(item, dict):
                continue
            t = item.get("time") if item.get("time") is not None else item.get("timestamp")
            if t is None:
                continue
            try:
                timestamp = max(0.0, float(t))
            except (TypeError, ValueError):
                continue
            name = item.get("name") if item.get("name") is not None else item.get("label", "")
            entry = {"name": str(name or ""), "time": timestamp}
            color = BookmarkManager._normalize_hex_color(item.get("color"))
            if BookmarkManager.is_custom_bookmark_color(color):
                entry["color"] = color
            normalized.append(entry)
        return normalized

    def _get_sidecar_bookmark_path(self, video_path: str) -> str:
        """
        Return bookmark sidecar path for a given video.

        Example:
            ``E:/videos/clip.mp4`` -> ``E:/videos/clip_bookmarks.json``
        """
        return os.path.splitext(video_path)[0] + "_bookmarks.json"

    def _get_legacy_bookmark_path(self, video_path: str) -> str:
        """
        Return the old bookmark path used by earlier versions.

        Legacy format:
            ``bookmarks/<video_basename>.json``
        """
        return os.path.join("bookmarks", f"{os.path.basename(video_path)}.json")

    def load_bookmarks(self):
        """
        Load bookmarks from JSON file if available.

        Preference order:
        1) Sidecar next to video (``<video_stem>_bookmarks.json``)
        2) Legacy sidecar (``<video>.json``)
        3) Legacy app-local file (``bookmarks/<basename>.json``)
        """
        self.bookmarks = []
        if not self.video_path:
            return

        sidecar_path = self._get_sidecar_bookmark_path(self.video_path)
        legacy_sidecar_path = f"{self.video_path}.json"
        legacy_path = self._get_legacy_bookmark_path(self.video_path)
        source_path = sidecar_path
        if not os.path.exists(source_path):
            source_path = legacy_sidecar_path if os.path.exists(legacy_sidecar_path) else legacy_path

        if os.path.exists(source_path):
            try:
                with open(source_path, "r", encoding="utf-8") as f:
                    self.bookmarks = self._bookmarks_for_storage(json.load(f))
                # Always save back to sidecar path from now on.
                self.bookmark_file = sidecar_path
            except Exception as e:
                logging.info(f"Failed to load bookmarks: {e}")
                self.bookmarks = []



    def generate_thumbnail(self, event=None):
        # Ensure a video is currently playing
        if not (self.player and self.player.is_playing()):
            logging.info("No video is currently playing.")
            return

        logging.info("Will create thumbnail for the currently playing video.")
        current_video = self.video_path  # path to the currently playing video

        # Check if we have a valid video path
        if not current_video:
            logging.info("No video path available.")
            return

        logging.info(f"current video: {current_video}")

        # Match grid entry (normcase: player path vs tree key can differ on Windows)
        thumbnail_info = self.controller.thumbnail_labels.get(current_video)
        if not thumbnail_info:
            nv = os.path.normcase(os.path.normpath(current_video))
            for key, info in self.controller.thumbnail_labels.items():
                try:
                    if os.path.normcase(os.path.normpath(key)) == nv:
                        thumbnail_info = info
                        current_video = key
                        break
                except Exception:
                    continue
        if not thumbnail_info:
            logging.info("Thumbnail not found in current layout.")
            return

        row, col = thumbnail_info["row"], thumbnail_info["col"]
        index = thumbnail_info["index"]

        thumbnail_format = self.controller.thumbnail_format
        current_time = self.player.get_time() / 1000
        total_duration = get_video_duration_mediainfo(current_video)

        if not total_duration or total_duration <= 0:
            logging.info(f"[WARN] Could not retrieve total duration for {current_video}, using fallback 1s.")
            total_duration = 1

        thumbnail_time = current_time

        logging.info(f"Generating thumbnail at {thumbnail_time:.1f}s of {self.video_name}")

        # Virtual grid draws on canvas slots; regular_thumbnails_frame is hidden — use same path as RMB refresh.
        if getattr(self.controller, "_vg_active", False):
            if hasattr(self.controller, "database"):
                self.controller.database.set_thumbnail_timestamp(
                    current_video, float(thumbnail_time)
                )
                logging.info(
                    "[DEBUG] Saved thumbnail timestamp: %.2fs", float(thumbnail_time)
                )

            thumbnail = create_video_thumbnail(
                video_path=current_video,
                thumbnail_size=self.controller.thumbnail_size,
                thumbnail_format=thumbnail_format,
                capture_method=self.controller.capture_method_var.get(),
                thumbnail_time=thumbnail_time,
                cache_enabled=self.controller.cache_enabled,
                overwrite=True,
                cache_dir=self.controller.thumbnail_cache_path,
                database=getattr(self.controller, "database", None),
            )

            if thumbnail:
                thumbnail_cache.set(
                    current_video,
                    thumbnail,
                    memory_cache=bool(getattr(self.controller, "memory_cache", True)),
                )
                self.controller._vg_apply_generated_thumb(current_video)
                try:
                    self.controller._vg_refresh_file_labels(current_video)
                except Exception:
                    pass
                if hasattr(self.controller, "_demo_toast"):
                    self.controller._demo_toast("demo_thumbs")
            elif self._manual_thumbnail_screenshot_fallback(
                current_video=current_video,
                thumbnail_time=thumbnail_time,
                thumbnail_info=thumbnail_info,
                row=row,
                col=col,
                index=index,
            ):
                if hasattr(self.controller, "_demo_toast"):
                    self.controller._demo_toast("demo_thumbs")
            else:
                logging.info(
                    "Failed to generate thumbnail for %s. Format: %s",
                    self.video_name,
                    thumbnail_format,
                )
            return

        thumbnail = create_video_thumbnail(
            video_path=current_video,
            thumbnail_size=self.controller.thumbnail_size,
            thumbnail_format=thumbnail_format,
            capture_method=self.controller.capture_method_var.get(),
            thumbnail_time=thumbnail_time,
            cache_enabled=self.controller.cache_enabled,
            overwrite=False,
            cache_dir=self.controller.thumbnail_cache_path,
            database=getattr(self.controller, "database", None),
        )

        if thumbnail:
            logging.info(f"Thumbnail generated for {self.video_name} at {thumbnail_time:.1f}s")

            if hasattr(self.controller, "database"):
                self.controller.database.set_thumbnail_timestamp(
                    current_video, float(thumbnail_time)
                )
                logging.info(
                    "[DEBUG] Saved thumbnail timestamp: %.2fs", float(thumbnail_time)
                )

            self.controller.create_file_thumbnail(
                file_path=current_video,
                file_name=self.video_name,
                row=row,
                col=col,
                index=index,
                thumbnail_time=thumbnail_time,
                overwrite=True,
                target_frame=self.controller.regular_thumbnails_frame,
            )
            if hasattr(self.controller, "_demo_toast"):
                self.controller._demo_toast("demo_thumbs")
        else:
            logging.info(f"Failed to generate thumbnail for {self.video_name}. Format: {thumbnail_format}")
            if self._manual_thumbnail_screenshot_fallback(
                current_video=current_video,
                thumbnail_time=thumbnail_time,
                thumbnail_info=thumbnail_info,
                row=row,
                col=col,
                index=index,
            ):
                if hasattr(self.controller, "_demo_toast"):
                    self.controller._demo_toast("demo_thumbs")



        
    
    def _manual_thumbnail_screenshot_fallback(
        self,
        current_video,
        thumbnail_time,
        thumbnail_info,
        row,
        col,
        index,
    ) -> bool:
        """Manual Shift+T fallback: save the visible video pixels as the thumbnail cache."""
        logging.info("[ManualThumb ScreenshotFallback] Trying visible-player screenshot fallback.")
        try:
            label = getattr(self, "video_label", None)
            if label is None or not label.winfo_exists():
                logging.info("[ManualThumb ScreenshotFallback] video_label is not available.")
                return False

            label.update_idletasks()
            x = int(label.winfo_rootx())
            y = int(label.winfo_rooty())
            w = int(label.winfo_width())
            h = int(label.winfo_height())
            if w <= 4 or h <= 4:
                logging.info(
                    "[ManualThumb ScreenshotFallback] invalid capture rect: %sx%s", w, h
                )
                return False

            bbox = (x, y, x + w, y + h)
            try:
                screen_img = ImageGrab.grab(bbox=bbox, all_screens=True)
            except TypeError:
                screen_img = ImageGrab.grab(bbox=bbox)

            target_size = tuple(self.controller.thumbnail_size)
            screen_img = screen_img.convert("RGB")
            screen_img = ImageOps.contain(screen_img, target_size, Image.LANCZOS)
            bg = Image.new("RGB", target_size, (71, 71, 71))
            bg.paste(
                screen_img,
                (
                    (target_size[0] - screen_img.size[0]) // 2,
                    (target_size[1] - screen_img.size[1]) // 2,
                ),
            )

            cache_dir_path, _ = get_cache_dir_path(
                current_video, os.path.abspath(self.controller.thumbnail_cache_path)
            )
            os.makedirs(cache_dir_path, exist_ok=True)
            cache_key = (
                f"{os.path.basename(current_video)}_"
                f"{target_size[0]}x{target_size[1]}.jpg"
            )
            cache_path = os.path.join(cache_dir_path, cache_key)
            bg.save(cache_path, format="JPEG")
            try:
                from file_operations import _write_thumb_src_meta
                from utils import file_fingerprint
                _write_thumb_src_meta(cache_path, file_fingerprint(current_video))
            except Exception:
                pass

            thumbnail = ctk.CTkImage(light_image=bg, dark_image=bg)
            thumbnail_cache.set(
                current_video,
                thumbnail,
                memory_cache=bool(getattr(self.controller, "memory_cache", True)),
            )

            database = getattr(self.controller, "database", None)
            if database is not None:
                try:
                    database.add_entry(os.path.basename(current_video), current_video, 0, 0)
                    database.set_thumbnail_timestamp(current_video, float(thumbnail_time))
                    logging.info(
                        "[DEBUG] Saved thumbnail timestamp: %.2fs",
                        float(thumbnail_time),
                    )
                except Exception as db_exc:
                    logging.info(
                        "[ManualThumb ScreenshotFallback] DB update failed for %s: %s",
                        current_video,
                        db_exc,
                    )

            if getattr(self.controller, "_vg_active", False):
                self.controller._vg_apply_generated_thumb(current_video)
                try:
                    self.controller._vg_refresh_file_labels(current_video)
                except Exception:
                    pass
            else:
                self.controller.create_file_thumbnail(
                    file_path=current_video,
                    file_name=self.video_name,
                    row=row,
                    col=col,
                    index=index,
                    thumbnail_time=thumbnail_time,
                    overwrite=False,
                    target_frame=self.controller.regular_thumbnails_frame,
                    is_refresh=True,
                )

            logging.info(
                "[ManualThumb ScreenshotFallback] Saved visible frame thumbnail: %s",
                cache_path,
            )
            return True
        except Exception as e:
            logging.info(
                "[ManualThumb ScreenshotFallback] Failed for %s: %s",
                current_video,
                e,
                exc_info=True,
            )
            return False


    # def generate_thumbnail(self, event=None):
        # current_time = self.player.get_time() // 1000  # Get current playback time in seconds
        # thumbnail = create_video_thumbnail(self.video_path, self.parent.thumbnail_size, thumbnail_time=current_time, overwrite=True)
        # if thumbnail:
            # logging.info(f"Thumbnail generated for {self.video_name} at {current_time} seconds.")
            # self.controller.refresh_thumbnail(self.video_path)  # Call to refresh the thumbnail browser
        # else:
            # logging.info(f"Failed to generate thumbnail for {self.video_name} at {current_time} seconds.")
    
    
    # def toggle_repeat(self):
            # self.is_repeating = not self.is_repeating
            # if self.is_repeating:
                # self.repeat_button.configure(text="Repeat On")
                # self.player.event_manager().event_attach(vlc.EventType.MediaPlayerEndReached, self.on_video_end)
            # else:
                # self.repeat_button.configure(text="Repeat Off")
                # self.player.event_manager().event_detach(vlc.EventType.MediaPlayerEndReached)

    def toggle_subtitles(self):
        self.subtitles_enabled = not self.subtitles_enabled
        self.refresh_subtitles(restart_media=True)
        logging.info(f"Subtitles are now {'on' if self.subtitles_enabled else 'off'}.")




    def toggle_repeat(self):
        self.is_repeating = not self.is_repeating

        if self.is_repeating:
            self.repeat_button.configure(
                text="",
                image=self.repeat_icon,
                fg_color=self.surface_high,
                hover_color=self.surface_high,
            )
            _spawn_daemon_thread(self.monitor_video, name="vlc-repeat-monitor")
        else:
            self.repeat_button.configure(
                text="",
                image=self.repeat_icon,
                fg_color=self.surface_low,
                hover_color=self.surface_low,
            )

        logging.info(f"Repeat is now {'on' if self.is_repeating else 'off'}.")

    def monitor_video(self):
        check_interval = 0.05  # Check every 50 ms
        end_threshold = 900  # 100 ms before the end

        while self.is_repeating:
            current_time = self.player.get_time()
            duration = self.player.get_length()
            
            # print (f"monitoring   duration  {duration}   time  {current_time}   duration- time :  {duration - current_time}  ")  
            
            if duration - current_time <= end_threshold:  # Smaller threshold for better precision
                self.player.set_time(0)
                self.player.play()
                logging.info(f"Video is restarting... (End detected at {current_time}/{duration} ms)")
           
            time.sleep(check_interval)  # Increased frequency of checks




    # def on_video_end(self, event):
        # if self.is_repeating:
            # def restart_video():
                # self.player.set_time(0)  # Seek to the start of the video

                # self.player.set_time(0)

                # logging.info("Video has ended, restarting...")

            # threading.Thread(target=restart_video).start()
                    
    def update_timer(self):
        if getattr(self, "_cleaning_up", False) or self._is_vlc_stop_in_flight():
            self._timer_after_id = None
            return
        try:
            if not self.video_window.winfo_exists():
                return
        except Exception:
            return
        if not (self.player and self.playing):
            self._timer_after_id = None
            return
        try:
            current_time = int(self.player.get_time() / 1000)
            total_time = int(self.player.get_length() / 1000)
        except Exception:
            self._timer_after_id = None
            return
        current_time_formatted = f"{current_time // 60:02}:{current_time % 60:02}"
        total_time_formatted = f"{total_time // 60:02}:{total_time % 60:02}"
        if hasattr(self, "timer_label") and self.timer_label.winfo_exists():
            self.timer_label.configure(
                text=f"{current_time_formatted} / {total_time_formatted}".lower()
            )
        try:
            self._timer_after_id = self.video_window.after(1000, self.update_timer)
        except Exception:
            self._timer_after_id = None

    

    def setup_volume_slider(self):
        """
        Sets up visible volume icon + volume slider in controls row.
        """
        volume_frame = ctk.CTkFrame(self.controls_frame, fg_color="transparent")
        volume_frame.pack(side=ctk.RIGHT, padx=(8, 8), pady=(0, 7))

        self.volume_label = ctk.CTkLabel(
            volume_frame,
            text="" if getattr(self, "volume_icon", None) else "vol",
            image=getattr(self, "volume_icon", None),
            cursor="hand2",
            text_color=self.on_surface,
        )
        self.volume_label.pack(side=ctk.LEFT, padx=(2, 2))
        self.volume_label.bind("<Button-1>", lambda e: self.toggle_mute())
        self._bind_icon_hover(
            self.volume_label,
            getattr(self, "volume_icon", None),
            getattr(self, "volume_icon_hover", None),
        )
        self.last_volume_before_mute = self.current_volume  # Store the initial volume

        self._volume_thumb_visible = False
        self._volume_percent = float(self.current_volume)

        self.volume_hit_host = ctk.CTkFrame(volume_frame, fg_color="transparent", width=108, height=20)
        self.volume_hit_host.pack(side=ctk.LEFT, padx=(0, 0))
        self.volume_hit_host.pack_propagate(False)

        self.volume_canvas = tk.Canvas(
            self.volume_hit_host,
            width=108,
            height=20,
            bg=self.surface_low,
            bd=0,
            highlightthickness=0,
            relief="flat",
            cursor="hand2",
        )
        self.volume_canvas.place(relx=0.5, rely=0.5, anchor="center")
        self.volume_canvas.bind("<Configure>", lambda e: self.render_volume_slider(self._volume_percent))
        self.volume_canvas.bind("<Enter>", self.show_volume_thumb)
        self.volume_canvas.bind("<Leave>", self.hide_volume_thumb)
        self.volume_canvas.bind("<Button-1>", self._volume_drag)
        self.volume_canvas.bind("<B1-Motion>", self._volume_drag)
        self.render_volume_slider(self._volume_percent)

    def toggle_mute(self):
        """
        Toggles the volume between mute (0) and the last known volume level.
        """
        if self.player.audio_get_volume() > 0:
            # If sound is on, mute it
            self.last_volume_before_mute = self.player.audio_get_volume()
            self.player.audio_set_volume(0)
            self.render_volume_slider(0)
            logging.info("Volume muted.")
        else:
            # If sound is muted, restore it to the last known volume
            self.player.audio_set_volume(self.last_volume_before_mute)
            self.render_volume_slider(self.last_volume_before_mute)
            logging.info(f"Volume unmuted to {self.last_volume_before_mute}%.")
        

    
    
    # def setup_volume_slider(self):
        # style = ttk.Style()
        # style.theme_use('default')

        # Load the custom images for the slider trough and thumb
        # self.volume_trough_image = PhotoImage(file="volume.png")
        # self.triangle_thumb_image = PhotoImage(file="triangle_thumb.png")

        # Check if the custom element already exists before creating it
        # try:
            # style.element_create("custom.Horizontal.Scale.trough", "image", self.volume_trough_image)
            # style.element_create("custom.Horizontal.Scale.slider", "image", self.triangle_thumb_image)
        # except tk.TclError:
            # pass  # Elements already exist

        # style.layout("Custom.Horizontal.TScale",
                     # [('custom.Horizontal.Scale.trough', {'sticky': 'nswe'}),
                      # ('custom.Horizontal.Scale.slider', {'side': 'left', 'sticky': ''})])

        # style.configure("Custom.Horizontal.TScale",
                        # troughcolor='grey',
                        # sliderthickness=15)

        # volume_frame = ttk.Frame(self.controls_frame)
        # volume_frame.pack(side=tk.RIGHT, padx=5)

        # Adding a label to indicate volume
        # volume_label = ttk.Label(volume_frame, text="Volume:")
        # volume_label.pack(side=tk.LEFT, padx=5)

        # self.volume_slider = ttk.Scale(volume_frame, from_=0, to=100, orient=tk.HORIZONTAL, style="Custom.Horizontal.TScale",
                                       # command=self.update_volume)
        # self.volume_slider.set(100)  # Default volume level
        # self.volume_slider.pack(side=tk.LEFT, padx=5)

        # self.update_volume(self.volume_slider.get())

    def display_first_frame(self):
        if not self.video_path:
            logging.info("[VideoPlayer] display_first_frame: no video_path, skipped.")
            return
        if not self._ensure_player_ready_for_media():
            return

        media = self._create_media(self.video_path)
        self._apply_preview_media_options(media)
        try:
            self.player.set_media(media)
        finally:
            try:
                media.release()
            except Exception:
                pass
        self._mark_media_loaded()
        self._safe_set_hwnd(self.video_label)

        # In some VLC builds we must briefly play first, then pause.
        # Keep this non-blocking to avoid UI stalls.
        self._ensure_preview_muted()
        self.player.play()
        self._schedule_preview_mute_retries()
        self._schedule_embed_audio_retries()

        def _pause_first_frame():
            self._display_first_frame_pause_after_id = None
            if getattr(self, "_cleaning_up", False) or self._is_vlc_stop_in_flight():
                return
            if self.player:
                self.player.pause()

        self._display_first_frame_pause_after_id = self.video_window.after(120, _pause_first_frame)
        self._schedule_decode_placeholder_checks()

        logging.info("First frame displayed (paused).")  # Debug


    def load_icons(self):
            """
            Loads player control icons from the /icons subdirectory using the parent's default directory.
            NOTE: overwrites original paths to look into the new icons folder.
            """
            for attr in (
                "play_button_icon", "play_button_icon_hover",
                "stop_button_icon", "stop_button_icon_hover",
                "rewind_start_button_icon", "rewind_start_button_icon_hover",
                "rewind_end_button_icon", "rewind_end_button_icon_hover",
                "skip_next_button_icon", "skip_next_button_icon_hover",
                "skip_back_button_icon", "skip_back_button_icon_hover",
                "fullscreen_button_icon", "fullscreen_button_icon_hover",
                "repeat_icon", "repeat_icon_hover",
                "settings_icon", "settings_icon_hover",
                "loop_menu_icon", "loop_menu_icon_hover",
                "playlist_icon", "subtitles_icon",
                "volume_icon", "volume_icon_hover",
            ):
                setattr(self, attr, None)
            try:
                # Resolve icons dir: parent may be the main app or an embed frame (CTkFrame).
                app_dir = getattr(self.parent, "default_directory", None)
                if not app_dir:
                    controller = getattr(self, "controller", None)
                    app_dir = getattr(controller, "default_directory", None) if controller else None
                if not app_dir:
                    app_dir = os.path.dirname(os.path.abspath(__file__))
                P = os.path.join(app_dir, "icons")
                
                # Načtení ikon s novou cestou (normál + hover cyan)
                self.play_button_icon, self.play_button_icon_hover = self._icon_hover_pair(
                    os.path.join(P, "play.png")
                )
                self.stop_button_icon, self.stop_button_icon_hover = self._icon_hover_pair(
                    os.path.join(P, "stop.png")
                )
                self.rewind_start_button_icon, self.rewind_start_button_icon_hover = (
                    self._icon_hover_pair(os.path.join(P, "rewind_start.png"))
                )
                self.rewind_end_button_icon, self.rewind_end_button_icon_hover = (
                    self._icon_hover_pair(os.path.join(P, "rewind_end.png"))
                )
                self.skip_next_button_icon, self.skip_next_button_icon_hover = (
                    self._icon_hover_pair(os.path.join(P, "skip_next.png"))
                )
                self.skip_back_button_icon, self.skip_back_button_icon_hover = (
                    self._icon_hover_pair(os.path.join(P, "skip_back.png"))
                )
                self.fullscreen_button_icon, self.fullscreen_button_icon_hover = (
                    self._icon_hover_pair(os.path.join(P, "fullscreen.png"))
                )
                self.repeat_icon, self.repeat_icon_hover = self._icon_hover_pair(
                    os.path.join(P, "repeat.png"), alpha_mult=0.8
                )
                right_icon_size = (17, 17)
                self.settings_icon, self.settings_icon_hover = self._icon_hover_pair(
                    os.path.join(P, "settings.png"), size=right_icon_size, tint_color="#545959"
                )
                self.loop_menu_icon = None
                self.loop_menu_icon_hover = None
                for _loop_name in ("loop_ab.png", "loop_range.png", "loop_menu.png"):
                    _lp = os.path.join(P, _loop_name)
                    if os.path.isfile(_lp):
                        self.loop_menu_icon, self.loop_menu_icon_hover = (
                            self._icon_hover_pair(_lp, size=right_icon_size, tint_color="#545959")
                        )
                        break
                self.playlist_icon = self._load_tinted_icon(os.path.join(P, "playlist_ico.png"))
                self.subtitles_icon = self._load_tinted_icon(os.path.join(P, "subtitles.png"))
                self.volume_icon, self.volume_icon_hover = self._icon_hover_pair(
                    os.path.join(P, "volume.png"), size=right_icon_size
                )
                
                logging.info("Player icons loaded successfully from /icons.")
            except Exception as e:
                logging.error("Icon files not found in /icons, using text buttons: %s", e)
    
    def load_iconsOld(self):
        try:
            # Use CTkImage instead of PhotoImage
            self.play_button_icon = ctk.CTkImage(Image.open("play.png"), size=(20, 20))
            self.stop_button_icon = ctk.CTkImage(Image.open("stop.png"), size=(20, 20))
            self.rewind_start_button_icon = ctk.CTkImage(Image.open("rewind_start.png"), size=(20, 20))
            self.rewind_end_button_icon = ctk.CTkImage(Image.open("rewind_end.png"), size=(20, 20))
            self.skip_next_button_icon = ctk.CTkImage(Image.open("skip_next.png"), size=(20, 20))
            self.skip_back_button_icon = ctk.CTkImage(Image.open("skip_back.png"), size=(20, 20))
            self.fullscreen_button_icon = ctk.CTkImage(Image.open("fullscreen.png"), size=(20, 20))
            self.repeat_icon = ctk.CTkImage(Image.open("repeat.png"), size=(20, 20))
            self.playlist_icon = ctk.CTkImage(Image.open("playlist_ico.png"), size=(20, 20))
            self.subtitles_icon = ctk.CTkImage(Image.open("subtitles.png"), size=(20, 20))
            self.volume_icon = ctk.CTkImage(Image.open("volume.png"), size=(20, 20))
            
            logging.info("Icons loaded successfully.")  # Debug
        except Exception as e:
            logging.info("Icon files not found, using text buttons instead: %s", e)  # Debug

    # def load_icons(self):
        # try:
            # self.play_button_icon = tk.PhotoImage(file="play.png")
            # self.stop_button_icon = tk.PhotoImage(file="stop.png")
            # self.rewind_start_button_icon = tk.PhotoImage(file="rewind_start.png")
            # self.rewind_end_button_icon = tk.PhotoImage(file="rewind_end.png")
            # self.skip_next_button_icon = tk.PhotoImage(file="skip_next.png")
            # self.skip_back_button_icon = tk.PhotoImage(file="skip_back.png")
            # self.fullscreen_button_icon = tk.PhotoImage(file="fullscreen.png")
            # logging.info("Icons loaded successfully.")  # Debug
        # except Exception as e:
            # logging.info("Icon files not found, using text buttons instead:", e)  # Debug



    def create_buttons(self):
        
        # def try_show_playlist():
            # if hasattr(self, "playlist_manager") and callable(getattr(self.playlist_manager, "show_playlist", None)):
                # self.playlist_manager.show_playlist()
            # else:
                # logging.info("[❌] Cannot open playlist – playlist_manager or show_playlist is not available.")

        
        
        buttonWidth = 40
        # CTkButton rejects transparent for hover_color; match controls bar so hover = no extra chrome.
        toolbar_bg = self.surface_low
        buttonFG_color = toolbar_bg
        icon_hover = toolbar_bg
        button_text = self.on_surface
        btn_padx = 6
        controls_pady = (0, 7)
        # Hover feedback = cyan icon only (see _wire_toolbar_icon_hovers).
        # Replace ttk.Button with CTkButton and remove text for buttons with icons
        self.play_button = ctk.CTkButton(self.controls_frame, width=buttonWidth, height=28, text="", image=self.play_button_icon, command=self.toggle_play, fg_color=buttonFG_color, hover_color=icon_hover, text_color=button_text, corner_radius=4)
        self.rewind_start_button = ctk.CTkButton(self.controls_frame, width=buttonWidth, height=28, fg_color=buttonFG_color, hover_color=icon_hover, text_color=button_text, corner_radius=4, text="", image=self.rewind_start_button_icon, command=self.rewind_to_start)
        self.rewind_end_button = ctk.CTkButton(self.controls_frame, width=buttonWidth, height=28, fg_color=buttonFG_color, hover_color=icon_hover, text_color=button_text, corner_radius=4, text="", image=self.rewind_end_button_icon, command=self.rewind_to_end)
        # self.close_button = ctk.CTkButton(self.controls_frame,width= 65, text="Close", fg_color=buttonFG_color, command=self.close_video_player)  # No icon, so keep the text
        self.skip_back_button = ctk.CTkButton(self.controls_frame, width=buttonWidth, height=28, fg_color=buttonFG_color, hover_color=icon_hover, text_color=button_text, corner_radius=4, text="", image=self.skip_back_button_icon, command=self.skip_back)
        self.skip_next_button = ctk.CTkButton(self.controls_frame, width=buttonWidth, height=28, fg_color=buttonFG_color, hover_color=icon_hover, text_color=button_text, corner_radius=4, text="", image=self.skip_next_button_icon, command=self.skip_next)
        self.fullscreen_button = ctk.CTkButton(self.controls_frame, width=buttonWidth, height=28, fg_color=buttonFG_color, hover_color=icon_hover, text_color=button_text, corner_radius=4, text="", image=self.fullscreen_button_icon, command=self.toggle_fullscreen)
        self.repeat_button = ctk.CTkButton(self.controls_frame, width=buttonWidth, height=28, fg_color=buttonFG_color, hover_color=icon_hover, text_color=button_text, corner_radius=4, text="", image=self.repeat_icon, command=self.toggle_repeat)
        _settings_ico = getattr(self, "settings_icon", None)
        self.video_menu_button = ctk.CTkButton(
            self.controls_frame,
            width=buttonWidth,
            height=28,
            fg_color=buttonFG_color,
            hover_color=icon_hover,
            text_color=button_text,
            corner_radius=4,
            text="" if _settings_ico else "⋮",
            image=_settings_ico,
            command=self.show_video_menu
        )
        # )
        _loop_ico = getattr(self, "loop_menu_icon", None)
        self.loop_menu_button = ctk.CTkButton(
            self.controls_frame,
            width=buttonWidth,
            height=28,
            fg_color=buttonFG_color,
            hover_color=icon_hover,
            text_color="#545959" if not _loop_ico else button_text,
            corner_radius=4,
            text="" if _loop_ico else "a>b",
            image=_loop_ico,
            command=self.show_loop_menu
        )


        # self.subtitles_button = ctk.CTkButton(self.controls_frame,width= buttonWidth,fg_color=buttonFG_color, text="", image=self.subtitles_icon, command=self.toggle_subtitles)

        # Pack the buttons
        self.play_button.pack(side=ctk.LEFT, padx=btn_padx, pady=controls_pady)
        self.rewind_start_button.pack(side=ctk.LEFT, padx=btn_padx, pady=controls_pady)
        self.rewind_end_button.pack(side=ctk.LEFT, padx=btn_padx, pady=controls_pady)
        # self.close_button.pack(side=ctk.RIGHT, padx=5)
        self.skip_back_button.pack(side=ctk.LEFT, padx=btn_padx, pady=controls_pady)
        self.skip_next_button.pack(side=ctk.LEFT, padx=btn_padx, pady=controls_pady)
        self.fullscreen_button.pack(side=ctk.LEFT, padx=btn_padx, pady=controls_pady)
        self.repeat_button.pack(side=ctk.LEFT, padx=btn_padx, pady=controls_pady)
        # self.playlist_button.pack(side=ctk.LEFT, padx=5)
        # self.subtitles_button.pack(side=ctk.LEFT, padx=5)
        self.video_menu_button.pack(side=ctk.RIGHT, padx=btn_padx, pady=controls_pady)
        self.loop_menu_button.pack(side=ctk.RIGHT, padx=btn_padx, pady=controls_pady)
        

        # Apply icon to play button if icon is available
        self.play_button.configure(image=self.play_button_icon if self.play_button_icon else None, text="" if self.play_button_icon else "play")

        self._wire_toolbar_icon_hovers()

    # def create_buttons(self):
        # self.play_button = ttk.Button(self.controls_frame, text="Play", command=self.toggle_play)
        # self.rewind_start_button = ttk.Button(self.controls_frame, text="Rewind to Start", command=self.rewind_to_start)
        # self.rewind_end_button = ttk.Button(self.controls_frame, text="Rewind to End", command=self.rewind_to_end)
        # self.close_button = ttk.Button(self.controls_frame, text="Close", command=self.close_video_player)
        # self.skip_back_button = ttk.Button(self.controls_frame, image=self.skip_back_button_icon, command=self.skip_back)
        # self.skip_next_button = ttk.Button(self.controls_frame, image=self.skip_next_button_icon, command=self.skip_next)
        # self.fullscreen_button = ttk.Button(self.controls_frame, image=self.fullscreen_button_icon, command=self.toggle_fullscreen)

        # self.play_button.pack(side=tk.LEFT, padx=5)
        # self.rewind_start_button.pack(side=tk.LEFT, padx=5)
        # self.rewind_end_button.pack(side=tk.LEFT, padx=5)
        # self.close_button.pack(side=tk.RIGHT, padx=5)
        # self.skip_back_button.pack(side=tk.LEFT, padx=5)
        # self.skip_next_button.pack(side=tk.LEFT, padx=5)
        # self.fullscreen_button.pack(side=tk.LEFT, padx=5)

        # self.configure_buttons_with_icons()

        # self.play_button.config(image=self.play_button_icon if self.play_button_icon else None, text="" if self.play_button_icon else "Play")

    def toggle_hud(self):
        # Změníme nastavení přímo v hlavní aplikaci
        current = getattr(self.controller, "video_show_hud", True)
        self.controller.video_show_hud = not current

        logging.info(f"[HUD] Přepnuto na: {self.controller.video_show_hud}")

        # Reagujeme na změnu
        if self.controller.video_show_hud:
            self.show_hud()
        else:
            if self.player:
                self.player.video_set_marquee_int(0, 0) # Skrýt

    def _init_cinematic_theme(self):
        """Design tokens for the Cinematic Observer player skin."""
        available_fonts = {name.lower() for name in tkfont.families()}
        preferred_family = "Manrope" if "manrope" in available_fonts else "Segoe UI"

        # Base colors
        self.surface_dim = "#131313"
        self.surface_low = "#1A1C1E"
        self.surface_high = "#2A2D30"
        self.button_hover = "#2A2D30"
        self.on_surface = "#B0B3B8"

        # Accent colors
        self.primary = "#65E5F9"
        self.primary_container = "#41BCCA"
        self.volume_primary = "#3A8FA5"  # timeline cyan, ztlumená / tmavší pro volume fill
        self.cyan = "#87D7E8"
        self.orange = "#FF8C00"
        self.orange_hover = "#FF9A26"

        # Subtle line fallback
        self.outline_soft = "#35393F"
        self.surface_outline = "#272A2D"
        self.dwm_border = "#1A1C1E"

        # Typography
        self.telemetry_font = ctk.CTkFont(family=preferred_family, size=11, weight="normal")
        
    def _apply_acrylic_if_available(self):
        """Schedule acrylic after DWM chrome — immediate acrylic can fight apply_style('dark')."""
        if self.embed or sys.platform != "win32":
            return
        flag = os.environ.get("VIBE_PLAYER_ACRYLIC", "").strip().lower()
        if flag not in ("1", "true", "yes", "on"):
            logging.info(
                "[UI] Acrylic off by default (set env VIBE_PLAYER_ACRYLIC=1 to enable). "
                "Acrylic + embedded VLC HWND can crash with access violation on some setups."
            )
            return
        try:
            self.video_window.after(150, self._apply_acrylic_deferred)
        except Exception as exc:
            logging.info("[UI] Could not schedule acrylic: %s", exc)

    def _apply_acrylic_deferred(self):
        if self.embed or not self.video_window.winfo_exists():
            return
        try:
            import pywinstyles
            self.video_window.update_idletasks()
            self.video_window.update()
            pywinstyles.apply_style(self.video_window, "acrylic")
            logging.info("[UI] Acrylic style applied (deferred).")
        except Exception as exc:
            logging.info("[UI] Acrylic deferred apply failed: %s", exc)

    def _get_player_native_hwnd(self, *, log: bool = True, refresh: bool = False) -> int | None:
        """
        HWND for the real Win32 toplevel. pywinstyles uses GetParent(winfo_id()) only;
        CTk sometimes needs GetAncestor(..., GA_ROOT) like the main app titlebar helper.
        """
        if self.embed or sys.platform != "win32":
            return None
        if getattr(self, "_cleaning_up", False):
            return None
        try:
            if not self.video_window.winfo_exists():
                return None
        except Exception:
            return None
        if not refresh:
            cached = getattr(self, "_cached_player_owner_hwnd", None)
            if cached and not self.embed:
                return cached
        try:
            if refresh or log:
                self.video_window.update_idletasks()
                self.video_window.update()
            cid = int(self.video_window.winfo_id())
            user32 = ctypes.windll.user32
            GA_ROOT = 2
            parent = int(user32.GetParent(cid) or 0)
            root = int(user32.GetAncestor(cid, GA_ROOT) or 0)
            hwnd = root or parent or cid
            if hwnd and not self.embed:
                self._cached_player_owner_hwnd = hwnd
            if log:
                logging.info(
                    "[UI] Player Win32 HWND: child=0x%x parent=0x%x root=0x%x → using 0x%x",
                    cid,
                    parent,
                    root,
                    hwnd,
                )
            return hwnd if hwnd else None
        except Exception as exc:
            if log:
                logging.info("[UI] Failed to resolve player HWND: %s", exc)
            return None

    def _dwm_force_immersive_dark(self, hwnd: int | None) -> None:
        if not hwnd or sys.platform != "win32":
            return
        try:
            DWMWA_USE_IMMERSIVE_DARK_MODE = 20
            use_dark = ctypes.c_int(1)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd,
                DWMWA_USE_IMMERSIVE_DARK_MODE,
                ctypes.byref(use_dark),
                ctypes.sizeof(use_dark),
            )
            logging.info("[UI] DwmSetWindowAttribute(USE_IMMERSIVE_DARK_MODE) on 0x%x OK.", hwnd)
        except Exception as exc:
            logging.info("[UI] DwmSetWindowAttribute dark mode failed: %s", exc)

    def _apply_win32_window_chrome_deferred(self, _evt=None):
        """
        Run after the CTk toplevel exists on screen so pywinstyles.detect() sees a valid HWND.
        apply_style('dark') alone often leaves a light caption on some builds; pair with
        change_header_color + explicit DWM immersive dark on the root HWND.
        """
        if self.embed or sys.platform != "win32":
            return
        if not self.video_window.winfo_exists():
            return

        hwnd = self._get_player_native_hwnd(refresh=True)
        self._dwm_force_immersive_dark(hwnd)

        try:
            import pywinstyles
        except ImportError:
            logging.info("[UI] pywinstyles not installed — only ctypes DWM dark was applied.")
            return

        w = self.video_window
        try:
            pywinstyles.apply_style(w, "dark")
            logging.info("[UI] pywinstyles apply_style('dark') OK (deferred).")
        except Exception as exc:
            logging.info("[UI] pywinstyles apply_style('dark') failed: %s", exc)

        try:
            pywinstyles.change_header_color(w, self.surface_dim)
            logging.info("[UI] pywinstyles change_header_color(%s) OK.", self.surface_dim)
        except Exception as exc:
            logging.info("[UI] pywinstyles change_header_color failed: %s", exc)

        try:
            pywinstyles.change_border_color(w, self.dwm_border)
            logging.info("[UI] pywinstyles change_border_color(%s) OK.", self.dwm_border)
        except Exception as exc:
            logging.info("[UI] pywinstyles change_border_color failed: %s", exc)

        try:
            pywinstyles.change_title_color(w, self.on_surface)
            logging.info("[UI] pywinstyles change_title_color OK.")
        except Exception as exc:
            logging.info("[UI] pywinstyles change_title_color failed: %s", exc)

        if os.environ.get("VIBE_PLAYER_TRY_SET_OPACITY", "").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        ):
            try:
                pywinstyles.set_opacity(w, 1.0, color=self.surface_dim)
                logging.info("[UI] pywinstyles.set_opacity (experimental) applied.")
            except Exception as exc:
                logging.info("[UI] pywinstyles.set_opacity failed: %s", exc)

    def _configure_window_chrome(self):
        """
        Modern DWM look: always keep native frame (rounded corners, shadow, resize, close).
        On Windows: pywinstyles dark title chrome + thin border matching Cinematic Observer.
        Captionless / overrideredirect is intentionally not supported (poor UX).
        """
        if self.embed:
            return

        for key in ("VIBE_PLAYER_CAPTIONLESS", "VIBE_PLAYER_BORDERLESS"):
            if os.environ.get(key, "").strip().lower() in ("1", "true", "yes", "on"):
                logging.info(
                    "[UI] %s is set but ignored — using standard window with DWM styling.", key
                )
                break

        try:
            self.video_window.overrideredirect(False)
        except Exception as exc:
            logging.info("[UI] overrideredirect(False) failed: %s", exc)

        if sys.platform != "win32":
            logging.info("[UI] Non-Windows: standard window chrome only.")
            return

        try:
            self.video_window.after(10, self._apply_win32_window_chrome_deferred)
            self.video_window.after(300, self._apply_win32_window_chrome_deferred)
        except Exception as exc:
            logging.info("[UI] Could not schedule deferred window chrome: %s", exc)

    def _load_tinted_icon(
        self,
        path,
        size=(24, 24),
        alpha_mult: float = 1.0,
        tint_color: str | None = None,
    ):
        """Load icon and tint non-transparent pixels (default: on_surface; optional hex)."""
        base = Image.open(path).convert("RGBA").resize(size, Image.LANCZOS)
        alpha = base.getchannel("A")
        if alpha_mult != 1.0:
            alpha = alpha.point(lambda p: int(max(0, min(255, round(float(p) * alpha_mult)))))
        fill = tint_color if tint_color is not None else self.on_surface
        tint_rgb = Image.new("RGBA", base.size, fill)
        tint_rgb.putalpha(alpha)
        return ctk.CTkImage(tint_rgb, size=size)

    def _icon_hover_pair(
        self,
        path,
        size=(24, 24),
        *,
        alpha_mult: float = 1.0,
        tint_color: str | None = None,
    ):
        """Normal + hover (primary cyan) tint for toolbar icons."""
        normal = self._load_tinted_icon(
            path, size=size, alpha_mult=alpha_mult, tint_color=tint_color
        )
        hover = self._load_tinted_icon(
            path, size=size, alpha_mult=alpha_mult, tint_color=self.primary
        )
        return normal, hover

    def _bind_icon_hover(self, widget, normal_img, hover_img):
        if not normal_img or not hover_img:
            return

        def _in(_e):
            widget.configure(image=hover_img)

        def _out(_e):
            widget.configure(image=normal_img)

        widget.bind("<Enter>", _in)
        widget.bind("<Leave>", _out)

    def _setup_open_full_app_overlay(self):
        """Create the lightweight-mode entry point to the full browser."""
        if self.embed or not callable(getattr(self.controller, "open_library", None)):
            return
        self.open_full_app_overlay_button = ctk.CTkButton(
            self._video_stack,
            width=118,
            height=30,
            corner_radius=15,
            border_width=1,
            border_color=self.outline_soft,
            fg_color="#111315",
            hover_color=self.surface_high,
            text_color=self.on_surface,
            text="Open full app",
            font=self.telemetry_font,
            command=self.controller.open_library,
        )
        self.open_full_app_overlay_button.place_forget()
        self.open_full_app_overlay_button.bind("<Enter>", self._show_open_full_app_overlay, add="+")
        self.open_full_app_overlay_button.bind("<Motion>", self._show_open_full_app_overlay, add="+")

    def _show_open_full_app_overlay(self, event=None):
        button = getattr(self, "open_full_app_overlay_button", None)
        if self.embed or button is None or getattr(self, "_cleaning_up", False):
            return
        try:
            if not self.video_window.winfo_exists():
                return
            button.place(relx=1.0, rely=0.0, x=-14, y=14, anchor="ne")
            button.lift()
        except Exception:
            return
        job = getattr(self, "_open_full_app_overlay_hide_job", None)
        if job:
            try:
                self.video_window.after_cancel(job)
            except Exception:
                pass
        try:
            self._open_full_app_overlay_hide_job = self.video_window.after(
                1800, self._hide_open_full_app_overlay_if_idle
            )
        except Exception:
            self._open_full_app_overlay_hide_job = None

    def _hide_open_full_app_overlay_if_idle(self):
        self._open_full_app_overlay_hide_job = None
        button = getattr(self, "open_full_app_overlay_button", None)
        if button is None:
            return
        try:
            px = int(self.video_window.winfo_pointerx())
            py = int(self.video_window.winfo_pointery())
        except Exception:
            px = py = -1
        if self._point_in_widget(button, px, py):
            self._show_open_full_app_overlay()
            return
        try:
            button.place_forget()
        except Exception:
            pass

    def disable_open_full_app_overlay(self):
        """Hide the full-app launcher after it has started the browser once."""
        job = getattr(self, "_open_full_app_overlay_hide_job", None)
        if job:
            try:
                self.video_window.after_cancel(job)
            except Exception:
                pass
        self._open_full_app_overlay_hide_job = None
        button = getattr(self, "open_full_app_overlay_button", None)
        if button is None:
            return
        try:
            button.place_forget()
            button.destroy()
        except Exception:
            pass
        self.open_full_app_overlay_button = None

    def _play_button_hover_enter(self, _e):
        if not getattr(self, "play_button_icon", None):
            return
        if getattr(self, "playing", False):
            self.play_button.configure(
                image=getattr(self, "stop_button_icon_hover", None) or self.stop_button_icon
            )
        else:
            self.play_button.configure(
                image=getattr(self, "play_button_icon_hover", None) or self.play_button_icon
            )

    def _play_button_hover_leave(self, _e):
        if not getattr(self, "play_button_icon", None):
            return
        if getattr(self, "playing", False):
            self.play_button.configure(image=self.stop_button_icon)
        else:
            self.play_button.configure(image=self.play_button_icon)

    def _wire_toolbar_icon_hovers(self):
        """Cyan icon on hover; toolbar bg matches fg/hover so CTk shows no extra chrome."""
        self.play_button.bind("<Enter>", self._play_button_hover_enter)
        self.play_button.bind("<Leave>", self._play_button_hover_leave)

        self._bind_icon_hover(
            self.rewind_start_button,
            getattr(self, "rewind_start_button_icon", None),
            getattr(self, "rewind_start_button_icon_hover", None),
        )
        self._bind_icon_hover(
            self.rewind_end_button,
            getattr(self, "rewind_end_button_icon", None),
            getattr(self, "rewind_end_button_icon_hover", None),
        )
        self._bind_icon_hover(
            self.skip_back_button,
            getattr(self, "skip_back_button_icon", None),
            getattr(self, "skip_back_button_icon_hover", None),
        )
        self._bind_icon_hover(
            self.skip_next_button,
            getattr(self, "skip_next_button_icon", None),
            getattr(self, "skip_next_button_icon_hover", None),
        )
        self._bind_icon_hover(
            self.fullscreen_button,
            getattr(self, "fullscreen_button_icon", None),
            getattr(self, "fullscreen_button_icon_hover", None),
        )
        self._bind_icon_hover(
            self.repeat_button,
            getattr(self, "repeat_icon", None),
            getattr(self, "repeat_icon_hover", None),
        )

        si, sih = getattr(self, "settings_icon", None), getattr(
            self, "settings_icon_hover", None
        )
        if si and sih:
            self._bind_icon_hover(self.video_menu_button, si, sih)
        else:

            def _vm_in(_e):
                self.video_menu_button.configure(text_color=self.primary)

            def _vm_out(_e):
                self.video_menu_button.configure(text_color=self.on_surface)

            self.video_menu_button.bind("<Enter>", _vm_in)
            self.video_menu_button.bind("<Leave>", _vm_out)

        li, lih = getattr(self, "loop_menu_icon", None), getattr(
            self, "loop_menu_icon_hover", None
        )
        if li and lih:
            self._bind_icon_hover(self.loop_menu_button, li, lih)
        else:

            def _lm_in(_e):
                self.loop_menu_button.configure(text_color=self.primary)

            def _lm_out(_e):
                self.loop_menu_button.configure(text_color="#545959")

            self.loop_menu_button.bind("<Enter>", _lm_in)
            self.loop_menu_button.bind("<Leave>", _lm_out)

    def _normalized_media_path(self, path):
        if not path:
            return None
        try:
            return os.path.normcase(os.path.abspath(path))
        except OSError:
            return os.path.normcase(path)

    def _mark_media_loaded(self):
        self._loaded_video_path = self._normalized_media_path(self.video_path)

    def _safe_set_hwnd(self, widget):
        if (
            not self.player
            or self._is_vlc_stop_in_flight()
            or not widget
            or not widget.winfo_exists()
        ):
            return
        try:
            embed_vlc_window(self.player, widget.winfo_id())
        except Exception as exc:
            logging.info("[VLC] embed window failed: %s", exc)

    def _safe_clear_hwnd(self):
        if not self.player or self._is_vlc_stop_in_flight():
            return
        try:
            embed_vlc_window(self.player, 0)
        except Exception as exc:
            logging.info("[VLC] clear embed window failed: %s", exc)
           
           
    def _bind_video_context_menu(self):
        """Toolbar: Tk Button-3. Video plane: pynput (VLC HWND eats Tk events)."""
        if self.embed or not self.show_video_button_bar:
            return

        def _on_rmb(event):
            self.show_video_menu(event)

        controls = getattr(self, "controls_frame", None)
        if controls is not None:
            self._bind_rmb_recursive(controls, _on_rmb)

    @staticmethod
    def _bind_rmb_recursive(widget, callback) -> None:
        try:
            widget.bind("<Button-3>", callback, add="+")
        except Exception:
            pass
        try:
            children = widget.winfo_children()
        except Exception:
            return
        for child in children:
            VideoPlayer._bind_rmb_recursive(child, callback)

    @staticmethod
    def _point_in_widget(widget, x: int, y: int) -> bool:
        try:
            ax = int(widget.winfo_rootx())
            ay = int(widget.winfo_rooty())
            w = int(widget.winfo_width())
            h = int(widget.winfo_height())
        except Exception:
            return False
        if w < 2 or h < 2:
            return False
        return ax <= x < ax + w and ay <= y < ay + h

    def _pointer_on_video_surface(self, x: int, y: int) -> bool:
        """True when (x, y) is on the video stack, not the bottom toolbar."""
        if not self._point_in_widget(self.video_window, x, y):
            return False
        if self.is_cursor_over_toolbar(x, y):
            return False
        overlay = getattr(self, "open_full_app_overlay_button", None)
        if overlay is not None and self._point_in_widget(overlay, x, y):
            return False
        for widget in (
            getattr(self, "video_area", None),
            getattr(self, "_video_stack", None),
            getattr(self, "video_label", None),
        ):
            if widget is not None and self._point_in_widget(widget, x, y):
                return True
        return False

    def _get_player_owner_hwnd(self) -> int | None:
        """Root Win32 HWND for this player (standalone window or embed host toplevel)."""
        if sys.platform != "win32":
            return None
        if getattr(self, "_cleaning_up", False):
            return None
        try:
            if not self.video_window.winfo_exists():
                return None
        except Exception:
            return None
        if not self.embed:
            return self._get_player_native_hwnd(log=False)
        cached = getattr(self, "_cached_player_owner_hwnd", None)
        if cached:
            return cached
        try:
            top = self.video_window.winfo_toplevel()
            cid = int(top.winfo_id())
            user32 = ctypes.windll.user32
            GA_ROOT = 2
            hwnd = int(user32.GetAncestor(cid, GA_ROOT) or cid) or None
            if hwnd:
                self._cached_player_owner_hwnd = hwnd
            return hwnd
        except Exception:
            return None

    def _hwnd_owned_by_player(self, hwnd: int) -> bool:
        owner = self._get_player_owner_hwnd()
        if not owner or not hwnd:
            return False
        try:
            user32 = ctypes.windll.user32
            GA_ROOT = 2
            owner_root = int(user32.GetAncestor(owner, GA_ROOT) or owner)
            cur = int(hwnd)
            for _ in range(64):
                if not cur:
                    break
                if cur in (owner, owner_root):
                    return True
                if int(user32.GetAncestor(cur, GA_ROOT) or 0) == owner_root:
                    return True
                cur = int(user32.GetParent(cur) or 0)
        except Exception:
            return False
        return False

    def _screen_click_hits_player_window(self, screen_x: int, screen_y: int) -> bool:
        """
        True when this app's window is topmost at (screen_x, screen_y).

        pynput sees every click on screen; Tk geometry alone is not enough when another
        app covers the player but the click still falls inside its on-screen rectangle.
        """
        if getattr(self, "_cleaning_up", False) or getattr(self, "_pynput_bridge_dead", True):
            return False
        try:
            if not self.video_window.winfo_exists():
                return False
        except Exception:
            return False
        if sys.platform != "win32":
            try:
                return self.video_window.focus_displayof() is not None
            except Exception:
                return False
        if not self._get_player_owner_hwnd():
            return False
        try:
            user32 = ctypes.windll.user32

            class _POINT(ctypes.Structure):
                _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

            pt = _POINT(int(screen_x), int(screen_y))
            hwnd = int(user32.WindowFromPoint(pt) or 0)
            return self._hwnd_owned_by_player(hwnd)
        except Exception:
            return False

    def _drain_pynput_queue(self) -> None:
        try:
            while True:
                self._pynput_queue.get_nowait()
        except queue.Empty:
            pass

    def _start_global_mouse_listener_async(self) -> None:
        """Start pynput off the Tk thread; Windows hooks can stall during rapid player reopen."""
        def _run() -> None:
            if getattr(self, "_pynput_bridge_dead", True) or getattr(self, "_cleaning_up", False):
                return
            try:
                listener = mouse.Listener(
                    on_click=self._on_global_click,
                    on_move=self._on_global_mouse_move,
                )
                listener.start()
                self.global_listener = listener
                logging.info("[pynput bridge] global mouse listener started.")
                if getattr(self, "_pynput_bridge_dead", True) or getattr(self, "_cleaning_up", False):
                    try:
                        listener.stop()
                    except Exception:
                        pass
                    self.global_listener = None
            except Exception as e:
                logging.info("[pynput bridge] global mouse listener start failed: %s", e)

        # Never Thread.start() on the UI thread here: Font.__del__ during bootstrap
        # deadlocks mainloop (UI waits on _started; Font waits on Tk). Use pre-warmed pool.
        try:
            from tk_font_gc_fix import spawn as _ui_spawn

            _ui_spawn(_run)
        except Exception:
            threading.Thread(
                target=_run,
                name="VideoPlayerPynputStart",
                daemon=True,
            ).start()

    def _menu_popup_xy(self, x_root: int, y_root: int) -> tuple[int, int]:
        """Keep popup inside the player toplevel (avoids multi-monitor geometry glitches)."""
        try:
            wx = int(self.video_window.winfo_rootx())
            wy = int(self.video_window.winfo_rooty())
            ww = int(self.video_window.winfo_width())
            wh = int(self.video_window.winfo_height())
            margin = 8
            x_root = max(wx + margin, min(int(x_root), wx + max(margin, ww - margin)))
            y_root = max(wy + margin, min(int(y_root), wy + max(margin, wh - margin)))
        except Exception:
            pass
        return x_root, y_root

    def show_video_menu(self, event=None, *, x_root=None, y_root=None):
        menu = create_menu(self.controller, self.video_window)
        self._guard_menu_commands(menu)
        hmap = getattr(self.controller, "hotkeys_map", None) or DEFAULT_HOTKEYS
        _hk = {**DOCUMENTED_EXTRA_HOTKEYS, **hmap}

        def _cmd(label, command, action=None, accelerator=None, **kwargs):
            opts = {"label": label, "command": command, **kwargs}
            acc = accelerator
            if acc is None and action:
                acc = menu_accel(_hk, action)
            if acc:
                opts["accelerator"] = acc
            menu.add_command(**opts)

        if callable(getattr(self.controller, "open_library", None)):
            # Hardcoded bind in player init (not in hotkeys_map)
            _cmd("Open full app", self.controller.open_library, accelerator="Ctrl+L")
            menu.add_separator()

        _cmd("Toggle Subtitles", self.toggle_subtitles)
        _cmd("Create Thumbnail", self.generate_thumbnail, "video_generate_thumbnail")

        _cmd("Add Bookmark", self.add_bookmark, "video_add_bookmark")
        _cmd("Previous Bookmark", self.skip_to_previous_bookmark, "bookmark_prev")
        _cmd("Next Bookmark", self.skip_to_next_bookmark, "bookmark_next")

        can_bookmark_manager = bool(
            self.video_path
            and os.path.isfile(self.video_path)
            and hasattr(self.controller, "show_bookmark_manager")
        )
        _cmd(
            "Show Bookmark Manager",
            lambda: self.controller.show_bookmark_manager(self.video_path),
            state="normal" if can_bookmark_manager else "disabled",
        )

        if getattr(self, "use_gpu_upscale", False):
            menu.add_separator()
            _cmd("GPU Upscale Diagnostics...", self.show_gpu_upscale_diagnostics)

        _cmd(
            "Save Frame as Image",
            self.save_frame_as_image,
            "video_capture_frame",
        )
        _cmd("Show Playlist", self.controller.Open_playlist)
        _cmd(
            "Add to Existing Playlist",
            self.controller.add_selected_to_playlist,
            "add_to_playlist",
        )
        _cmd(
            "Add to New Playlist",
            lambda: self.controller.add_selected_to_playlist(new_playlist=True),
            "new_playlist",
        )

        if self.video_path and os.path.isfile(self.video_path):
            menu.add_separator()
            append_external_apps_cascade(
                menu,
                self.video_window,
                self.video_path,
                prepare_submenu=self._guard_menu_commands,
            )

        menu.add_separator()

        append_rating_submenu(
            menu,
            self.controller,
            self.video_path,
            hotkeys_map=_hk,
            guard_menu_fn=self._guard_menu_commands,
        )

        speed_menu = tk.Menu(menu, tearoff=0)
        self._guard_menu_commands(speed_menu)
        speeds = [1.0, 0.9, 0.8, 0.7, 0.6, 0.5, 0.4, 0.3, 0.2]
        for spd in speeds:
            label = f"{'▶  ' if spd == self.current_speed else '      '}{spd:.1f}x"
            speed_menu.add_command(
                label=label,
                command=lambda s=spd: self.set_playback_speed(s)
            )
        _speed_up = menu_accel(_hk, "video_speed_up")
        _speed_down = menu_accel(_hk, "video_speed_down")
        _speed_acc = None
        if _speed_down and _speed_up:
            _speed_acc = f"{_speed_down} / {_speed_up}"
        elif _speed_up or _speed_down:
            _speed_acc = _speed_up or _speed_down
        _speed_opts = {"label": f"Speed  [{self.current_speed:.1f}x]", "menu": speed_menu}
        if _speed_acc:
            _speed_opts["accelerator"] = _speed_acc
        menu.add_cascade(**_speed_opts)


        # Budoucí rozšíření
        # menu.add_command(label="📁 Add to Playlist", command=...)
        # menu.add_command(label="🔎 Auto Tag Files", command=...)

        if x_root is not None and y_root is not None:
            x, y = int(x_root), int(y_root)
        elif event is not None:
            x, y = int(event.x_root), int(event.y_root)
        else:
            x = int(self.video_menu_button.winfo_rootx())
            y = int(self.video_menu_button.winfo_rooty() + self.video_menu_button.winfo_height())
        x, y = self._menu_popup_xy(x, y)
        try:
            self._begin_popup_menu_guard(menu)
            menu.tk_popup(x, y)
        finally:
            try:
                menu.grab_release()
            except Exception:
                pass




    def show_loop_menu(self):
        """
        Creates and displays a dropdown menu for loop controls.
        The menu is positioned directly under the button that called it.
        """
        # Create the menu using the helper function, parented to the controller
        menu = create_menu(self.controller, self.controls_frame)
        self._guard_menu_commands(menu)
        hmap = getattr(self.controller, "hotkeys_map", None) or DEFAULT_HOTKEYS
        _hk = {**DOCUMENTED_EXTRA_HOTKEYS, **hmap}

        def _cmd(label, command, action=None):
            opts = {"label": label, "command": command}
            if action:
                acc = menu_accel(_hk, action)
                if acc:
                    opts["accelerator"] = acc
            menu.add_command(**opts)

        # Add commands that call existing methods within this VideoPlayer instance
        _cmd("Set Loop Start", self.set_loop_start, "loop_start")
        _cmd("Set Loop End", self.set_loop_end, "loop_end")
        menu.add_separator()
        _cmd("Toggle Loop ON/OFF", self.toggle_loop, "loop_toggle")

        # Get the screen coordinates of the loop menu button
        x = self.loop_menu_button.winfo_rootx()
        y = self.loop_menu_button.winfo_rooty() + self.loop_menu_button.winfo_height()

        # Display the menu at the calculated position
        try:
            self._begin_popup_menu_guard(menu)
            menu.tk_popup(x, y)
        finally:
            try:
                menu.grab_release()
            except Exception:
                pass


    def configure_buttons_with_icons(self):
        if self.rewind_start_button_icon:
            self.rewind_start_button.config(image=self.rewind_start_button_icon, text="")
            logging.info("Rewind start button configured with icon.")  # Debug
        if self.rewind_end_button_icon:
            self.rewind_end_button.config(image=self.rewind_end_button_icon, text="")
            logging.info("Rewind end button configured with icon.")  # Debug

    def on_resize(self, event):
        if event.widget == self.video_window:
            self.resizing = True
            self.resizing = False

    def toggle_play(self, event=None):
        logging.info(f"[DEBUG] toggle_play: playing={self.playing}, hovered={getattr(self, '_hovered', False)}")
        if self._is_vlc_stop_in_flight():
            return
        if not hasattr(self, 'player') or self.player is None:
            logging.info("[DEBUG] No player instance!")
            return
        
        if not self.playing:
            self.play_video()
        else:
            self.pause_video()

    def set_playback_speed(self, speed: float):
        """Set playback speed while preserving audio pitch via --audio-time-stretch."""
        self.current_speed = speed
        if self.player:
            self.player.set_rate(speed)
        self.show_speed_hud(speed)
        logging.info(f"[Speed] Playback speed set to {speed}x")

    def show_speed_hud(self, speed: float):
        """Zobrazí aktuální rychlost přehrávání jako OSD overlay pomocí VLC marquee."""
        if not self.player:
            return
        try:
            _Enable   = 0
            _Text     = 1
            _Color    = 2
            _Opacity  = 3
            _Position = 4
            _Size     = 30
            _Timeout  = 7

            label = "▶▶" if speed > 1.0 else ("▶" if speed == 1.0 else "◀◀")
            text = f"{label}  {speed:.1f}x".lower()

            self.player.video_set_marquee_int(_Enable, 1)
            self.player.video_set_marquee_string(_Text, text)
            self.player.video_set_marquee_int(_Color, 0xFFFF00)   # Žlutá – odlišná od bílého titulku
            self.player.video_set_marquee_int(_Opacity, 220)
            self.player.video_set_marquee_int(_Size, 28)
            self.player.video_set_marquee_int(_Timeout, 1500)     # Zmizí za 1.5 s
            self.player.video_set_marquee_int(_Position, 8)       # Střed dole
        except Exception as e:
            logging.info(f"[SpeedHUD] Chyba při zobrazování OSD: {e}")

    def save_frame_as_image(self, event=None):
        """Capture current frame to Pictures/vibe_player and confirm via player HUD."""
        out_path = save_capture_image(
            self.controller, self.video_path, self.player, method="ffmpeg"
        )
        if out_path:
            self.show_capture_saved_hud(os.path.basename(out_path))
        else:
            self.show_capture_saved_hud(None, failed=True)

    def show_capture_saved_hud(self, filename, *, failed: bool = False):
        """Brief OSD confirmation after Save Frame (VLC marquee)."""
        if not self.player:
            return
        try:
            _Enable = 0
            _Text = 1
            _Color = 2
            _Opacity = 3
            _Position = 4
            _Size = 30
            _Timeout = 7

            if failed:
                text = "Frame save failed"
                color = 0xFF5555
            else:
                name = filename or "image.png"
                # Keep OSD readable on long filenames
                if len(name) > 64:
                    stem, ext = os.path.splitext(name)
                    name = stem[:60] + "…" + ext
                text = f"Frame saved: {name}"
                color = 0x7CFF7C

            self.player.video_set_marquee_int(_Enable, 1)
            self.player.video_set_marquee_string(_Text, text)
            self.player.video_set_marquee_int(_Color, color)
            self.player.video_set_marquee_int(_Opacity, 230)
            self.player.video_set_marquee_int(_Size, 26)
            self.player.video_set_marquee_int(_Timeout, 2500)
            self.player.video_set_marquee_int(_Position, 8)  # bottom center
        except Exception as e:
            logging.info(f"[CaptureHUD] Failed to show OSD: {e}")

    def speed_step(self, direction: int):
        """Change speed by one step. direction: +1 = faster, -1 = slower."""
        steps = [0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0]
        try:
            idx = steps.index(self.current_speed)
        except ValueError:
            idx = steps.index(1.0)
        new_idx = max(0, min(len(steps) - 1, idx + direction))
        self.set_playback_speed(steps[new_idx])
        logging.info(f"[Speed] Step {'+' if direction > 0 else ''}{direction} → {steps[new_idx]}x")

    def _on_video_window_configure_sync(self, event=None) -> None:
        """Keep Tk fullscreen flag, internal state, and toolbar visibility in sync (multi-monitor safe)."""
        if getattr(self, "_cleaning_up", False):
            return
        if event is not None and getattr(event, "widget", None) is not self.video_window:
            return
        try:
            if not self.video_window.winfo_exists():
                return
        except Exception:
            return
        try:
            fs_attr = bool(self.video_window.attributes("-fullscreen"))
        except Exception:
            fs_attr = False
        if self.is_fullscreen:
            if not fs_attr:
                self.is_fullscreen = False
                if self.listener:
                    try:
                        self.listener.stop()
                    except Exception:
                        pass
                    self.listener = None
                self.show_controls_frame()
            return
        if fs_attr:
            try:
                self.video_window.attributes("-fullscreen", False)
            except Exception:
                pass
            try:
                if str(self.video_window.state()) == "zoomed":
                    self.video_window.state("normal")
            except Exception:
                pass
        if getattr(self, "controls_frame", None) is not None and not self.controls_frame_visible:
            self.show_controls_frame()

    def _reconcile_window_mode_before_play(self) -> None:
        """After manual window moves / botched fullscreen exit, clear stuck maximize or -fullscreen."""
        if self.embed or self.is_fullscreen:
            return
        try:
            if not self.video_window.winfo_exists():
                return
        except Exception:
            return
        self._on_video_window_configure_sync()

    def toggle_fullscreen(self, event=None):
        self.is_fullscreen = not self.is_fullscreen
        if self.is_fullscreen:
            self.previous_geometry = self.video_window.geometry()
            # Avoid state("zoomed") + -fullscreen together — breaks on multi-monitor Windows.
            self.video_window.attributes("-fullscreen", True)
            self.video_window.attributes('-topmost', False)
            self.video_label.place(relx=0, rely=0, relwidth=1, relheight=1)
            if getattr(self, "_broken_playback_overlay_active", False):
                self._broken_playback_overlay.lift()

            # self.video_window.bind("<Escape>", self.exit_fullscreen)
            
            # Hide controls during fullscreen
            self.hide_controls_frame()
            logging.info("Entered fullscreen mode.")
                        # Start the global mouse listener
            if not self.listener:
                self.listener = mouse.Listener(on_move=self.check_mouse_position)
                self.listener.start()
            
            # Ensure the video resizes to fullscreen
            self.resize_video_to_fullscreen()

            # Reassign video output to the fullscreen window
            self._safe_set_hwnd(self.video_label)

        else:
            self.exit_fullscreen()
    
    def _handle_escape_key(self, event=None):
        if self.embed:
            return None
        try:
            is_tk_fullscreen = bool(self.video_window.attributes("-fullscreen"))
        except Exception:
            is_tk_fullscreen = False

        if self.is_fullscreen or is_tk_fullscreen:
            self.exit_fullscreen()
            return "break"
        try:
            if str(self.video_window.state()) == "zoomed":
                self.video_window.state("normal")
                self.show_controls_frame()
                self.video_label.place(relx=0, rely=0, relwidth=1, relheight=1)
                if getattr(self, "_broken_playback_overlay_active", False):
                    self._broken_playback_overlay.lift()
                self._safe_set_hwnd(self.video_label)
                self._keep_player_window_topmost()
                logging.info("Returned video window from maximized to windowed mode.")
                return "break"
        except Exception as e:
            logging.debug("[VideoPlayer] Escape windowed-mode handler failed: %s", e)
        return None


    def is_cursor_over_toolbar(self, x, y):
        controls = getattr(self, "controls_frame", None)
        if controls is not None and self._point_in_widget(controls, x, y):
            return True
        return False
        
            
    def is_cursor_over_video(self, x, y):
        if hasattr(self, "video_label") and self._point_in_widget(self.video_label, x, y):
            return True
        if hasattr(self, "video_area") and self._point_in_widget(self.video_area, x, y):
            return True
        if hasattr(self, "video_window") and self._point_in_widget(self.video_window, x, y):
            return True
        return False
                
            



    def _global_click_toggle_if_over_video(self, x: int, y: int) -> None:
        """Hit-test + play toggle; must run on the Tk main thread only."""
        if getattr(self, "_cleaning_up", False) or getattr(self, "_pynput_bridge_dead", True):
            return
        try:
            if not self.video_window.winfo_exists():
                return
        except Exception:
            return
        try:
            px = int(self.video_window.winfo_pointerx())
            py = int(self.video_window.winfo_pointery())
        except Exception:
            px, py = int(x), int(y)
        if not self._pointer_on_video_surface(px, py):
            return
        if getattr(self, "_ignore_next_global_lmb_after_menu", False):
            if time.monotonic() <= float(getattr(self, "_ignore_next_global_lmb_after_menu_until", 0.0) or 0.0):
                self._ignore_next_global_lmb_after_menu = False
                self._ignore_next_global_lmb_after_menu_until = 0.0
                self._suppress_global_click_toggle(0.25)
                logging.info("[pynput] ignored first LMB after popup menu at (%s,%s)", px, py)
                return
            self._ignore_next_global_lmb_after_menu = False
            self._ignore_next_global_lmb_after_menu_until = 0.0
        if self._global_click_toggle_suppressed():
            logging.info("[pynput] click ignored while popup menu interaction is active at (%s,%s)", px, py)
            return
        if not self._screen_click_hits_player_window(px, py):
            logging.debug(
                "[pynput] click at (%s,%s) over player rect but another window is on top — ignored",
                px,
                py,
            )
            return
        logging.info("[DEBUG] Global mouse click on video at (%s,%s)", px, py)
        self.toggle_play()

    def _guard_menu_commands(self, menu):
        """Wrap menu commands so their selection click cannot toggle video playback."""
        for method_name in ("add_command", "add_checkbutton", "add_radiobutton"):
            original = getattr(menu, method_name, None)
            if original is None:
                continue

            def wrapper(*args, _original=original, **kwargs):
                command = kwargs.get("command")
                if callable(command):
                    def guarded_command(*a, _command=command, **kw):
                        self._suppress_global_click_toggle(0.6)
                        return _command(*a, **kw)

                    kwargs["command"] = guarded_command
                return _original(*args, **kwargs)

            setattr(menu, method_name, wrapper)
        return menu

    def _begin_popup_menu_guard(self, menu=None):
        """Ignore global player clicks while a popup menu is open above the video."""
        self._popup_menu_active = True
        self._ignore_next_global_lmb_after_menu = True
        self._ignore_next_global_lmb_after_menu_until = time.monotonic() + 10.0
        self._suppress_global_click_toggle(0.8)
        if menu is not None:
            try:
                menu.bind("<Unmap>", lambda _e: self._schedule_end_popup_menu_guard(), add="+")
            except Exception:
                pass
            try:
                self.video_window.after(100, lambda m=menu: self._poll_popup_menu_guard(m))
            except Exception:
                pass
        try:
            self.video_window.after(10000, self._end_popup_menu_guard)
        except Exception:
            pass

    def _poll_popup_menu_guard(self, menu):
        try:
            menu_open = bool(menu.winfo_ismapped())
        except Exception:
            menu_open = False
        if menu_open:
            try:
                self.video_window.after(250, lambda m=menu: self._poll_popup_menu_guard(m))
                return
            except Exception:
                pass
        self._schedule_end_popup_menu_guard()

    def _schedule_end_popup_menu_guard(self):
        self._suppress_global_click_toggle(0.35)
        try:
            self.video_window.after(350, self._end_popup_menu_guard)
        except Exception:
            self._end_popup_menu_guard()

    def _end_popup_menu_guard(self):
        self._popup_menu_active = False

    def _suppress_global_click_toggle(self, seconds: float = 0.35):
        self._ignore_global_click_until = max(
            float(getattr(self, "_ignore_global_click_until", 0.0) or 0.0),
            time.monotonic() + float(seconds),
        )

    def _global_click_toggle_suppressed(self) -> bool:
        if getattr(self, "_popup_menu_active", False):
            return True
        return time.monotonic() < float(getattr(self, "_ignore_global_click_until", 0.0) or 0.0)

    def _global_rmb_show_menu_if_over_video(self) -> None:
        """VLC HWND swallows Tk Button-3 — pynput only signals; use Tk pointer for hit-test."""
        if getattr(self, "_cleaning_up", False):
            return
        if self.embed or not self.show_video_button_bar:
            return
        try:
            if not self.video_window.winfo_exists():
                return
        except Exception:
            return
        try:
            x = int(self.video_window.winfo_pointerx())
            y = int(self.video_window.winfo_pointery())
        except Exception:
            return
        if not self._pointer_on_video_surface(x, y):
            return
        if not self._screen_click_hits_player_window(x, y):
            return
        self.show_video_menu(x_root=x, y_root=y)

    def _show_open_full_app_overlay_if_over_video(self, x: int, y: int) -> None:
        """Show lightweight overlay on VLC's native HWND, where Tk Motion is swallowed."""
        if getattr(self, "_cleaning_up", False):
            return
        if getattr(self, "open_full_app_overlay_button", None) is None:
            return
        if not self._pointer_on_video_surface(int(x), int(y)):
            return
        if not self._screen_click_hits_player_window(int(x), int(y)):
            return
        self._show_open_full_app_overlay()

    def _pynput_queue_pump(self) -> None:
        """Drain pynput → main thread queue (Tk thread only)."""
        self._pynput_pump_job = None
        if getattr(self, "_pynput_bridge_dead", True) or getattr(self, "_cleaning_up", False):
            return
        try:
            if not self.video_window.winfo_exists():
                return
        except Exception:
            return
        try:
            for _ in range(48):
                try:
                    kind, x, y = self._pynput_queue.get_nowait()
                except queue.Empty:
                    break
                if kind == "click":
                    self._global_click_toggle_if_over_video(x, y)
                elif kind == "rmb":
                    self._global_rmb_show_menu_if_over_video()
                elif kind == "hover":
                    self._show_open_full_app_overlay_if_over_video(x, y)
                elif kind == "move":
                    self._check_mouse_position_main(x, y)
        except Exception as e:
            logging.debug("[pynput bridge] drain: %s", e)
        if getattr(self, "_pynput_bridge_dead", True):
            return
        try:
            if self.video_window.winfo_exists():
                self._pynput_pump_job = self.video_window.after(20, self._pynput_queue_pump)
        except Exception:
            self._pynput_pump_job = None

    def _on_global_click(self, x, y, button, pressed):
        from pynput.mouse import Button
        # Worker thread: queue only — no Tk / no .after().
        if not pressed:
            return
        if button == Button.left:
            kind = "click"
        elif button == Button.right:
            kind = "rmb"
        else:
            return
        if getattr(self, "_pynput_bridge_dead", True):
            return
        try:
            self._pynput_queue.put_nowait((kind, int(x), int(y)))
        except queue.Full:
            if kind == "rmb":
                try:
                    self._pynput_queue.get_nowait()
                    self._pynput_queue.put_nowait((kind, int(x), int(y)))
                except (queue.Empty, queue.Full):
                    pass

    def _on_global_mouse_move(self, x, y):
        # Worker thread: throttle heavily and queue only; VLC HWND eats Tk Motion.
        if getattr(self, "_pynput_bridge_dead", True) or getattr(self, "_cleaning_up", False):
            return
        if getattr(self, "open_full_app_overlay_button", None) is None:
            return
        now = time.perf_counter()
        if now - float(getattr(self, "_open_full_app_hover_throttle_ts", 0.0) or 0.0) < 0.12:
            return
        self._open_full_app_hover_throttle_ts = now
        try:
            self._pynput_queue.put_nowait(("hover", int(x), int(y)))
        except queue.Full:
            pass




    def resize_video_to_fullscreen(self):
        # Get correct screen dimensions using screeninfo
        screen_width, screen_height = 0, 0
        for monitor in get_monitors():
            screen_width = monitor.width
            screen_height = monitor.height
            break  # Assuming you want the primary monitor

        # Debug prints
        logging.info(f"Fullscreen window geometry: {screen_width}x{screen_height}")
        logging.info(f"Video label size: {self.video_label.winfo_width()}x{self.video_label.winfo_height()}")
        logging.info(f"Screen width: {screen_width}, Screen height: {screen_height}")
        
        # Set the video output to the resized label
        self._safe_set_hwnd(self.video_label)

                    
            
    # def resize_video_to_fullscreen(self):
        
                # Debug prints
        # logging.info(f"Fullscreen window geometry: {self.video_window.geometry()}")
        # logging.info(f"Video label size: {self.video_label.winfo_width()}x{self.video_label.winfo_height()}")
        # logging.info(f"Screen width: {self.video_window.winfo_screenwidth()}, Screen height: {self.video_window.winfo_screenheight()}")
        # Assuming self.video_label is where the video is being displayed
        # self.video_label.configure(width=self.video_window.winfo_screenwidth(), height=self.video_window.winfo_screenheight())
        # self.video_label.pack(fill=tk.BOTH, expand=True)

    def exit_fullscreen(self, event=None):
        # Stop the mouse listener when exiting fullscreen
        if self.listener:
            try:
                self.listener.stop()
            except Exception:
                pass
            self.listener = None

        self.is_fullscreen = False
        try:
            self.video_window.attributes("-fullscreen", False)
        except Exception:
            pass
        try:
            self.video_window.state("normal")
        except Exception:
            pass
        if self.previous_geometry:
            try:
                self.video_window.geometry(self.previous_geometry)
            except Exception:
                pass
        # Show controls again
        self.show_controls_frame()
        self.video_label.place(relx=0, rely=0, relwidth=1, relheight=1)
        if getattr(self, "_broken_playback_overlay_active", False):
            self._broken_playback_overlay.lift()
        logging.info("Exited fullscreen mode.")
        
        # Reassign video output back to the original window
        self._safe_set_hwnd(self.video_label)
        self._keep_player_window_topmost()



    # def toggle_fullscreen(self, event=None):
        # self.is_fullscreen = not self.is_fullscreen
        # if self.is_fullscreen:
            # self.previous_geometry = self.video_window.geometry()
            # self.video_window.attributes("-fullscreen", True)
            # self.video_label.pack(fill=tk.BOTH, expand=True)
            # self.video_window.bind("<Escape>", self.exit_fullscreen)
            # hidding toolbar
            # self.hide_controls_frame()
            # logging.info("Entered fullscreen mode.")  # Debug

            # Start the global mouse listener
            # if not self.listener:
                # self.listener = mouse.Listener(on_move=self.check_mouse_position)
                # self.listener.start()
        # else:
            # self.exit_fullscreen()

    # def exit_fullscreen(self, event=None):
        # self.is_fullscreen = False
        # self.video_window.attributes("-fullscreen", False)
        # self.video_window.geometry(self.previous_geometry)
        # showing toolbar
        # self.show_controls_frame()
        # self.video_label.pack(expand=True)
        # self.video_window.unbind("<Escape>")
        # logging.info("Exited fullscreen mode.")  # Debug

        # Stop the listener if it is running
        # if self.listener:
            # self.listener.stop()
            # self.listener = None

    def _check_mouse_position_main(self, x: int, y: int) -> None:
        """Fullscreen autohide toolbar; Tk-only — must run on main thread."""
        if not self.is_fullscreen:
            return
        if self.is_cursor_over_toolbar(x, y):
            self.show_controls_frame()
        else:
            self.hide_controls_frame()

    def check_mouse_position(self, x, y):
        # Worker thread: throttle + queue only — no Tk.
        if getattr(self, "_pynput_bridge_dead", True):
            return
        t = time.monotonic()
        if t - getattr(self, "_fullscreen_mousemove_throttle_ts", 0.0) < 0.04:
            return
        self._fullscreen_mousemove_throttle_ts = t
        try:
            self._pynput_queue.put_nowait(("move", int(x), int(y)))
        except queue.Full:
            pass

    # def check_mouse_position(self, event):
        # screen_width, screen_height = pyautogui.size()  # Get the screen size
        # mouse_x, mouse_y = pyautogui.position()  # Get the mouse position in absolute screen coordinates

        # logging.info(f"Screen size: width={screen_width}, height={screen_height}")  # Debug
        # logging.info(f"Mouse absolute position: x={mouse_x}, y={mouse_y}")  # Debug

        # if mouse_y >= screen_height - 50:  # Adjust the threshold as needed
            # self.show_controls_frame()
        # else:
            # self.hide_controls_frame()

    def show_controls_frame(self):
        controls = getattr(self, "controls_frame", None)
        if controls is None:
            return
        if not self.controls_frame_visible:
            controls.pack(side=tk.BOTTOM, fill=tk.X)
            self.controls_frame_visible = True
            logging.info("Showing controls frame.")  # Debug

    def hide_controls_frame(self):
        if self.embed:
            return  # Nikdy neschovávej controls_frame v preview!

        controls = getattr(self, "controls_frame", None)
        if controls is None:
            return
        if self.controls_frame_visible:
            controls.pack_forget()
            self.controls_frame_visible = False
            logging.info("Hiding controls frame.")  # Debug




    # def detect_encoding(self, file_path):
        # with open(file_path, 'rb') as f:
            # raw = f.read(4096)
        # result = chardet.detect(raw)
        # encoding = result['encoding']
        # logging.info(f"Detected encoding: {encoding}")
        # return encoding

    #maybe not needed anymore
    def convert_subtitle_to_utf8_no_bom(self, original_path, source_encoding="windows-1250"):
        print ("will convert utf-8")
        with open(original_path, "r", encoding=source_encoding, errors="replace") as src:
            content = src.read()
        temp = tempfile.NamedTemporaryFile(delete=False, suffix=".srt", mode="w", encoding="utf-8")
        temp.write(content)
        temp.close()
        logging.info(f"Subtitle converted to UTF-8 (no BOM): {temp.name}")
        return temp.name

 #maybe not needed anymore
    def convert_subtitle_preserved(self, original_path):
        with open(original_path, "r", encoding="windows-1250", errors="replace") as src:
            content = src.read()
        temp = tempfile.NamedTemporaryFile(delete=False, suffix=".srt", mode="w", encoding="windows-1250")
        temp.write(content)
        temp.close()
        logging.info(f"Subtitle copied in native encoding (windows-1250): {temp.name}")
        return temp.name
 #maybe not needed anymore
    def refresh_subtitles(self, restart_media=False):
        if not self.player:
            logging.info("Player not initialized.")
            return

        if self.subtitles_enabled:
            subtitle_path = os.path.splitext(self.video_path)[0] + ".srt"
            print (f"sub path: {subtitle_path}")
            if os.path.exists(subtitle_path):
                # Convert to UTF-8 without BOM
                converted_path = self.convert_subtitle_to_utf8_no_bom(subtitle_path, source_encoding="windows-1250")
                print (f"converted_path: {converted_path}")
                # Track for later cleanup
                if not hasattr(self, "temp_subtitles"):
                    self.temp_subtitles = []
                self.temp_subtitles.append(converted_path)

                if restart_media:
                    was_playing = self.playing
                    self.pause_video() if was_playing else setattr(self, "last_position", self.player.get_time())
                    if not self._ensure_player_ready_for_media():
                        return

                    media = self._create_media(self.video_path)
                    media.add_option(f"sub-file={converted_path}")

                    try:
                        self.player.set_media(media)
                    finally:
                        try:
                            media.release()
                        except Exception:
                            pass
                    self._mark_media_loaded()
                    self._safe_set_hwnd(self.video_label)
                    self.play_video()
                else:
                    logging.info("Subtitles converted and will apply on next play.")
            else:
                logging.info("Subtitle file not found.")
        else:
            logging.info("Disabling subtitles")
            self.player.video_set_spu(-1)


    def _sync_seek_ui(self, timestamp):
        """Immediately refresh seek-related widgets after a programmatic seek."""
        try:
            seconds = max(0.0, float(timestamp))
        except (TypeError, ValueError):
            return

        duration_ms = 0
        if self.player:
            try:
                duration_ms = int(self.player.get_length() or 0)
            except Exception:
                duration_ms = 0

        if duration_ms > 0 and hasattr(self, "slider_canvas") and self.slider_canvas and self.slider_canvas.winfo_exists():
            pct = min(100.0, max(0.0, (seconds * 1000.0 / duration_ms) * 100.0))
            self.render_slider(pct)

        if hasattr(self, "timer_label") and self.timer_label.winfo_exists():
            total_time = max(0, int(duration_ms / 1000))
            current_time = max(0, int(seconds))
            current_time_formatted = f"{current_time // 60:02}:{current_time % 60:02}"
            total_time_formatted = f"{total_time // 60:02}:{total_time % 60:02}"
            self.timer_label.configure(text=f"{current_time_formatted} / {total_time_formatted}".lower())

        if hasattr(self, "timeline_widget") and self.timeline_widget is not None:
            try:
                self.timeline_widget.set_current_time(seconds)
            except Exception as e:
                logging.info(f"[DEBUG] timeline_widget seek sync failed: {e}")

        if hasattr(self.parent, "timeline_window") and self.parent.timeline_window is not None:
            try:
                self.parent.timeline_window.set_current_time(seconds)
            except Exception as e:
                logging.info(f"[DEBUG] timeline_window seek sync failed: {e}")
                self.parent.timeline_window = None

    # only for timelinebar_plugin!
    def seek_to_time(self, timestamp):
        if self.player and not self._is_vlc_stop_in_flight():
            self._clear_bookmark_nav_anchor()
            self.player.set_time(int(timestamp * 1000))  # ms
            self.last_position = int(timestamp * 1000)
            self._sync_seek_ui(timestamp)
            logging.info(f"[VideoPlayer] Seek to {timestamp:.2f}s")


    def preview_or_play(self):
        if not self.video_path or not os.path.exists(self.video_path):
            logging.info("[DEBUG] preview_or_play skipped: no valid video_path")
            return
        
        if self.auto_play:
            self.play_video()
        else:
            self.display_first_frame()

    # Uvnitř třídy VideoPlayer v souboru video_operations.py


    # SOUBOR: video_operations.py

    def play_video(self):
        play_start = time.perf_counter()
        logging.info(f"[DEBUG] play_video: playing={self.playing}")
        if not self.video_path:
            return

        self._reconcile_window_mode_before_play()

        # 1. Lazy VLC init (same path as display_first_frame), retiring any wedged player.
        ensure_start = time.perf_counter()
        if not self._ensure_player_ready_for_media():
            return
        _log_vlc_timing("play_video ensure_vlc_player", ensure_start)

        self._media_end_handled_path = None
        self._saw_playing_since_media_load = False
        self._media_load_mono = time.monotonic()
        self._fast_poll_until = time.monotonic() + 3.0

        norm = self._normalized_media_path(self.video_path)

        # Resume from pause: do NOT call set_media again. Re-loading media on every
        # unpause breaks duration parsing on some formats (e.g. WMV) and can trigger
        # native VLC crashes (Windows access violation).
        if self.player and self._loaded_video_path == norm:
            try:
                st = self.player.get_state()
            except Exception:
                st = None
            if st == vlc.State.Paused:
                video_widget = getattr(self, "video_label", self.video_window)
                if not video_widget.winfo_exists():
                    return
                self._cancel_broken_decode_checks()
                self._safe_set_hwnd(video_widget)
                self._ensure_preview_muted()
                self.player.play()
                self._schedule_preview_mute_retries()
                self._schedule_embed_audio_retries()
                self._duration_retry_count = 0
                if self.current_speed != 1.0:
                    self.video_window.after(
                        300, lambda: self.player.set_rate(self.current_speed) if self.player else None
                    )
                self.playing = True
                self.show_hud()
                if self.show_video_button_bar and hasattr(self, "play_button"):
                    self.play_button.configure(
                        image=self.stop_button_icon if self.stop_button_icon else None,
                        text="" if self.stop_button_icon else "stop",
                    )
                self.update_time_slider()
                self.update_timer()
                logging.info("[DEBUG] play_video: resumed from VLC paused state (no set_media).")
                return

        self._cancel_broken_decode_checks()

        # 2. Vytvoření média a zbytek logiky (zůstává stejné)
        media_start = time.perf_counter()
        media = self._create_media(self.video_path)
        _log_vlc_timing("media_new", media_start)
        self._apply_preview_media_options(media)

        if self.last_position:
            start_time_seconds = self.last_position / 1000.0
            media.add_option(f"start-time={start_time_seconds}")

        if self.current_speed != 1.0:
            media.add_option(":audio-time-stretch")

        video_widget = getattr(self, "video_label", self.video_window)
        if not video_widget.winfo_exists():
            return

        set_media_start = time.perf_counter()
        try:
            self.player.set_media(media)
        finally:
            try:
                media.release()
            except Exception:
                pass
        _log_vlc_timing("player.set_media", set_media_start)
        self._mark_media_loaded()
        hwnd_start = time.perf_counter()
        self._safe_set_hwnd(video_widget)
        _log_vlc_timing("_safe_set_hwnd", hwnd_start)
        self._ensure_preview_muted()
        player_play_start = time.perf_counter()
        self.player.play()
        _log_vlc_timing("player.play call", player_play_start)
        self._schedule_preview_mute_retries()
        self._schedule_embed_audio_retries()
        self._duration_retry_count = 0

        if self.current_speed != 1.0:
            self.video_window.after(300, lambda: self.player.set_rate(self.current_speed) if self.player else None)

        self.playing = True
        self.show_hud()
        
        if self.show_video_button_bar and hasattr(self, "play_button"):
            self.play_button.configure(
                image=self.stop_button_icon if self.stop_button_icon else None,
                text="" if self.stop_button_icon else "stop"
            )
        self.update_time_slider()
        self.update_timer()
        self.update_loop_bar_display()
        self.video_window.after(250, self.update_loop_bar_display)
        self.video_window.after(900, self.update_loop_bar_display)
        self.video_window.after(150, self._refresh_bookmark_marker_views)
        self.video_window.after(700, self._refresh_bookmark_marker_views)

        self._schedule_decode_placeholder_checks()

        if self.subtitles_enabled:
            _spawn_daemon_thread(self._load_and_apply_subtitles, name="vlc-subtitles")

        _log_vlc_timing("play_video total immediate", play_start)





    def _load_and_apply_subtitles(self):
        """
        Vyhledá, zkonvertuje a aplikuje titulky na pozadí,
        aniž by blokovala přehrávání.
        """
        subtitle_path = os.path.splitext(self.video_path)[0] + ".srt"
        if not os.path.exists(subtitle_path):
            logging.info("[Subtitles] Soubor s titulky nenalezen.")
            return

        try:
            # Pomalá operace: konverze souboru
            converted_sub_path = self.convert_subtitle_to_utf8_no_bom(subtitle_path)
            logging.info(f"[Subtitles] Titulky připraveny: {converted_sub_path}")

            # Aplikace titulků na již běžící video
            # Musí být provedeno v hlavním vlákně přes `after`
            self.video_window.after(0, lambda: self.player.set_subtitle_file(converted_sub_path))
            
        except Exception as e:
            logging.info(f"[ERROR] Nepodařilo se načíst nebo aplikovat titulky: {e}")





    def stop_video(self):
        logging.info("[DEBUG][stop_video] called. Current playing: %s", self.playing)
        if hasattr(self, "player") and self.player is not None:
            try:
                self.stop_video_async(detach_hwnd=True)
                logging.info("[DEBUG][stop_video] async stop scheduled, playing set to False.")
            except Exception as e:
                logging.info("[DEBUG][stop_video] Exception: %s", e)
        else:
            logging.info("[DEBUG][stop_video] No player instance.")

  



    def pause_video(self):
        logging.info(f"[DEBUG] Click: pause video.  self.playing :{self.playing} ")
        if self._is_vlc_stop_in_flight() or not self.player:
            return
        logging.info(f"[DEBUG] self.player: {self.player}")
        logging.info(f"[DEBUG] self.player.get_state(): {self.player.get_state() if self.player else 'no player'}")
        if self.playing:
            self.last_position = self.player.get_time()  # Save the last played position
            logging.info(f"Saving last position: {self.last_position} ms")  # Debugging
            self.player.pause()
            self.show_hud()
            
            logging.info("[DEBUG] Called self.player.pause()!")
            self.playing = False
            if hasattr(self, "play_button"):
                self.play_button.configure(image=self.play_button_icon if self.play_button_icon else None, text="" if self.play_button_icon else "play")
            logging.info("Pausing video.")  # Debug
        else:
            logging.info("[DEBUG] pause_video called, but self.playing is False.")


        
    
    # def pause_video(self):
        # if self.playing:
            # self.last_position = self.player.get_time()  # Save the last played position
            # logging.info(f"Saving last position: {self.last_position} ms")  # Debugging
            # self.player.pause()
            # self.playing = False
            # self.play_button.config(image=self.play_button_icon if self.play_button_icon else tk.PhotoImage(), text="" if self.play_button_icon else "Play")
            # logging.info("Pausing video.")  # Debug


    # def stop_video(self):
        # if self.playing:
            # self.last_position = self.player.get_time()  # Save the last played position
            # self.player.stop()
            # self.playing = False



    # def stop_video(self):
        # self.playing = False
        # self.player.stop()
        # logging.info("Stopped video.")  # Debug

    def rewind_to_start(self):
        self.player.set_time(0)
        logging.info("Rewind to start.")  # Debug

    def rewind_to_end(self):
        length = self.player.get_length()
        self.player.set_time(length - 1000)
        logging.info("Rewind to end.")  # Debug




    def _finish_safe_switch_video(self, path, name, was_loop_active: bool) -> None:
        """Deferred timeline/bookmark sync after VLC has loaded the new file."""
        self._media_switch_in_progress = False
        if getattr(self, "_cleaning_up", False):
            return
        if self.timeline_widget:
            try:
                self.timeline_widget.reload_all_markers_and_redraw(path)
            except Exception as e:
                logging.info("[safe_switch] timeline reload: %s", e)
        self._refresh_loop_state_after_video_switch(keep_enabled=was_loop_active)
        self._schedule_decode_placeholder_checks()
        ctrl = self.controller
        if ctrl and hasattr(ctrl, "refresh_bookmark_manager_if_open"):
            try:
                ctrl.refresh_bookmark_manager_if_open(path)
            except Exception as e:
                logging.info("[safe_switch] bookmark manager refresh: %s", e)
        # Restart end/position polling after the switch flag clears (never sync-nested).
        if self.playing:
            try:
                self._slider_poll_after_id = self.video_window.after(100, self.update_time_slider)
            except Exception:
                self._slider_poll_after_id = None
            self.update_timer()

    def safe_switch_video(self, path, name):
        """
        Switch to another file on the existing player (no window teardown).

        Stops and releases the previous VLC media before loading the next one —
        ``set_media`` on a still-playing instance often crashes on Windows.
        """
        logging.info("[DEBUG] Switching media to: %s", name)

        if not path or not os.path.isfile(path):
            logging.info("[safe_switch] skipped — path missing: %s", path)
            return
        if not self._ensure_vlc_player():
            logging.info("[ERROR] Player or instance not initialized. Cannot switch video.")
            return

        ctrl = self.controller
        bm = getattr(ctrl, "bookmark_manager", None) if ctrl else None
        if ctrl is not None:
            ctrl._video_player_switching = True
        if bm is not None:
            bm.set_playback_polling_suspended(True)

        was_loop_active = bool(getattr(self, "loop_active", False))
        self._media_switch_in_progress = True
        self._media_end_handled_path = None
        self._saw_playing_since_media_load = False
        self._media_load_mono = time.monotonic()
        self._fast_poll_until = time.monotonic() + 3.0
        try:
            self._cancel_broken_decode_checks()
            self._hide_broken_playback_overlay()
            self.playing = False
            # Playlist/short-clip switches run on the UI thread — never busy-wait here.
            self._release_current_media(detach_hwnd=True, wait_stop=False)

            self.video_path = path
            self.video_name = name
            self.last_position = 0
            self._clear_bookmark_nav_anchor()
            self.bookmark_file = self._get_sidecar_bookmark_path(path)
            self.load_bookmarks()
            try:
                self.video_window.title((name or "").lower())
            except Exception:
                pass

            new_media = self._create_media(path)
            if not self._ensure_player_ready_for_media():
                try:
                    new_media.release()
                except Exception:
                    pass
                logging.info("[safe_switch] failed to acquire ready VLC player.")
                return
            try:
                self.player.set_media(new_media)
            finally:
                try:
                    new_media.release()
                except Exception:
                    pass
            self._mark_media_loaded()
            if hasattr(self, "video_label") and self.video_label.winfo_exists():
                self._safe_set_hwnd(self.video_label)

            self.player.play()
            self.playing = True
            self.show_hud()
            self._schedule_preview_mute_retries()
            self._schedule_embed_audio_retries()
            # Catch Playing quickly on ~1s clips (between 50ms polls).
            try:
                self.video_window.after(40, self._note_playback_started_if_active)
                self.video_window.after(120, self._note_playback_started_if_active)
            except Exception:
                pass

            if not self.embed and self.show_video_button_bar:
                self._slider_percent = 0.0
                self.render_slider(0.0)
                self.timer_label.configure(text="00:00 / 00:00".lower())
                self.play_button.configure(
                    image=self.stop_button_icon if self.stop_button_icon else None,
                    text="" if self.stop_button_icon else "stop",
                )

            if self.timeline_widget:
                self.timeline_widget.clear_selection()
                try:
                    self.video_window.after(
                        100,
                        lambda p=path, wla=was_loop_active: self._finish_safe_switch_video(p, name, wla),
                    )
                except Exception:
                    self._finish_safe_switch_video(path, name, was_loop_active)
            else:
                self._refresh_loop_state_after_video_switch(keep_enabled=was_loop_active)
                self._schedule_decode_placeholder_checks()
                self._media_switch_in_progress = False
                try:
                    self._slider_poll_after_id = self.video_window.after(100, self.update_time_slider)
                except Exception:
                    self._slider_poll_after_id = None
                self.update_timer()

            pm = self._get_playlist_manager()
            if pm and pm.playlist:
                idx = self._playlist_index_for_path(path)
                if idx is not None:
                    pm.current_playing_index = idx
                    pm.update_playlist_selection()
                else:
                    logging.info("[Playlist Sync] Video %s není v aktuálním playlistu.", name)
        except Exception as e:
            logging.exception("[safe_switch] media switch failed: %s", e)
            self._media_switch_in_progress = False
        finally:
            if bm is not None:
                bm.set_playback_polling_suspended(False)
            if ctrl is not None:
                ctrl._video_player_switching = False

    def safe_switch_videoOld(self, path, name):
        """
        Přepne na nové video BEZ nutnosti ničit a znovu vytvářet přehrávač.
        Toto je stabilní a doporučovaná metoda.
        """
        logging.info(f"[DEBUG] Switching media to: {name}")

        if not self.player or not self.instance:
            logging.info("[ERROR] Player or instance not initialized. Cannot switch video.")
            return

        # 1. Aktualizujeme interní cesty a jméno
        self.video_path = path
        self.video_name = name
        self.last_position = 0
        self.video_window.title((name or "").lower())

        # 2. Vytvoříme NOVÉ MÉDIUM, ale POUŽIJEME STÁVAJÍCÍ PŘEHRÁVAČ.
        new_media = self._create_media(self.video_path)
        self.player.set_media(new_media)

        # 3. Spustíme přehrávání nového média
        self.player.play()
        self.playing = True

        # 4. Resetujeme UI (časovač a slider)
        if not self.embed and self.show_video_button_bar:
            self._slider_percent = 0.0
            self.render_slider(0.0)
            self.timer_label.configure(text="00:00 / 00:00".lower())
            self.play_button.configure(
                image=self.stop_button_icon if self.stop_button_icon else None,
                text="" if self.stop_button_icon else "stop"
            )
        
        # 5. Aktualizujeme timeline pro nové video
        was_loop_active = bool(getattr(self, "loop_active", False))
        if self.timeline_widget:
            self.timeline_widget.reload_all_markers_and_redraw(path)
        self._refresh_loop_state_after_video_switch(keep_enabled=was_loop_active)






    def _get_playlist_manager(self):
        """Prefer the player-bound manager; fall back to the controller's instance."""
        pm = getattr(self, "playlist_manager", None)
        if pm is None and getattr(self, "controller", None) is not None:
            pm = getattr(self.controller, "playlist_manager", None)
            if pm is not None:
                self.playlist_manager = pm
        return pm

    @staticmethod
    def _norm_media_path(path: str) -> str:
        try:
            return os.path.normcase(os.path.normpath(path))
        except Exception:
            return path or ""

    def _playlist_index_for_path(self, path: str | None) -> int | None:
        pm = self._get_playlist_manager()
        if not pm or not pm.playlist or not path:
            return None
        try:
            return pm.playlist.index(path)
        except ValueError:
            pass
        norm = self._norm_media_path(path)
        for i, item in enumerate(pm.playlist):
            if self._norm_media_path(item) == norm:
                return i
        return None

    def _playlist_index_for_current(self) -> int | None:
        return self._playlist_index_for_path(getattr(self, "video_path", None))

    def _note_playback_started_if_active(self) -> None:
        """Mark that the current media actually started (needed for short-clip end detection)."""
        if getattr(self, "_cleaning_up", False) or self._is_vlc_stop_in_flight() or not self.player:
            return
        try:
            st = self.player.get_state()
        except Exception:
            return
        if st in (vlc.State.Playing, vlc.State.Paused, vlc.State.Buffering):
            self._saw_playing_since_media_load = True
            return
        try:
            if int(self.player.get_time()) > 50:
                self._saw_playing_since_media_load = True
        except Exception:
            pass

    def _playback_has_ended(self) -> bool:
        """
        True when the *current* media has naturally finished.

        Stale ``Ended`` from the previous file is ignored until this media has
        been observed in Playing/Buffering (or made measurable progress).
        """
        if not self.player or self._is_vlc_stop_in_flight():
            return False
        try:
            st = self.player.get_state()
        except Exception:
            return False

        if st in (vlc.State.Playing, vlc.State.Paused, vlc.State.Buffering):
            self._saw_playing_since_media_load = True
            return False

        # Progress fallback for ultra-short clips that finish between polls.
        try:
            t_ms = int(self.player.get_time())
        except Exception:
            t_ms = -1
        if t_ms > 50:
            self._saw_playing_since_media_load = True

        if st != vlc.State.Ended:
            return False

        # Never treat a leftover Ended as finished until THIS media actually ran.
        # Length/elapsed fallbacks caused cascade advances + freezes on ~1s clips.
        return bool(getattr(self, "_saw_playing_since_media_load", False))

    def _mark_playback_stopped_at_end(self) -> None:
        """UI + state after natural end when we are not advancing."""
        self.playing = False
        if hasattr(self, "play_button") and self.show_video_button_bar:
            try:
                self.play_button.configure(
                    image=self.play_button_icon if self.play_button_icon else None,
                    text="" if self.play_button_icon else "play",
                )
            except Exception:
                pass

    def _advance_playlist_to_index(self, next_idx: int) -> None:
        """Deferred playlist advance — must not run nested inside VLC poll callbacks."""
        if getattr(self, "_cleaning_up", False):
            return
        pm = self._get_playlist_manager()
        if not pm or not pm.playlist:
            self._playlist_advance_in_progress = False
            self._mark_playback_stopped_at_end()
            return
        if not (0 <= next_idx < len(pm.playlist)):
            self._playlist_advance_in_progress = False
            self._mark_playback_stopped_at_end()
            return
        next_path = pm.playlist[next_idx]
        logging.info(
            "[Playlist] Advancing to %s (%d/%d)",
            os.path.basename(next_path),
            next_idx + 1,
            len(pm.playlist),
        )
        try:
            pm.current_playing_index = next_idx
            self.safe_switch_video(next_path, os.path.basename(next_path))
            pm.update_playlist_selection()
        finally:
            self._playlist_advance_in_progress = False

    def _maybe_handle_media_ended(self) -> bool:
        """
        On natural media end: schedule playlist advance, or stop.

        Returns True when the end was handled (caller should not keep treating
        this tick as active playback).
        """
        if self.embed or getattr(self, "_cleaning_up", False):
            return False
        if getattr(self, "_media_switch_in_progress", False):
            return False
        if getattr(self, "_playlist_advance_in_progress", False):
            return False
        if self.is_repeating or getattr(self, "loop_active", False):
            return False
        if not self._playback_has_ended():
            return False

        path = getattr(self, "video_path", None)
        if path and getattr(self, "_media_end_handled_path", None) == path:
            return True
        self._media_end_handled_path = path

        pm = self._get_playlist_manager()
        idx = self._playlist_index_for_current() if pm else None
        if pm and idx is not None:
            next_idx = idx + 1
            if next_idx < len(pm.playlist):
                logging.info(
                    "[Playlist] End reached — scheduling advance %s -> #%d",
                    os.path.basename(path or ""),
                    next_idx + 1,
                )
                # Leave the VLC poll stack before stop/set_media (avoids UI freeze).
                self._playlist_advance_in_progress = True
                self.playing = False
                try:
                    self.video_window.after(50, lambda i=next_idx: self._advance_playlist_to_index(i))
                except Exception:
                    self._playlist_advance_in_progress = False
                    self._advance_playlist_to_index(next_idx)
                return True

            logging.info("[Playlist] End of playlist reached — stopping.")
            pm.current_playing_index = idx
            pm.update_playlist_selection()

        self._mark_playback_stopped_at_end()
        return True

    def skip_next(self, event=None):
        pm = self._get_playlist_manager()
        idx = self._playlist_index_for_current() if pm else None
        if pm and pm.playlist and idx is not None:
            pm.current_playing_index = (idx + 1) % len(pm.playlist)
            path = pm.playlist[pm.current_playing_index]
            name = os.path.basename(path)
            self.safe_switch_video(path, name)
            pm.update_playlist_selection()
            return

        current_index = self.controller.current_video_index
        video_files = self.controller.video_files
        if not video_files:
            return
        next_index = (current_index + 1) % len(video_files)
        self.controller.current_video_index = next_index
        path = video_files[next_index]['path']
        name = video_files[next_index]['name']
        self.safe_switch_video(path, name)

    def skip_back(self, event=None):
        pm = self._get_playlist_manager()
        idx = self._playlist_index_for_current() if pm else None
        if pm and pm.playlist and idx is not None:
            pm.current_playing_index = (idx - 1) % len(pm.playlist)
            path = pm.playlist[pm.current_playing_index]
            name = os.path.basename(path)
            self.safe_switch_video(path, name)
            pm.update_playlist_selection()
            return

        current_index = self.controller.current_video_index
        video_files = self.controller.video_files
        if not video_files:
            return
        previous_index = (current_index - 1) % len(video_files)
        self.controller.current_video_index = previous_index
        path = video_files[previous_index]['path']
        name = video_files[previous_index]['name']
        self.safe_switch_video(path, name)

    def skip_next_in_playlist(self):
        pm = self._get_playlist_manager()
        if pm and pm.playlist:
            idx = self._playlist_index_for_current()
            if idx is None:
                idx = pm.current_playing_index
            pm.current_playing_index = (idx + 1) % len(pm.playlist)
            next_video = pm.playlist[pm.current_playing_index]
            self.safe_switch_video(next_video, os.path.basename(next_video))
            pm.update_playlist_selection()

    def skip_previous_in_playlist(self):
        pm = self._get_playlist_manager()
        if pm and pm.playlist:
            idx = self._playlist_index_for_current()
            if idx is None:
                idx = pm.current_playing_index
            pm.current_playing_index = (idx - 1) % len(pm.playlist)
            previous_video = pm.playlist[pm.current_playing_index]
            self.safe_switch_video(previous_video, os.path.basename(previous_video))
            pm.update_playlist_selection()


    # def skip_next(self):
        # current_index = self.controller.current_video_index
        # video_files = self.controller.video_files
        # if video_files:
            # next_index = (current_index + 1) % len(video_files)
            # self.controller.current_video_index = next_index
            # next_video = video_files[next_index]
            # self.controller.open_video_player(next_video['path'], next_video['name'])
            # logging.info(f"Skipped to next video: {next_video['path']}")  # Debug

    # def skip_back(self):
        # current_index = self.controller.current_video_index
        # video_files = self.controller.video_files
        # if video_files:
            # previous_index = (current_index - 1) % len(video_files)
            # self.controller.current_video_index = previous_index
            # previous_video = video_files[previous_index]
            # self.controller.open_video_player(previous_video['path'], previous_video['name'])
            # logging.info(f"Skipped back to previous video: {previous_video['path']}")  # Debug


    # Uvnitř třídy VideoPlayer

    def _release_current_media(self, *, detach_hwnd: bool = True, wait_stop: bool = True) -> None:
        """Stop VLC and release the current Media without destroying the player window."""
        player = getattr(self, "player", None)
        if not player:
            return
        self._shutdown_vlc_player(player, detach_hwnd=detach_hwnd, wait_stop=wait_stop)

    def _shutdown_vlc_player(self, player, *, detach_hwnd: bool = True, wait_stop: bool = True) -> None:
        """
        Detach Win32 HWND, stop, and release Media. Safe order for Windows (avoids AV on close).
        Does not call player.release() — caller does that after the Tk window is gone, except
        when stop times out and the wedged MediaPlayer must be retired to prevent deadlocks.

        ``wait_stop=False`` skips the blocking sleep loop (playlist auto-advance / already-Ended).
        """
        logging.info("[Cleanup][VLC] shutdown start detach_hwnd=%s wait_stop=%s player=%r", detach_hwnd, wait_stop, player)
        timeout_s = 1.5 if wait_stop else 0.8

        if player is getattr(self, "player", None):
            stop_state = self._begin_async_stop(detach_hwnd=detach_hwnd)
            if stop_state is None:
                self._vlc_stop_timed_out = False
                logging.info("[Cleanup][VLC] shutdown done")
                return

            remaining = max(0.05, timeout_s - (time.monotonic() - stop_state.started_mono))
            stop_ok = stop_state.done.wait(timeout=remaining)
            if stop_ok:
                if self._vlc_async_stop is stop_state:
                    self._vlc_async_stop = None
                self._vlc_stop_timed_out = False
                logging.info("[Cleanup][VLC] after player.stop() ok=True wait_stop=%s", wait_stop)
                if wait_stop and self.player is not None:
                    try:
                        t0 = time.time()
                        while (time.time() - t0) < 0.5:
                            if not self.player.is_playing():
                                break
                            time.sleep(0.02)
                    except Exception as e:
                        logging.info("[Cleanup][VLC] post-stop is_playing() check failed: %s", e)
            else:
                logging.error(
                    "[Cleanup][VLC] player.stop() timed out after %.1fs — retiring wedged MediaPlayer so UI never deadlocks",
                    timeout_s,
                )
                self._retire_wedged_player(recreate=False)
                # Set after _retire_wedged_player so diagnostics/callers see the timeout.
                self._vlc_stop_timed_out = True
            logging.info("[Cleanup][VLC] shutdown done")
            return

        # Defensive path when caller passes an explicit player instance other than self.player.
        if detach_hwnd:
            try:
                embed_vlc_window(player, 0)
            except Exception as e:
                logging.info("[Cleanup][VLC] detach embed window failed: %s", e)
        state = _VlcAsyncStop(player)
        state.start()
        if state.done.wait(timeout=timeout_s):
            self._vlc_stop_timed_out = False
        else:
            logging.error(
                "[Cleanup][VLC] external player.stop() timed out after %.1fs — retiring",
                timeout_s,
            )
            state.retire()
            self._vlc_stop_timed_out = True
        self._loaded_video_path = None
        logging.info("[Cleanup][VLC] shutdown done")

    def release_held_media(self):
        """
        Stop playback and release the VLC Media object so Windows can close the file.
        python-vlc often keeps the file locked until Media.release(), not only player.release().
        """
        if not getattr(self, "player", None):
            return
        self._release_current_media(detach_hwnd=True)

    def _defer_destroy_video_window(
        self,
        video_window,
        teardown_done: threading.Event | None,
    ) -> None:
        """
        Destroy ``video_window`` only after background libVLC ``stop()``/``release()`` finishes.

        Why: On Windows, ``player.set_hwnd(0)`` does not detach an active D3D11/DXVA2 video
        output until ``libvlc_media_player_stop()`` completes. Destroying the parent Tk HWND
        immediately while background VLC teardown is still running causes a native access
        violation (0xC0000005) inside ``libvlc_media_player_stop``.
        """
        if video_window is None:
            return

        def _destroy_now(elapsed_s: float | None = None) -> None:
            try:
                if video_window.winfo_exists():
                    video_window.destroy()
                    if elapsed_s is None:
                        logging.info("[Cleanup] Okno přehrávače zničeno.")
                    else:
                        logging.info(
                            "[Cleanup] Okno přehrávače zničeno (deferred %.3fs).",
                            elapsed_s,
                        )
            except Exception as e:
                logging.info("[Cleanup] Okno destroy: %s", e)

        if teardown_done is None or teardown_done.is_set():
            _destroy_now()
            return

        scheduler = (
            self.controller
            if (self.controller is not None and hasattr(self.controller, "after"))
            else video_window
        )
        started = time.monotonic()
        max_wait_s = 15.0

        def _poll() -> None:
            elapsed = time.monotonic() - started
            if teardown_done.is_set():
                _destroy_now(elapsed_s=elapsed)
                return
            if elapsed >= max_wait_s:
                logging.warning(
                    "[Cleanup] VLC teardown still running after %.1fs — leaving hidden player window undestroyed to avoid HWND AV crash.",
                    elapsed,
                )
                return
            delay_ms = 50 if elapsed < 3.0 else 250
            try:
                scheduler.after(delay_ms, _poll)
            except tk.TclError:
                pass
            except Exception as e:
                logging.debug("[Cleanup] deferred destroy poll failed: %s", e)

        try:
            scheduler.after(50, _poll)
        except tk.TclError:
            pass
        except Exception as e:
            logging.debug("[Cleanup] deferred destroy schedule failed: %s", e)

    def cleanup(self):
        """
        Zastaví všechny běžící procesy a uvolní všechny systémové zdroje.
        Tato metoda je navržena tak, aby byla odolná proti chybám.
        """
        if getattr(self, "_cleanup_done", False):
            return
        self._cleanup_done = True
        self._cleaning_up = True
        self._pynput_bridge_dead = True
        self.playing = False
        self.is_repeating = False
        self._cached_player_owner_hwnd = None
        logging.info("[Cleanup] Spouštím úklid pro video přehrávač...")

        try:
            self._cancel_all_scheduled_callbacks()
            self._hide_broken_playback_overlay()
            self.hide_slider_hover_time_popup()
        except Exception as e:
            logging.debug("[Cleanup] UI cancel: %s", e)

        self._drain_pynput_queue()
        for attr in ("listener", "global_listener"):
            lst = getattr(self, attr, None)
            setattr(self, attr, None)
            if lst is not None:
                try:
                    lst.stop()
                    logging.info("[Cleanup] Listener myši zastaven (%s).", attr)
                except Exception as e:
                    logging.info("[Cleanup] Listener stop (%s): %s", attr, e)

        video_window = getattr(self, "video_window", None)
        # Hide the window immediately so close feels instant, but keep its Win32 HWND
        # alive until background libVLC stop/release finishes (avoids 0xC0000005 in D3D11).
        if video_window is not None:
            try:
                if video_window.winfo_exists():
                    if not getattr(self, "embed", False) and hasattr(video_window, "withdraw"):
                        try:
                            video_window.attributes("-topmost", False)
                        except Exception:
                            pass
                        try:
                            video_window.protocol("WM_DELETE_WINDOW", lambda: None)
                        except Exception:
                            pass
                        video_window.withdraw()
                    elif hasattr(video_window, "pack_forget"):
                        video_window.pack_forget()
            except Exception as e:
                logging.info("[Cleanup] Okno hide: %s", e)

        player = getattr(self, "player", None)
        instance = getattr(self, "instance", None)
        in_flight = getattr(self, "_vlc_async_stop", None)
        self._vlc_async_stop = None
        teardown_done: threading.Event | None = None
        # Close must never block on libvlc stop/release (D3D11 + timeline get_time deadlock).
        # If an async stop is already running, retire it rather than calling set_hwnd(0) or
        # starting a second release chain on the same player.
        if in_flight is not None and not in_flight.done.is_set():
            logging.info("[Cleanup] Retiring in-flight async VLC stop for player + instance.")
            self._loaded_video_path = None
            teardown_done = in_flight.retire(release_instance=instance)
            self.player = None
            self.instance = None
        elif player is not None:
            try:
                logging.info("[Cleanup] Před VLC async teardown (detach HWND, then background stop/release).")
                try:
                    embed_vlc_window(player, 0)
                    logging.info("[Cleanup][VLC] after detach embed window")
                except Exception as e:
                    logging.info("[Cleanup][VLC] detach embed window failed: %s", e)
                self._loaded_video_path = None
                teardown_done = _vlc_release_chain_in_background(player, instance)
                logging.info("[Cleanup] VLC teardown scheduled on background thread.")
            except Exception as e:
                logging.debug("[Cleanup] vlc async teardown: %s", e)
            self.player = None
            self.instance = None
        elif instance is not None:
            def _orphan_instance(inst=instance):
                try:
                    inst.release()
                except Exception:
                    pass
            _spawn_daemon_thread(_orphan_instance, name="vlc-orphan-instance")
            self.instance = None

        self.video_window = None
        self._defer_destroy_video_window(video_window, teardown_done)

        self._vlc_stop_timed_out = False
        self._drain_pynput_queue()

    def close_video_player(self):
        """Nyní pouze volá robustní cleanup metodu."""
        controller = self.controller
        self.cleanup()
        if controller:
            def _after_player_closed():
                if getattr(controller, "_video_player_switching", False):
                    return
                if controller.current_video_window is not self:
                    return
                controller.current_video_window = None
                controller.active_player = None
                controller._preview_blocked = False
                if hasattr(controller, "refresh_bookmark_manager_if_open"):
                    controller.refresh_bookmark_manager_if_open()
                controller.after(150, controller._focus_back_after_dialog)

            controller.after(0, _after_player_closed)



    def _timeline_drag(self, event):
        """Map pointer X to playhead percentage using slider canvas width."""
        canvas = getattr(self, "slider_canvas", None)
        if canvas is None or not canvas.winfo_exists():
            return
        try:
            w = canvas.winfo_width()
        except tk.TclError:
            return
        if w <= 1:
            return
        x = event.x if getattr(event, "widget", None) is canvas else (event.x_root - canvas.winfo_rootx())
        h = canvas.winfo_height()
        thumb_r = max(3, (h - 6) // 2)
        left_pad = thumb_r + 1
        right_pad = max(left_pad + 1, w - thumb_r - 1)
        x = max(left_pad, min(x, right_pad))
        usable = max(1, right_pad - left_pad)
        val = ((x - left_pad) / float(usable)) * 100.0
        self.seek_video(val)
        self.render_slider(val)
        self.update_slider_hover_time_popup(event)

    def show_slider_thumb(self, event=None):
        self._slider_thumb_visible = True
        self.render_slider(getattr(self, "_slider_percent", 0.0))
        self.update_slider_hover_time_popup(event)

    def hide_slider_thumb(self, event=None):
        self._slider_thumb_visible = False
        self.render_slider(getattr(self, "_slider_percent", 0.0))
        if not self._pointer_inside_slider_zone():
            self.hide_slider_hover_time_popup()

    def _format_seconds_to_timestamp(self, total_seconds):
        seconds = max(0, int(round(float(total_seconds))))
        h, rem = divmod(seconds, 3600)
        m, s = divmod(rem, 60)
        if h > 0:
            return f"{h:02}:{m:02}:{s:02}"
        return f"{m:02}:{s:02}"

    def _estimate_slider_hover_seconds(self, event):
        canvas = getattr(self, "slider_canvas", None)
        if canvas is None or not canvas.winfo_exists():
            return None
        try:
            w = canvas.winfo_width()
            h = canvas.winfo_height()
            local_x = event.x if getattr(event, "widget", None) is canvas else (event.x_root - canvas.winfo_rootx())
        except Exception:
            return None
        if w <= 1:
            return None

        thumb_r = max(3, (h - 6) // 2)
        left_pad = thumb_r + 1
        right_pad = max(left_pad + 1, w - thumb_r - 1)
        x = max(left_pad, min(local_x, right_pad))
        usable = max(1, right_pad - left_pad)
        pct = ((x - left_pad) / float(usable)) * 100.0

        duration_ms = 0
        if getattr(self, "player", None):
            try:
                duration_ms = int(self.player.get_length() or 0)
            except Exception:
                duration_ms = 0
        if duration_ms <= 0:
            return None
        return (pct / 100.0) * (duration_ms / 1000.0)

    def update_slider_hover_time_popup(self, event=None):
        if event is None:
            return

        local_x = self._slider_canvas_local_x(event)
        hovered_bookmark = self._bookmark_at_slider_x(local_x) if local_x is not None else None

        if hovered_bookmark:
            text = hovered_bookmark["name"]
            fg = hovered_bookmark["color"]
        else:
            seconds = self._estimate_slider_hover_seconds(event)
            if seconds is None:
                self.hide_slider_hover_time_popup()
                return
            text = self._format_seconds_to_timestamp(seconds)
            fg = "#d0d0d0"

        if not self.slider_hover_popup or not self.slider_hover_popup.winfo_exists():
            self.slider_hover_popup = tk.Toplevel(self.video_window)
            self.slider_hover_popup.wm_overrideredirect(True)
            try:
                self.slider_hover_popup.attributes("-topmost", True)
            except Exception:
                pass
            self.slider_hover_popup.configure(
                bg="#2b2b2b",
                highlightbackground="#777777",
                highlightthickness=1,
            )
            self.slider_hover_label = tk.Label(
                self.slider_hover_popup,
                text=text,
                justify=tk.LEFT,
                anchor="w",
                bg="#2b2b2b",
                fg=fg,
                relief="solid",
                borderwidth=1,
                font=("Segoe UI", 9),
                padx=10,
                pady=6,
            )
            self.slider_hover_label.pack()
        else:
            if self.slider_hover_label and self.slider_hover_label.winfo_exists():
                self.slider_hover_label.configure(text=text, fg=fg)

        self._position_slider_hover_popup(event)

    def _position_slider_hover_popup(self, event):
        """Place hover popup above the seek bar so bookmark ticks stay visible."""
        popup = getattr(self, "slider_hover_popup", None)
        if not popup or not popup.winfo_exists() or event is None:
            return
        gap = 10  # px between popup bottom edge and slider top
        try:
            popup.update_idletasks()
            popup_h = max(popup.winfo_reqheight(), popup.winfo_height())
            popup_w = max(popup.winfo_reqwidth(), popup.winfo_width())
            popup_x = int(event.x_root + 10)

            canvas = getattr(self, "slider_canvas", None)
            if canvas is not None and canvas.winfo_exists():
                anchor_top = canvas.winfo_rooty()
            else:
                anchor_top = int(event.y_root)

            popup_y = int(anchor_top - popup_h - gap)

            # Keep popup inside the player window horizontally.
            host = getattr(self, "video_window", None)
            if host is not None and host.winfo_exists():
                left = host.winfo_rootx() + 4
                right = host.winfo_rootx() + host.winfo_width() - popup_w - 4
                popup_x = max(left, min(popup_x, right))

            popup.geometry(f"+{popup_x}+{popup_y}")
            popup.lift()
        except Exception:
            pass

    def _pointer_inside_slider_zone(self):
        try:
            px, py = self.video_window.winfo_pointerxy()
            canvas = getattr(self, "slider_canvas", None)
            if canvas is None or not canvas.winfo_exists():
                return False
            x0 = canvas.winfo_rootx()
            y0 = canvas.winfo_rooty()
            x1 = x0 + canvas.winfo_width()
            y1 = y0 + canvas.winfo_height()
        except Exception:
            return False
        return x0 <= px <= x1 and y0 <= py <= y1

    def hide_slider_hover_time_popup(self):
        popup = getattr(self, "slider_hover_popup", None)
        if popup and popup.winfo_exists():
            try:
                popup.destroy()
            except Exception:
                pass
        self.slider_hover_popup = None
        self.slider_hover_label = None

    def _handle_player_motion_for_slider_popup(self, event=None):
        try:
            px = int(self.video_window.winfo_pointerx())
            py = int(self.video_window.winfo_pointery())
        except Exception:
            px = py = -1
        if self._pointer_on_video_surface(px, py) or self.is_cursor_over_toolbar(px, py):
            self._show_open_full_app_overlay(event)

        if getattr(self, "slider_hover_popup", None) and not self._pointer_inside_slider_zone():
            self.hide_slider_hover_time_popup()

    def render_slider(self, percentage=0.0):
        """Render custom seek bar on canvas."""
        canvas = getattr(self, "slider_canvas", None)
        if canvas is None or not canvas.winfo_exists():
            return
        w = canvas.winfo_width()
        h = canvas.winfo_height()
        if w <= 1 or h <= 1:
            return
        pct = max(0.0, min(float(percentage), 100.0))
        self._slider_percent = pct
        cy = h // 2
        track_w = 4
        thumb_r = max(3, (h - 6) // 2)
        left_pad = thumb_r + 1
        right_pad = max(left_pad + 1, w - thumb_r - 1)
        usable = max(1, right_pad - left_pad)
        cx = int(left_pad + (pct / 100.0) * usable)

        canvas.delete("slider_bg")
        canvas.delete("slider_progress")
        canvas.delete("slider_thumb")

        canvas.create_line(left_pad, cy, right_pad, cy, fill=self.slider_track_color, width=track_w, tags="slider_bg")
        canvas.create_line(left_pad, cy, cx, cy, fill=self.slider_progress_color, width=track_w, tags="slider_progress")
        canvas.create_oval(
            cx - thumb_r,
            cy - thumb_r,
            cx + thumb_r,
            cy + thumb_r,
            fill=self.slider_thumb_color,
            outline="",
            tags="slider_thumb",
        )
        canvas.itemconfigure("slider_thumb", state="normal" if self._slider_thumb_visible else "hidden")
        canvas.tag_raise("slider_thumb")

    def seek_video(self, percentage):
        """Seek player to percentage and sync internal state."""
        if not self.player:
            return
        duration = self.player.get_length()
        if duration <= 0:
            return
        pct = max(0.0, min(float(percentage), 100.0))
        new_time = (pct / 100.0) * (duration / 1000.0)
        self._clear_bookmark_nav_anchor()
        self.player.set_time(int(new_time * 1000))
        self.last_position = int(new_time * 1000)
        self._sync_seek_ui(new_time)

    def slider_update(self, event=None):
        self.seek_video(getattr(self, "_slider_percent", 0.0))

    # def slider_update(self, event):
        # pos = self.slider.get()
        # duration = self.player.get_length()
        # new_time = int(duration * pos / 100)
        # self.player.set_time(new_time)
        # logging.info(f"Updated video position to {new_time} ms.")  # Debug
        
        
    def _volume_drag(self, event):
        """Map pointer X to volume using custom volume canvas."""
        host = getattr(self, "volume_canvas", None)
        if host is None or not host.winfo_exists():
            return
        try:
            w = host.winfo_width()
        except tk.TclError:
            return
        if w <= 1:
            return
        h = host.winfo_height()
        thumb_r = max(3, (h - 6) // 2)
        left_pad = thumb_r + 1
        right_pad = max(left_pad + 1, w - thumb_r - 1)
        x = event.x if getattr(event, "widget", None) is host else (event.x_root - host.winfo_rootx())
        x = max(left_pad, min(x, right_pad))
        usable = max(1, right_pad - left_pad)
        val = ((x - left_pad) / float(usable)) * 100.0
        self.render_volume_slider(val)
        self.update_volume(val)

    def show_volume_thumb(self, event=None):
        self._volume_thumb_visible = True
        self.render_volume_slider(getattr(self, "_volume_percent", float(self.current_volume)))

    def hide_volume_thumb(self, event=None):
        self._volume_thumb_visible = False
        self.render_volume_slider(getattr(self, "_volume_percent", float(self.current_volume)))

    def render_volume_slider(self, percentage=0.0):
        canvas = getattr(self, "volume_canvas", None)
        if canvas is None or not canvas.winfo_exists():
            return
        w = canvas.winfo_width()
        h = canvas.winfo_height()
        if w <= 1 or h <= 1:
            return
        pct = max(0.0, min(float(percentage), 100.0))
        self._volume_percent = pct
        cy = h // 2
        track_w = 4
        thumb_r = max(3, (h - 6) // 2)
        left_pad = thumb_r + 1
        right_pad = max(left_pad + 1, w - thumb_r - 1)
        usable = max(1, right_pad - left_pad)
        cx = int(left_pad + (pct / 100.0) * usable)

        canvas.delete("volume_bg")
        canvas.delete("volume_progress")
        canvas.delete("volume_thumb")
        progress_color = self.slider_progress_color if self._volume_thumb_visible else self.volume_primary
        canvas.create_line(left_pad, cy, right_pad, cy, fill=self.slider_track_color, width=track_w, tags="volume_bg")
        canvas.create_line(left_pad, cy, cx, cy, fill=progress_color, width=track_w, tags="volume_progress")
        canvas.create_oval(
            cx - thumb_r,
            cy - thumb_r,
            cx + thumb_r,
            cy + thumb_r,
            fill=self.slider_thumb_color,
            outline="",
            tags="volume_thumb",
        )
        canvas.itemconfigure("volume_thumb", state="normal" if self._volume_thumb_visible else "hidden")
        canvas.tag_raise("volume_thumb")

    def update_volume(self, volume):
        if self.embed and getattr(self, "mute_embed", True):
            self._ensure_preview_muted()
            return
        self.current_volume = int(float(volume))
        if hasattr(self, "render_volume_slider"):
            try:
                self.render_volume_slider(self.current_volume)
            except Exception:
                pass
        if self.player:
            try:
                self.player.audio_set_mute(False)
            except Exception:
                pass
            self.player.audio_set_volume(self.current_volume)
            logging.info(f"Volume set to: {self.current_volume}")  # Debug

            # Update the parent volume, but only if controller exists
            if self.controller is not None and not self.embed:
                self.controller.update_current_volume(self.current_volume)
            





    def get_current_time(self):
        """
        Returns the current playback time in seconds.
        """
        if (
            getattr(self, "_cleaning_up", False)
            or getattr(self, "_cleanup_done", False)
            or self._is_vlc_stop_in_flight()
        ):
            return 0.0
        if hasattr(self, "player") and self.player is not None:
            try:
                return self.player.get_time() / 1000.0
            except Exception:
                return 0.0
        return 0.0




    def _handle_loop_if_needed(self, current_time_ms):
        """
        Hlavní logika pro smyčku. Pokud čas přehrávání překročí koncový bod,
        skočí zpět na začátek. Používá interní stav VideoPlayeru.
        """
        # 1. Pokud smyčka není aktivní nebo nejsou definovány hranice, nic nedělej
        if not self.loop_active or self.loop_start is None or self.loop_end is None:
            return

        # 2. Ujisti se, že rozsah je platný
        if self.loop_end <= self.loop_start:
            return

        # 3. Převeď aktuální čas z milisekund na sekundy pro porovnání
        now_seconds = current_time_ms / 1000.0

        # 4. KLÍČOVÉ POROVNÁNÍ: Pokud aktuální čas přesáhl konec smyčky...
        if now_seconds >= self.loop_end:
            # Přidána malá tolerance (0.5s), aby se zabránilo zacyklení, pokud by byl update pomalý
            if now_seconds < self.loop_end + 0.5:
                logging.info(f"[LOOP] Konec smyčky dosažen. Skok zpět na {self.loop_start:.2f}s.")
                # ...skoč na začátek smyčky (čas je třeba v milisekundách)
                self.player.set_time(int(self.loop_start * 1000))


    def update_time_slider(self):
        if getattr(self, "_cleaning_up", False) or self._is_vlc_stop_in_flight():
            self._slider_poll_after_id = None
            return
          # POISTKA: Ak okno už neexistuje, okamžite skonči
        if not hasattr(self, 'video_window') or not self.video_window.winfo_exists():
            return

        # Keep the poll chain alive across media switches; work resumes when the flag clears.
        if getattr(self, "_media_switch_in_progress", False):
            try:
                delay = 50 if time.monotonic() < float(getattr(self, "_fast_poll_until", 0.0) or 0.0) else 300
                self._slider_poll_after_id = self.video_window.after(delay, self.update_time_slider)
            except Exception:
                self._slider_poll_after_id = None
            return
        
       # Spouštěj jen pokud hraje video A máme validní video_path
        if not self.playing or not self.video_path:
            return
        
        if self.playing:
            if self._maybe_handle_media_ended():
                # Stopped, or advance scheduled via after() — do not nest safe_switch here.
                return

            duration = self.player.get_length()
            current_time = self.player.get_time()

            self._handle_loop_if_needed(current_time)

            # --- Slider position ---
            if duration > 0:
                self._duration_retry_count = 0
                pos = current_time / duration * 100  # percent
                if hasattr(self, "slider_canvas") and self.slider_canvas and self.slider_canvas.winfo_exists():
                    self.render_slider(pos)
            else:
                self._duration_retry_count = getattr(self, "_duration_retry_count", 0) + 1
                if self._duration_retry_count <= 80:
                    logging.info("Warning: Video duration is zero or not available. Retrying...")
                    logging.info("[DEBUG] update_time_slider: Duration not available.")
                    self._slider_poll_after_id = self.video_window.after(500, self.update_time_slider)
                else:
                    logging.info("[DEBUG] update_time_slider: duration still 0 — stop retry spam.")
                return

            # --- SYNC TIMELINE WIDGETS ---
            if hasattr(self, "timeline_widget") and self.timeline_widget is not None:
                try:
                    self.timeline_widget.set_current_time(current_time / 1000.0)
                except Exception as e:
                    logging.info(f"[DEBUG] timeline_widget update failed: {e}")

            if hasattr(self.parent, "timeline_window") and self.parent.timeline_window is not None:
                try:
                    self.parent.timeline_window.set_current_time(current_time / 1000.0)
                except Exception as e:
                    logging.info(f"[DEBUG] timeline_window update failed: {e}")
                    self.parent.timeline_window = None

        try:
            # Poll faster right after a switch so ~1–2s clips still register Playing.
            delay = 50 if time.monotonic() < float(getattr(self, "_fast_poll_until", 0.0) or 0.0) else 300
            self._slider_poll_after_id = self.video_window.after(delay, self.update_time_slider)
        except Exception:
            self._slider_poll_after_id = None






    # Function to keep the slider in sync with video playback
    # def update_time_slider(self):
        # if self.playing:
            # duration = self.player.get_length()
            # if duration > 0:
                # pos = self.player.get_time() / duration * 100
                # self.slider.set(pos)
            # else:
                # logging.info("Warning: Video duration is zero or not available.")  # Debug message for zero duration
        # self.parent.after(1000, self.update_time_slider)
    
    
