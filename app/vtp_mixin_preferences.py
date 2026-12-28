"""Preferences, settings load, and panel-state mixin for VideoThumbnailPlayer."""
from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path

import customtkinter as ctk
from tkinter import ttk

from app_settings import TaggingSettings
from database import Database
from gui_elements import (
    TogglePanelFrame,
    apply_file_info_display,
    create_preferences_window,
    open_autotag_settings_window,
    setup_gui,
)
from info_panel import InfoPanelFrame

_VTP_INSTALL_ROOT = Path(__file__).resolve().parent.parent


class VtpPreferencesMixin:

    def _normalize_thumbnail_cache_path(self, loaded_path: str) -> str:
        """Keep cache inside the install folder; migrate the old sibling-folder bug."""
        try:
            from app_paths import default_thumbnail_cache_dir, install_root

            portable = default_thumbnail_cache_dir().resolve()
            root = install_root().resolve()
            loaded = Path(loaded_path).expanduser()
            try:
                resolved = loaded.resolve()
            except OSError:
                resolved = loaded

            # Old portable bug: ``<parent>/thumbnail_cache`` next to VibePlayer/.
            if resolved == root.parent / "thumbnail_cache":
                logging.info(
                    "Migrating thumbnail cache path from sibling folder to %s",
                    portable,
                )
                return str(portable)

            # Relative "thumbnail_cache" or path already under install root → portable.
            if not loaded.is_absolute() or loaded.name == "thumbnail_cache" and (
                resolved == portable or resolved.parent == root
            ):
                return str(portable)

            return str(resolved if loaded.is_absolute() else portable)
        except Exception:
            logging.debug("thumbnail cache path normalize failed", exc_info=True)
            return loaded_path

    def _normalize_seedvr_data_path(self, loaded_path: str, *, kind: str) -> str:
        """Map empty/legacy AppData SeedVR paths onto the portable install root."""
        try:
            from seedvr2_config import (
                _legacy_appdata_runner_dir,
                _legacy_appdata_weights_dir,
                default_setup_runner_dir,
                default_weights_dir,
            )

            text = (loaded_path or "").strip()
            default = (
                default_weights_dir() if kind == "weights" else default_setup_runner_dir()
            )
            # Weights always need a concrete folder; empty runner keeps auto-detect.
            if not text:
                return default if kind == "weights" else ""

            legacy = (
                _legacy_appdata_weights_dir()
                if kind == "weights"
                else _legacy_appdata_runner_dir()
            )
            try:
                resolved = str(Path(text).expanduser().resolve())
            except OSError:
                resolved = text
            if legacy and resolved.lower() == str(Path(legacy).resolve()).lower():
                logging.info(
                    "Migrating SeedVR %s path from AppData to %s", kind, default
                )
                return default
            return text
        except Exception:
            logging.debug("SeedVR path normalize failed", exc_info=True)
            return loaded_path or ""

    def open_preferences_window(self):
        create_preferences_window(self)

    def set_promo_strip_pad_x(self, pad_px: int):
        """Side padding around SeedVR / RIFE promo strip (px each side)."""
        self.promo_strip_pad_x = max(0, min(40, int(pad_px)))

    def set_promo_strip_pad_top(self, pad_px: int):
        """Top padding above SeedVR / RIFE promo strip (px)."""
        self.promo_strip_pad_top = max(0, min(40, int(pad_px)))
        

    def open_autotag_settings_window(self):
        settings = TaggingSettings()
        settings.load_from_json()
        open_autotag_settings_window(self, settings)

        
    def optimize_database(self):
        logging.debug("remove_duplicate_thumbnails: clearing duplicates")
        Database.remove_duplicates_from_db("catalog.db")

    def set_thumbnail_format(self, format):
        self.thumbnail_format = format
        # self.save_preferences()    #{"thumbnail_format": self.thumbnail_format}
        
    def setup_gui(self):
        setup_gui(self)     
    
    def apply_treeview_theme(self):
        mode = ctk.get_appearance_mode()
        if mode == "Dark":
            style = ttk.Style()
            style.configure("Treeview", 
                            font=("Verdana", 80),
                            background="#2d2d2d",
                            foreground="white",
                            fieldbackground="#2d2d2d",
                            bordercolor="#2d2d2d",
                            lightcolor="#2d2d2d",
                            darkcolor="#2d2d2d",
                            borderwidth=0)
            style.map("Treeview", background=[("selected", "#3a3a3a")])
        else:
            style = ttk.Style()
            style.configure("Treeview",
                            font=("Helvetica", 20),
                            background="white",
                            foreground="black",
                            fieldbackground="white",
                            bordercolor="white",
                            lightcolor="white",
                            darkcolor="white",
                            borderwidth=0)
            style.map("Treeview", background=[("selected", "#e5e5e5")])
            # self.tree_frame.configure(fg_color="green")  # Set the background color of the tree_frame
            self.left_frame .configure(fg_color="green")  # Set the background color of the tree_frame
        

    def ensure_info_panel_container(self):
        """
        Lazily create the info panel container and ``InfoPanelFrame`` if missing.
        """
        if self.info_panel_container is not None and self.info_panel_container.winfo_exists():
            return

        logging.debug("Lazy init: creating Info panel")

        self.info_panel_container = TogglePanelFrame(self.left_split, title="Info Panel", app=self)

        # 2. Actual content with this parent
        self.info_panel = InfoPanelFrame(self.info_panel_container)
        self.info_panel.pack(fill="both", expand=True)

        # Bind tab-change callback: when user switches to the Video tab,
        # trigger video info extraction for the currently selected file
        self.info_panel.tabs.configure(command=self._on_info_panel_tab_changed)

        # 3. Add the whole panel to the PanedWindow
        self.left_split.add(self.info_panel_container)
        self.left_split.paneconfig(self.info_panel_container, minsize=100, height=150)

        if hasattr(self.info_panel, "preview_player") and self.info_panel.preview_player:
            self.info_panel.preview_player.timeline_widget = self.timeline_widget
            logging.debug("Lazy init: timeline widget linked to preview player")

        _settings_path = _VTP_INSTALL_ROOT / "settings.json"
        if _settings_path.is_file():
            with open(_settings_path, "r", encoding="utf-8") as f:
                settings = json.load(f)
                self.apply_panel_states_from_settings(settings)


    def apply_preferences(self):
        if self.current_video_window:
            self.current_video_window.apply_preferences()
            logging.info("[DEBUG] current_video_window created: %s", self.current_video_window)
            logging.info("Preferences applied to current video window.")  # Debug
        else:
            logging.info("No current video window to apply preferences to.")  # Debug


    def parse_thumbnail_size(self, size_string):
        logging.debug("parse_thumbnail_size: %s", size_string)
        if isinstance(size_string, (list, tuple)) and len(size_string) == 2:
            return (int(size_string[0]), int(size_string[1]))
        if not isinstance(size_string, str):
            size_string = str(size_string)
        width, height = map(int, size_string.lower().split("x"))
        return (width, height)

    def _sync_thumbnail_size_toolbar_from_state(self) -> None:
        """Keep toolbar / View menu StringVar in sync with ``self.thumbnail_size`` (e.g. after load)."""
        thumb_str = f"{self.thumbnail_size[0]}x{self.thumbnail_size[1]}"
        if hasattr(self, "thumbnail_size_option"):
            self.thumbnail_size_option.set(thumb_str)
        menu = getattr(self, "thumbnail_size_menu", None)
        if menu is not None:
            try:
                if menu.winfo_exists():
                    # Avoid firing ``change_both_thumbnail_sizes`` (would also overwrite ``widefolder_size``).
                    old_cmd = menu.cget("command")
                    menu.configure(command=None)
                    menu.set(thumb_str)
                    menu.configure(command=old_cmd)
            except Exception:
                pass


    def apply_panel_states_from_settings(self, settings):
        """
        Applies panel visibility states from loaded settings.
        Ensures internal flags (like ShowTWidget) are always synchronized
        with the loaded state, even if no visual toggle happens.
        """
        # --- Info Panel ---
        # Get the desired state from settings, default to True if not found
        desired_info_state = settings.get("info_panel_expanded", True)
        saved_info_restore_height = settings.get("info_panel_restore_height", 150)

        # Check if the container exists before accessing it
        if hasattr(self, "info_panel_container") and self.info_panel_container:
            if hasattr(self.info_panel_container, "set_restore_height"):
                self.info_panel_container.set_restore_height(saved_info_restore_height)

            self.preview_on = desired_info_state
            logging.info(f"[ApplySettings][InfoPanel] Set preview_on = {self.preview_on} based on settings.")


            # Only toggle visually if the current state doesn't match the desired state
            if self.info_panel_container.expanded != desired_info_state:
                # toggle_infopanel_menu already calls update_panel_flags internally
                self.toggle_infopanel_menu(save_prefs=False)  # Don't save during load - avoids overwriting other panel states prematurely
                if hasattr(self.info_panel_container, "set_restore_height"):
                    self.info_panel_container.set_restore_height(saved_info_restore_height)

        # --- Timeline Widget ---
        # Get the desired state from settings, default to True if not found
        desired_timeline_state = settings.get("timeline_widget_expanded", True)
        saved_timeline_restore_height = settings.get("timeline_widget_restore_height", 150)
        # Peek mode early so ShowTWidget is not wrongly True while Captions/Prompt is active.
        _peek_mode = settings.get("bottom_panel_mode", "Timeline")
        if _peek_mode not in ("Timeline", "Captions", "Prompt"):
            _peek_mode = "Timeline"
        if not bool(settings.get("captions_mode_enabled", False)):
            _peek_mode = "Timeline"

        # Check if the container exists before accessing it
        if hasattr(self, "timeline_container") and self.timeline_container:
            if hasattr(self.timeline_container, "set_restore_height"):
                self.timeline_container.set_restore_height(saved_timeline_restore_height)
            self.ShowTWidget = bool(desired_timeline_state and _peek_mode == "Timeline")
            logging.info(f"[ApplySettings][Timeline] Set ShowTWidget = {self.ShowTWidget} based on settings.")


            # Only toggle visually if the current state doesn't match the desired state
            if self.timeline_container.expanded != desired_timeline_state:
                # Pass save_prefs=False because we don't need to save settings *during* loading 
                self.toggle_timeline_menu(save_prefs=False) # Let the toggle function handle the visual change
                if hasattr(self.timeline_container, "set_restore_height"):
                    self.timeline_container.set_restore_height(saved_timeline_restore_height)

        # --- Bottom panel mode (Timeline / Captions / Prompt) ---
        captions_enabled = bool(settings.get("captions_mode_enabled", False))
        if hasattr(self, "captions_mode_enabled_var"):
            self.captions_mode_enabled_var.set(captions_enabled)
        if hasattr(self, "caption_autosave_var"):
            self.caption_autosave_var.set(bool(settings.get("caption_autosave", True)))
        if hasattr(self, "prompt_autoload_var"):
            self.prompt_autoload_var.set(bool(settings.get("prompt_autoload", True)))

        desired_mode = settings.get("bottom_panel_mode", "Timeline")
        if desired_mode not in ("Timeline", "Captions", "Prompt"):
            desired_mode = "Timeline"
        if not captions_enabled:
            desired_mode = "Timeline"

        if hasattr(self, "set_captions_mode_enabled"):
            # Restores switch visibility; mode applied inside
            self.set_captions_mode_enabled(
                captions_enabled,
                save_prefs=False,
                restore_mode=desired_mode,
            )
        elif hasattr(self, "set_bottom_panel_mode"):
            self.set_bottom_panel_mode(desired_mode, save_prefs=False)
        else:
            self.bottom_panel_mode = desired_mode
            if hasattr(self, "timeline_container") and self.timeline_container:
                expanded = self.timeline_container.expanded
                self.ShowTWidget = bool(expanded and desired_mode == "Timeline")

        # Final ShowTWidget sync after mode restore (collapse/captions can disagree with raw setting)
        if hasattr(self, "timeline_container") and self.timeline_container:
            expanded = self.timeline_container.expanded
            mode = getattr(self, "bottom_panel_mode", desired_mode)
            self.ShowTWidget = bool(expanded and mode == "Timeline")

    def load_preferences(self):
        settings = {}  # Initialize as an empty dictionary in case the file doesn't exist
        if os.path.exists("settings.json"):
            logging.info(f"Loading settings from: {os.path.abspath('settings.json')}")
            with open("settings.json", "r") as pref_file:
                settings = json.load(pref_file)
                
                # Directly access the settings dictionary
                self.capture_method_var.set(settings.get("capture_method", "OpenCV"))  # Default to FFmpeg if not set
                self.thumbnail_size = self.parse_thumbnail_size(settings.get("thumbnail_size", "320x240"))  # Convert to tuple
                self._sync_thumbnail_size_toolbar_from_state()
                self.thumbnail_format = settings.get("thumbnail_format", self.thumbnail_format)
                # self.thumbnail_cache_path = settings.get("thumbnail_cache_path", self.thumbnail_cache_path)
                # Check if the settings contain more than just the default relative path.
                    # If it's just "thumbnail_cache", we keep the absolute path calculated during init.
                loaded_path = settings.get("thumbnail_cache_path")
                if loaded_path and loaded_path != "thumbnail_cache":
                    self.thumbnail_cache_path = self._normalize_thumbnail_cache_path(
                        loaded_path
                    )
                self.auto_play = settings.get("auto_play", self.auto_play)
                self.play_broken_videos = bool(
                    settings.get("play_broken_videos", getattr(self, "play_broken_videos", True))
                )
                if hasattr(self, "play_broken_videos_var"):
                    self.play_broken_videos_var.set(self.play_broken_videos)
                if getattr(self, "info_panel", None) and hasattr(self.info_panel, "preview_auto_play_var"):
                    self.info_panel.preview_auto_play_var.set(
                        settings.get("preview_auto_play", True)
                    )
                self.video_output_var.set(settings.get("video_output", 'direct3d11' if sys.platform == 'win32' else ''))
                # self.audio_output_var.set(settings.get("audio_output", 'directsound'))
                self.audio_output_var.set(settings.get("audio_output", 'default'))
                self.hardware_decoding_var.set(settings.get("hardware_decoding", 'dxva2' if sys.platform == 'win32' else 'any'))
                # self.audio_device_var.set(settings.get("audio_device", self.audio_device_var.get()))
                audio_device_from_settings = settings.get("audio_device")
                if audio_device_from_settings:
                    self.audio_device_var.set(audio_device_from_settings)
                else:
                    devices = self.audio_devices
                    if devices:
                        self.audio_device_var.set(devices[0]['name'])
                # Load thumbnail time
                self.thumbnail_time = settings.get("thumbnail_time", 0.1)  # Default to 10% if not set
                self.thumbnail_time_var.set(int(self.thumbnail_time * 100))  # Set slider value
                try:
                    self.search_results_page_size = max(1, int(settings.get("search_results_page_size", 250)))
                except (TypeError, ValueError):
                    self.search_results_page_size = 250
                # New additions
                self.numwidefolders_in_col = settings.get("numwidefolders_in_col", 1)  # Default to 1
                try:
                    self.vg_wide_preview_count = max(
                        3, min(10, int(settings.get("vg_wide_preview_count", 5)))
                    )
                except (TypeError, ValueError):
                    self.vg_wide_preview_count = 5
                if hasattr(self, "wide_folder_preview_count_var"):
                    try:
                        self.wide_folder_preview_count_var.set(self.vg_wide_preview_count)
                    except Exception:
                        pass
                # 1. Load value under the new settings key
                is_wide = settings.get("wide_folders_check_var", False)  # Default False (Standard)
                
                # 2. Set the BooleanVar directly
                self.wide_folders_check_var.set(is_wide)
                
                self.folder_view_mode.set("Wide" if is_wide else "Standard")
                
                self.widefolder_size = self.parse_thumbnail_size(settings.get("widefolder_size", "560x400"))  # Default to 560x400
                self.memory_cache = settings.get("memory_cache", True)  # Default to True if not set
                # Font size preferences
                self.thumbFontSize = settings.get("thumb_font_size", self.thumbFontSize)
                self.base_font_size = settings.get("tree_font_size", self.base_font_size)
                try:
                    self.vg_wide_title_font_size = max(
                        9, min(36, int(settings.get("vg_wide_title_font_size", 12)))
                    )
                except (TypeError, ValueError):
                    self.vg_wide_title_font_size = 12
                try:
                    self.vg_wide_stats_font_size = max(
                        8, min(28, int(settings.get("vg_wide_stats_font_size", 9)))
                    )
                except (TypeError, ValueError):
                    self.vg_wide_stats_font_size = 9
                try:
                    self.wide_folder_gap = max(
                        0, min(40, int(settings.get("wide_folder_gap", 15)))
                    )
                except (TypeError, ValueError):
                    self.wide_folder_gap = 15
                try:
                    raw_bg = str(settings.get("wide_folder_tile_bg", "#000000") or "#000000").strip()
                    if not raw_bg.startswith("#"):
                        raw_bg = "#" + raw_bg
                    hx = raw_bg[1:]
                    if len(hx) == 3:
                        hx = "".join(c * 2 for c in hx)
                    if len(hx) == 6:
                        int(hx, 16)
                        self.wide_folder_tile_bg = f"#{hx.lower()}"
                except (TypeError, ValueError):
                    self.wide_folder_tile_bg = "#000000"
                try:
                    self.wide_folder_tile_bg_alpha = max(
                        0, min(255, int(settings.get("wide_folder_tile_bg_alpha", 255)))
                    )
                except (TypeError, ValueError):
                    self.wide_folder_tile_bg_alpha = 255
                try:
                    self.wide_folder_strip_end_pad_px = max(
                        0, min(120, int(settings.get("wide_folder_strip_end_pad_px", 40)))
                    )
                except (TypeError, ValueError):
                    self.wide_folder_strip_end_pad_px = 40
                try:
                    self.promo_strip_pad_x = max(
                        0, min(40, int(settings.get("promo_strip_pad_x", 4)))
                    )
                except (TypeError, ValueError):
                    self.promo_strip_pad_x = 4
                try:
                    self.promo_strip_pad_top = max(
                        0, min(40, int(settings.get("promo_strip_pad_top", 4)))
                    )
                except (TypeError, ValueError):
                    self.promo_strip_pad_top = 4
                try:
                    self.wide_folder_tile_inset_px = max(
                        0, min(24, int(settings.get("wide_folder_tile_inset_px", 8)))
                    )
                except (TypeError, ValueError):
                    self.wide_folder_tile_inset_px = 8
                self.wide_folder_show_divider = bool(
                    settings.get("wide_folder_show_divider", False)
                )
                self.vg_wide_show_divider = self.wide_folder_show_divider
                try:
                    raw_div = str(
                        settings.get("wide_folder_divider_color", "#4a5056") or "#4a5056"
                    ).strip()
                    if not raw_div.startswith("#"):
                        raw_div = "#" + raw_div
                    hx = raw_div[1:]
                    if len(hx) == 3:
                        hx = "".join(c * 2 for c in hx)
                    if len(hx) == 6:
                        int(hx, 16)
                        self.wide_folder_divider_color = f"#{hx.lower()}"
                except (TypeError, ValueError):
                    self.wide_folder_divider_color = "#4a5056"
                try:
                    self.wide_folder_divider_width = max(
                        1, min(12, int(settings.get("wide_folder_divider_width", 1)))
                    )
                except (TypeError, ValueError):
                    self.wide_folder_divider_width = 1
                try:
                    self.vg_wide_inter_row_gap = max(
                        0, min(80, int(settings.get("vg_wide_inter_row_gap", 10)))
                    )
                except (TypeError, ValueError):
                    self.vg_wide_inter_row_gap = 10
                try:
                    self.wide_folder_borderWidth = max(
                        0, min(10, int(settings.get("wide_folder_borderWidth", 0)))
                    )
                except (TypeError, ValueError):
                    self.wide_folder_borderWidth = 0
                try:
                    raw_b = str(
                        settings.get("wide_folder_borderColor", "#555555") or "#555555"
                    ).strip()
                    if not raw_b.startswith("#"):
                        raw_b = "#" + raw_b
                    hx = raw_b[1:]
                    if len(hx) == 3:
                        hx = "".join(c * 2 for c in hx)
                    if len(hx) == 6:
                        int(hx, 16)
                        self.wide_folder_borderColor = f"#{hx.lower()}"
                except (TypeError, ValueError):
                    self.wide_folder_borderColor = "#555555"
                try:
                    self.wide_folder_sel_outline_width = max(
                        1, min(10, int(settings.get("wide_folder_sel_outline_width", 3)))
                    )
                except (TypeError, ValueError):
                    self.wide_folder_sel_outline_width = 3
                try:
                    raw_s = str(
                        settings.get(
                            "wide_folder_sel_outline_color",
                            getattr(self, "thumbSelColor", "#4f575f"),
                        )
                        or getattr(self, "thumbSelColor", "#4f575f")
                    ).strip()
                    if not raw_s.startswith("#"):
                        raw_s = "#" + raw_s
                    hx = raw_s[1:]
                    if len(hx) == 3:
                        hx = "".join(c * 2 for c in hx)
                    if len(hx) == 6:
                        int(hx, 16)
                        self.wide_folder_sel_outline_color = f"#{hx.lower()}"
                except (TypeError, ValueError):
                    self.wide_folder_sel_outline_color = getattr(
                        self, "thumbSelColor", "#4f575f"
                    )
                if hasattr(self, "_sync_wide_folder_border_flags"):
                    self._sync_wide_folder_border_flags()
                try:
                    self.wide_folder_stats_font = ctk.CTkFont(size=self.vg_wide_stats_font_size)
                except Exception:
                    pass
                self.video_show_hud = settings.get("video_show_hud", True)
                self.gpu_upscale = settings.get("gpu_upscale", False)
                self.vlc_enable_postproc = settings.get("vlc_enable_postproc", False)
                self.vlc_postproc_quality = int(settings.get("vlc_postproc_quality", 6))
                self.vlc_postproc_quality = max(0, min(6, self.vlc_postproc_quality))
                self.vlc_enable_gradfun = settings.get("vlc_enable_gradfun", False)
                self.vlc_enable_deinterlace = settings.get("vlc_enable_deinterlace", False)
                self.vlc_skiploopfilter_disable = settings.get("vlc_skiploopfilter_disable", False)
                self.timeline_strip_count = settings.get("timeline_strip_count", 20)
                self.preview_window_strip_limit = bool(
                    settings.get(
                        "preview_window_strip_limit",
                        settings.get("multiTimeline_limit", True)
                    )
                )
                if getattr(self, "info_panel", None) and \
                        hasattr(self.info_panel, "multiTimeline_limit_var"):
                    self.info_panel.multiTimeline_limit_var.set(
                        self.preview_window_strip_limit
                    )
                self.dnd_confirm_dialogs = bool(settings.get("dnd_confirm_dialogs", True))
                self.copy_move_with_captions = bool(
                    settings.get("copy_move_with_captions", True)
                )
                self.delete_to_trash = bool(settings.get("delete_to_trash", True))
                self.auto_refresh_folder = bool(settings.get("auto_refresh_folder", False))
                if not self.auto_refresh_folder and hasattr(self, "stop_directory_watcher"):
                    try:
                        self.stop_directory_watcher()
                    except Exception:
                        pass
                _SORT_KEYS = ("Filename", "Size", "Date", "Dimensions", "File Type", "Rating")
                sort_val = settings.get("sort_option", "Filename")
                if sort_val not in _SORT_KEYS:
                    sort_val = "Filename"
                self._pending_sort_option = sort_val
                self._last_sort_key = sort_val
                self.sort_reverse = bool(settings.get("sort_reverse", False))
                self._pending_sort_reverse = self.sort_reverse
                if getattr(self, "sort_option", None) is not None:
                    self.sort_option.set(sort_val)
                    if getattr(self, "sort_dropdown", None) is not None:
                        try:
                            self.sort_dropdown.set(sort_val)
                        except Exception:
                            pass
                    sync = getattr(self, "_sync_sort_dropdown_values", None)
                    if callable(sync):
                        try:
                            sync()
                        except Exception:
                            pass
                self.image_viewer_use_pyglet = bool(
                    settings.get("image_viewer_use_pyglet", False)
                )
                self.image_viewer_open_fullscreen = bool(
                    settings.get("image_viewer_open_fullscreen", True)
                )
                self.seedvr2_weights_dir = self._normalize_seedvr_data_path(
                    str(settings.get("seedvr2_weights_dir") or "").strip(),
                    kind="weights",
                )
                self.seedvr2_runner_dir = self._normalize_seedvr_data_path(
                    str(settings.get("seedvr2_runner_dir") or "").strip(),
                    kind="runner",
                )
                self.seedvr2_python = str(settings.get("seedvr2_python") or "").strip()
                self.seedvr2_cuda_device = str(settings.get("seedvr2_cuda_device") or "0").strip() or "0"
                self.birefnet_cuda_device = (
                    str(settings.get("birefnet_cuda_device") or "0").strip() or "0"
                )
                try:
                    from birefnet_config import resolve_model_variant

                    self.birefnet_model_variant = resolve_model_variant(
                        settings.get("birefnet_model_variant")
                    )
                except Exception:
                    self.birefnet_model_variant = "general"
                self.birefnet_mask_feather = max(
                    0, min(5, int(settings.get("birefnet_mask_feather") or 0))
                )
                self.birefnet_mask_threshold = max(
                    0, min(100, int(settings.get("birefnet_mask_threshold") or 0))
                )
                self.birefnet_mask_morph = max(
                    -1, min(1, int(settings.get("birefnet_mask_morph") or 0))
                )
                self.birefnet_advanced_open = bool(
                    settings.get("birefnet_advanced_open", False)
                )
                self.birefnet_suffix = (
                    str(settings.get("birefnet_suffix") or "_nobg").strip() or "_nobg"
                )
                _bg_mode = str(
                    settings.get("birefnet_bg_mode") or "transparent"
                ).strip().lower()
                self.birefnet_bg_mode = (
                    "color" if _bg_mode == "color" else "transparent"
                )
                try:
                    from birefnet_config import normalize_hex_color

                    self.birefnet_bg_color = (
                        normalize_hex_color(settings.get("birefnet_bg_color"))
                        or "#FFFFFF"
                    )
                except Exception:
                    self.birefnet_bg_color = "#FFFFFF"
                self.seedvr2_dit_model = str(settings.get("seedvr2_dit_model") or "").strip()
                if not self.seedvr2_dit_model:
                    try:
                        from seedvr2_config import DEFAULT_DIT_MODEL

                        self.seedvr2_dit_model = DEFAULT_DIT_MODEL
                    except Exception:
                        self.seedvr2_dit_model = "seedvr2_ema_3b_fp8_e4m3fn.safetensors"
                self.seedvr2_keep_vram = bool(settings.get("seedvr2_keep_vram", False))
                _fu = str(settings.get("fast_upscale_backend") or "spandrel").strip().lower()
                self.fast_upscale_backend = (
                    _fu if _fu in ("spandrel", "topaz") else "spandrel"
                )
                self.spandrel_model = str(settings.get("spandrel_model") or "").strip()
                self.spandrel_models_dir = str(
                    settings.get("spandrel_models_dir") or ""
                ).strip()
                self.spandrel_model_filter = str(
                    settings.get("spandrel_model_filter") or ""
                ).strip()
                _sm = str(settings.get("spandrel_scale_mode") or "Model").strip()
                self.spandrel_scale_mode = (
                    _sm if _sm in ("Model", "2×", "4×", "Custom") else "Model"
                )
                try:
                    self.spandrel_custom_scale = float(
                        settings.get("spandrel_custom_scale") or 3
                    )
                except Exception:
                    self.spandrel_custom_scale = 3.0
                self.spandrel_tiling = bool(settings.get("spandrel_tiling", False))
                self.spandrel_advanced_open = bool(
                    settings.get("spandrel_advanced_open", False)
                )
                self.spandrel_show_preview = bool(
                    settings.get("spandrel_show_preview", True)
                )
                try:
                    self.spandrel_tile_size = max(
                        256, min(2048, int(settings.get("spandrel_tile_size") or 512))
                    )
                except Exception:
                    self.spandrel_tile_size = 512
                if "spandrel_max_tile" in settings:
                    try:
                        _cap = int(settings.get("spandrel_max_tile") or 0)
                    except Exception:
                        _cap = 0
                elif settings.get("spandrel_tiling"):
                    _cap = self.spandrel_tile_size
                else:
                    _cap = 0
                self.spandrel_max_tile = _cap if _cap in (256, 512, 768, 1024) else 0
                self.spandrel_cuda_device = (
                    str(settings.get("spandrel_cuda_device") or "0").strip() or "0"
                )
                _fmt = str(
                    settings.get("spandrel_output_format") or "jpg"
                ).strip().lower()
                if _fmt in ("jpeg",):
                    _fmt = "jpg"
                self.spandrel_output_format = (
                    _fmt if _fmt in ("png", "jpg", "tiff", "webp") else "jpg"
                )
                try:
                    self.spandrel_output_quality = max(
                        1,
                        min(
                            100,
                            int(settings.get("spandrel_output_quality") or 92),
                        ),
                    )
                except (TypeError, ValueError):
                    self.spandrel_output_quality = 92
                try:
                    self.spandrel_png_compress = max(
                        0,
                        min(9, int(settings.get("spandrel_png_compress") or 3)),
                    )
                except (TypeError, ValueError):
                    self.spandrel_png_compress = 3
                from spandrel_post_process import post_process_from_settings

                self.spandrel_post_process = post_process_from_settings(settings)
                self.spandrel_sharpen_enabled = bool(
                    self.spandrel_post_process.get("enabled")
                )
                try:
                    amount = int(
                        round(
                            float(
                                self.spandrel_post_process.get("sharpen_strength")
                                or 35
                            )
                        )
                    )
                    self.spandrel_sharpen_amount = max(0, min(100, amount))
                except (TypeError, ValueError):
                    self.spandrel_sharpen_amount = 35
                raw_meta = settings.get("spandrel_model_meta") or {}
                if isinstance(raw_meta, dict):
                    cleaned = {}
                    for mk, mv in raw_meta.items():
                        if not mk or not isinstance(mv, dict):
                            continue
                        entry = {}
                        try:
                            entry["rating"] = max(
                                0, min(5, int(mv.get("rating", 0) or 0))
                            )
                        except Exception:
                            entry["rating"] = 0
                        for fld in ("preview_s", "full_s"):
                            try:
                                sec = float(mv.get(fld) or 0)
                                if sec > 0:
                                    entry[fld] = round(sec, 2)
                            except Exception:
                                pass
                        cleaned[str(mk)] = entry
                    self.spandrel_model_meta = cleaned
                else:
                    self.spandrel_model_meta = {}
                _sort = str(
                    settings.get("spandrel_model_sort") or "Name"
                ).strip()
                self.spandrel_model_sort = (
                    _sort if _sort in ("Name", "Rating", "Speed") else "Name"
                )
                try:
                    from spandrel_favorites import ensure_builtin_presets

                    self.spandrel_favorite_presets = ensure_builtin_presets(
                        settings.get("spandrel_favorite_presets")
                    )
                except Exception:
                    self.spandrel_favorite_presets = []
                try:
                    self.topaz_scale = max(
                        1, min(6, int(settings.get("topaz_scale") or 4))
                    )
                except Exception:
                    self.topaz_scale = 4
                self.topaz_model = (
                    str(settings.get("topaz_model") or "High Fidelity V2").strip()
                    or "High Fidelity V2"
                )
                _tfmt = str(settings.get("topaz_output_format") or "png").strip().lower()
                if _tfmt in ("jpeg",):
                    _tfmt = "jpg"
                self.topaz_output_format = (
                    _tfmt if _tfmt in ("png", "jpg", "tiff", "webp") else "png"
                )
                try:
                    from topaz_favorites import normalize_presets as _norm_topaz_fav

                    self.topaz_favorite_presets = _norm_topaz_fav(
                        settings.get("topaz_favorite_presets")
                    )
                except Exception:
                    self.topaz_favorite_presets = []
                self.fast_upscale_suffix = str(
                    settings.get("fast_upscale_suffix") or ""
                ).strip()
                self.topaz_suffix = str(settings.get("topaz_suffix") or "").strip()
                apply_file_info_display(self, settings.get("file_info_display"))
                # Splitter positions (fractions 0-1)
                self._saved_main_sash_fraction = settings.get("splitter_main_fraction")
                self._saved_left_sash_fraction = settings.get("splitter_left_fraction")
                self._saved_right_sash_fraction = settings.get("splitter_right_fraction")
                logging.info(f"[SPLITTER LOAD] main={self._saved_main_sash_fraction}, left={self._saved_left_sash_fraction}, right={self._saved_right_sash_fraction}")
                # Apply panel visibility states LAST - after all variables are set,
                # so that any save_preferences triggered from here has correct values.
                self.apply_panel_states_from_settings(settings)
                # Debugging statements to verify loaded preferences
                logging.info(f"Loaded capture_method: {self.capture_method_var.get()}")
                logging.info(f"Loaded thumbnail_format: {self.thumbnail_format}")
                logging.info(f"Loaded thumbnail_cache_path: {self.thumbnail_cache_path}")
                logging.info(f"Loaded auto_play: {self.auto_play}")
                logging.info(f"Loaded video_output: {self.video_output_var.get()}")
                logging.info(f"Loaded audio_output: {self.audio_output_var.get()}")
                logging.info(f"Loaded hardware_decoding: {self.hardware_decoding_var.get()}")
                logging.info(f"Loaded audio_device: {self.audio_device_var.get()}")
                logging.info(f"Loaded numwidefolders_in_col: {self.numwidefolders_in_col}")
                logging.info(f"Loaded self.folder_view_mode: {self.folder_view_mode.get()}")
                logging.info(f"Loaded widefolder_size: {self.widefolder_size}")
                
                logging.info(f"Loaded thumbFontSize: {self.thumbFontSize}")
                logging.info(f"Loaded base_font_size: {self.base_font_size }")
                # logging.info(f"Loaded infopanel expanded or not: { self.info_panel_container.expanded  }")
                
        else:
            # If the settings file does not exist, initialize with defaults
            self._saved_main_sash_fraction = None
            self._saved_left_sash_fraction = None
            self._saved_right_sash_fraction = None
            logging.info("[SPLITTER LOAD] First run - no settings.json, all fractions=None")
            self.video_show_hud = True  # Default on
            self.gpu_upscale = False
            self.vlc_enable_postproc = False
            self.vlc_postproc_quality = 6
            self.vlc_enable_gradfun = False
            self.vlc_enable_deinterlace = False
            self.vlc_skiploopfilter_disable = False
            self.capture_method_var.set('OpenCV')
            self.thumbnail_size_option.set("320x240")
            self.thumbnail_format = "jpg"
            #self.thumbnail_cache_path =  "e:/python/vlc_player/thumbnail_cache"
            self.auto_play = True
            self.play_broken_videos = True
            if hasattr(self, "play_broken_videos_var"):
                self.play_broken_videos_var.set(True)
            self.video_output_var.set('direct3d11' if sys.platform == 'win32' else '')
            self.audio_output_var.set('wasapi' if sys.platform == 'win32' else 'default')
            self.hardware_decoding_var.set('dxva2' if sys.platform == 'win32' else 'any')
            # self.audio_device_var.set(sd.query_devices()[0]['name'])  # Default to first audio device
            self.thumbnail_time = 0.1  # Default to 10% for thumbnail creation time
            self.thumbnail_time_var.set(10)
            self.search_results_page_size = 250
            self.numwidefolders_in_col = 1  # Default
            # self.wide_folders_var.set(settings.get("wide_folders_var", False))  # Default
            # self.folder_view_mode.set("Wide" if settings.get("wide_folders_var") else "Standard")
            self.wide_folders_check_var.set(False)  # Default False (Standard)
            self.folder_view_mode.set("Standard")
            self.widefolder_size = (560, 400)  # Default size
            self.memory_cache = True  # Default if no settings file exists
            self.dnd_confirm_dialogs = True
            self.copy_move_with_captions = True
            self.delete_to_trash = True
            self.auto_refresh_folder = False
            self._pending_sort_option = "Filename"
            self._last_sort_key = "Filename"
            self.sort_reverse = False
            self._pending_sort_reverse = False
            if getattr(self, "sort_option", None) is not None:
                self.sort_option.set("Filename")
            self.image_viewer_use_pyglet = False
            self.image_viewer_open_fullscreen = True
            #load audio device only it wasnt loaded before
            if "audio_device" in settings:
                    self.audio_device_var.set(settings["audio_device"])
            else:
                devices = self.audio_devices
                if devices:
                    self.audio_device_var.set(devices[0]['name'])
                   
                        
        # Additional debugging statements
        logging.info(f"PREFERENCES LOAD thumbnail_format: {self.thumbnail_format},  thumbnail_size  :  { self.thumbnail_size  }    cache_path: {self.thumbnail_cache_path}, auto_play: {self.auto_play}, audio_device: {self.audio_device_var.get()}     ")
         # Debug statement to confirm loading
        logging.info(f"PREFERENCES LOAD: numwidefolders_in_col={self.numwidefolders_in_col}, self.folder_view_mode={self.folder_view_mode}, widefolder_size={self.widefolder_size}")


