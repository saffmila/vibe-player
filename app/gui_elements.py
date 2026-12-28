"""
Menus, toolbar, preferences, search, and hotkey UI for Vibe Player.

Implements ``setup_menu``, ``setup_gui``, preference/search dialogs, and AutoTag settings.
"""

from __future__ import annotations

import os
import sys
import platform
import time
import tkinter as tk
from tkinter import ttk
from typing import Any, Callable
from PIL import Image, ImageDraw, ImageTk
from tkinter import Menu, messagebox, filedialog
import shutil
import json
import webbrowser
import customtkinter as ctk

from app_settings import TaggingSettings
from folder_favorites import build_favorites_menu, rebuild_favorites_menu
from utils import Tooltip, create_menu
import logging
from hotkeys import (
    DEFAULT_HOTKEYS,
    action_label,
    format_accelerator_menu,
    iter_help_sections,
    menu_accel,
    rename_accelerators_label,
)
from seedvr2_config import DEFAULT_DIT_MODEL, default_weights_dir
from virtual_folders import load_virtual_folders
from vtp_constants import IMAGE_FORMATS, VIDEO_FORMATS

# .app calls video_thumbnail_player, so no need to import it


class TogglePanelFrame(ctk.CTkFrame):
    def __init__(self, parent, title="Panel", default_height=150, app=None):
        super().__init__(parent, height=default_height) #fg_color="darkblue"
        self.expanded = True
        self.parent_paned = None
        self.default_height = default_height
        self.collapsed_height = 24
        self.title = title
        self.app = app
        self.pack_propagate(False)
        self.preferences_window = None
        self._collapsed_proxy = None

        self.header_frame = ctk.CTkFrame(self, fg_color="transparent")
        self.header_frame.pack(side="top", fill="x", pady=(0, 0), padx=3)

        self.title_label = ctk.CTkLabel(
            self.header_frame,
            text=self.title,
            font=ctk.CTkFont(size=10, weight="bold"),
            height=16  
        )
        self.title_label.pack(side="left", padx=(5, 0), pady=1)

        self.toggle_button = ctk.CTkButton(
            self.header_frame,
            text="▼",
            width=14,
            height=10,
            font=ctk.CTkFont(size=9),
            command=self.toggle_panel
        )
        self.toggle_button.pack(side="right", padx=2, pady=1)

        self.content_widget = None

    def set_content(self, widget):
        """Optional helper to insert widget into content_frame."""
        self.content_widget = widget
        self.content_widget.pack(in_=self, fill="both", expand=True)

    def _pane_neighbors(self, widget_path):
        panes = self._pane_paths()
        idx = panes.index(str(widget_path))
        before = panes[idx + 1] if idx + 1 < len(panes) else None
        after = panes[idx - 1] if idx > 0 else None
        return before, after

    def _pane_paths(self):
        return [str(p) for p in self.parent_paned.panes()]

    @staticmethod
    def _tk_int(value, default=0):
        try:
            return int(str(value))
        except (TypeError, ValueError):
            return default

    def _log_paned_state(self, phase):
        try:
            panes = self._pane_paths()
            sizes = []
            root = self.winfo_toplevel()
            for pane in panes:
                try:
                    w = root.nametowidget(pane)
                    sizes.append(f"{pane}:h={w.winfo_height()} req={w.winfo_reqheight()}")
                except Exception as e:
                    sizes.append(f"{pane}:<missing {e}>")
            sashes = []
            for idx in range(max(0, len(panes) - 1)):
                try:
                    sashes.append(f"{idx}:{self.parent_paned.sash_coord(idx)}")
                except Exception as e:
                    sashes.append(f"{idx}:<err {e}>")
            logging.info(
                "[PANEL_DEBUG] %s title=%s expanded=%s paned_h=%s panes=%s sizes=%s sashes=%s",
                phase,
                self.title,
                self.expanded,
                self.parent_paned.winfo_height(),
                panes,
                sizes,
                sashes,
            )
        except Exception as e:
            logging.info("[PANEL_DEBUG] %s title=%s failed: %s", phase, self.title, e)

    def _add_pane_at_saved_position(self, widget, height, minsize, before=None, after=None):
        options = {"minsize": minsize, "height": height}
        panes = set(self._pane_paths())
        if before is not None and str(before) in panes:
            options["before"] = before
        elif after is not None and str(after) in panes:
            options["after"] = after
        self.parent_paned.add(widget, **options)
        self._force_pane_height(str(widget), height, minsize)

    def _force_pane_height(self, widget_path, height, minsize):
        try:
            self.parent_paned.paneconfig(widget_path, minsize=minsize, height=height)
            self.parent_paned.update_idletasks()
            self._place_sash_for_pane_height(widget_path, height)
            self.after(20, lambda p=widget_path, h=height: self._place_sash_for_pane_height(p, h))
            self.after(120, lambda p=widget_path, h=height: self._place_sash_for_pane_height(p, h))
        except tk.TclError as e:
            logging.info("Error forcing pane height for %s/%s: %s", self.title, widget_path, e)

    def _place_sash_for_pane_height(self, widget_path, height):
        try:
            if str(self.parent_paned.cget("orient")) != str(tk.VERTICAL):
                return
            panes = self._pane_paths()
            idx = panes.index(str(widget_path))
            if len(panes) <= 1:
                return
            sash_thickness = self._tk_int(self.parent_paned.cget("sashwidth"), 0)
            total_h = max(1, int(self.parent_paned.winfo_height()))
            if idx == len(panes) - 1 and idx > 0:
                sash_index = idx - 1
                x, _ = self.parent_paned.sash_coord(sash_index)
                y = max(0, total_h - int(height) - sash_thickness)
                self.parent_paned.sash_place(sash_index, x, y)
            elif idx < len(panes) - 1:
                sash_index = idx
                root = self.winfo_toplevel()
                widget = root.nametowidget(str(widget_path))
                x, _ = self.parent_paned.sash_coord(sash_index)
                y = max(0, int(widget.winfo_y()) + int(height))
                self.parent_paned.sash_place(sash_index, x, y)
            self.after_idle(lambda phase=f"force_height:{self.title}": self._log_paned_state(phase))
        except (tk.TclError, ValueError) as e:
            logging.info("Error placing sash for %s/%s: %s", self.title, widget_path, e)

    def _collapsed_proxy_title(self):
        """Title on the thin collapsed bar — prefer Timeline/Captions/Prompt mode when set."""
        app = self.app
        if app is not None and self.title == "Timeline":
            mode = getattr(app, "bottom_panel_mode", None)
            if mode in ("Timeline", "Captions", "Prompt"):
                return mode
        return self.title

    def _create_collapsed_proxy(self):
        proxy = ctk.CTkFrame(self.parent_paned, height=self.collapsed_height, fg_color=self.cget("fg_color"))
        proxy.pack_propagate(False)
        header = ctk.CTkFrame(proxy, fg_color="transparent")
        header.pack(side="top", fill="x", pady=(0, 0), padx=3)
        proxy._proxy_header = header  # noqa: SLF001 — used to refresh title/switch
        label = ctk.CTkLabel(
            header,
            text=self._collapsed_proxy_title(),
            font=ctk.CTkFont(size=10, weight="bold"),
            height=16,
        )
        label.pack(side="left", padx=(5, 0), pady=1)
        proxy._proxy_title_label = label  # noqa: SLF001

        # Mirror Timeline/Captions/Prompt switch on the proxy (real header is unmapped while collapsed).
        app = self.app
        captions_on = False
        if app is not None:
            var = getattr(app, "captions_mode_enabled_var", None)
            try:
                captions_on = bool(var.get()) if var is not None else False
            except Exception:
                captions_on = False
        if (
            captions_on
            and app is not None
            and getattr(app, "bottom_panel_mode_var", None) is not None
            and callable(getattr(app, "set_bottom_panel_mode", None))
        ):
            switch = ctk.CTkSegmentedButton(
                header,
                values=["Timeline", "Captions", "Prompt"],
                variable=app.bottom_panel_mode_var,
                width=240,
                height=18,
                font=ctk.CTkFont(size=10),
                command=app.set_bottom_panel_mode,
            )
            switch.pack(side="left", padx=(10, 0), pady=1)
            proxy._proxy_mode_switch = switch  # noqa: SLF001

        btn = ctk.CTkButton(
            header,
            text="▲",
            width=14,
            height=10,
            font=ctk.CTkFont(size=9),
            command=self.toggle_panel,
        )
        btn.pack(side="right", padx=2, pady=1)
        return proxy

    def sync_collapsed_proxy_chrome(self):
        """Keep collapsed bar title / mode switch in sync with app state."""
        proxy = self._collapsed_proxy
        if self.expanded or proxy is None:
            return
        try:
            if not proxy.winfo_exists():
                return
        except tk.TclError:
            return

        app = self.app
        captions_on = False
        if app is not None:
            var = getattr(app, "captions_mode_enabled_var", None)
            try:
                captions_on = bool(var.get()) if var is not None else False
            except Exception:
                captions_on = False
        has_switch = getattr(proxy, "_proxy_mode_switch", None) is not None
        if captions_on != has_switch:
            # Switch presence changed — rebuild proxy chrome in place.
            try:
                before, after = self._pane_neighbors(str(proxy))
                self.parent_paned.forget(proxy)
                proxy.destroy()
                self._collapsed_proxy = self._create_collapsed_proxy()
                self._add_pane_at_saved_position(
                    self._collapsed_proxy,
                    self.collapsed_height,
                    self.collapsed_height,
                    before=before,
                    after=after,
                )
            except (tk.TclError, ValueError) as e:
                logging.info("Error rebuilding collapsed proxy for %s: %s", self.title, e)
            return

        label = getattr(proxy, "_proxy_title_label", None)
        if label is not None:
            try:
                label.configure(text=self._collapsed_proxy_title())
            except tk.TclError:
                pass

    def enforce_collapsed_height(self):
        """Reapply collapsed pane height after startup/splitter layout recalculations."""
        proxy = self._collapsed_proxy
        if self.expanded or proxy is None:
            return
        try:
            if proxy.winfo_exists():
                self._force_pane_height(str(proxy), self.collapsed_height, self.collapsed_height)
                self._log_paned_state("enforce_collapsed_height")
        except tk.TclError as e:
            logging.info("Error enforcing collapsed panel height for %s: %s", self.title, e)

    def _current_pane_height(self):
        """Best-effort current pane height from the PanedWindow geometry."""
        if not self.expanded:
            return None
        try:
            widget_height = int(self.winfo_height())
            if widget_height > self.collapsed_height + 10:
                return widget_height
        except (TypeError, ValueError, tk.TclError):
            pass

        try:
            if self.parent_paned is None:
                parent = self.winfo_parent()
                widget = self.nametowidget(parent)
                if isinstance(widget, tk.PanedWindow):
                    self.parent_paned = widget
            if self.parent_paned is None or str(self.parent_paned.cget("orient")) != str(tk.VERTICAL):
                return None
            panes = self._pane_paths()
            widget_path = str(self)
            if widget_path not in panes:
                return None
            idx = panes.index(widget_path)
            sashwidth = self._tk_int(self.parent_paned.cget("sashwidth"), 0)
            if idx == len(panes) - 1 and idx > 0:
                _, y = self.parent_paned.sash_coord(idx - 1)
                height = self.parent_paned.winfo_height() - int(y) - sashwidth
            elif idx < len(panes) - 1:
                _, y = self.parent_paned.sash_coord(idx)
                height = int(y) - int(self.winfo_y())
            else:
                height = self.parent_paned.winfo_height()
            if height > self.collapsed_height + 10:
                return height
        except (tk.TclError, ValueError) as e:
            logging.debug("Could not read current pane height for %s: %s", self.title, e)
        return None

    def get_restore_height(self, prefer_current=True):
        """Height to restore to after collapsed proxy is expanded."""
        if prefer_current:
            current_height = self._current_pane_height()
            if current_height:
                self.set_restore_height(current_height)
        try:
            return max(80, int(self.default_height))
        except (TypeError, ValueError):
            return 150

    def set_restore_height(self, height):
        try:
            h = int(height)
        except (TypeError, ValueError):
            return
        if h > self.collapsed_height:
            self.default_height = max(80, h)



    def toggle_panel(self):
        if self.parent_paned is None:
            parent = self.winfo_parent()
            widget = self.nametowidget(parent)
            if isinstance(widget, tk.PanedWindow):
                self.parent_paned = widget
            else:
                logging.info("[WARNING] TogglePanelFrame: not inside PanedWindow")
                return

        if self.expanded:
            logging.info(f"[TOGGLE] Collapsing panel '{self.title}'")
            self._log_paned_state("before_collapse")
            try:
                current_h = int(self.winfo_height())
                if current_h > self.collapsed_height:
                    self.set_restore_height(current_h)
            except Exception:
                pass
            try:
                before, after = self._pane_neighbors(str(self))
                self.parent_paned.forget(self)
                self._collapsed_proxy = self._create_collapsed_proxy()
                self._add_pane_at_saved_position(
                    self._collapsed_proxy,
                    self.collapsed_height,
                    self.collapsed_height,
                    before=before,
                    after=after,
                )
                self.expanded = False
                self._log_paned_state("after_collapse_proxy_add")
            except (tk.TclError, ValueError) as e:
                logging.info("Error collapsing panel '%s': %s", self.title, e)
                # Best-effort: keep flag consistent with what is still mapped.
                try:
                    self.expanded = str(self) in self._pane_paths()
                except Exception:
                    pass
        else:
            logging.info(f"[TOGGLE] Expanding panel '{self.title}'")
            self._log_paned_state("before_expand")
            try:
                proxy = self._collapsed_proxy
                before = after = None
                if proxy is not None and proxy.winfo_exists():
                    before, after = self._pane_neighbors(str(proxy))
                    self.parent_paned.forget(proxy)
                    proxy.destroy()
                self._collapsed_proxy = None
                restore_h = self.get_restore_height()
                self.configure(height=restore_h)
                self._add_pane_at_saved_position(
                    self,
                    restore_h,
                    80,
                    before=before,
                    after=after,
                )
                self.expanded = True
                self._log_paned_state("after_expand_panel_add")
            except (tk.TclError, ValueError) as e:
                logging.info("Error expanding panel '%s': %s", self.title, e)
                try:
                    self.expanded = str(self) in self._pane_paths()
                except Exception:
                    pass

        if hasattr(self, "app"):
            try:
                self.app.update_panel_flags(self.title, self.expanded)
            except Exception as e:
                logging.info("Error calling update_panel_flags via self.app: %s", e)

        try:
            self.toggle_button.configure(text="▼" if self.expanded else "▲")
        except tk.TclError:
            pass


class ConflictDialog(ctk.CTkToplevel):
    """Modal copy/move conflict dialog with optional 'apply to all'."""

    def __init__(self, parent, file_name: str):
        super().__init__(parent)
        self.title("File already exists")
        self.geometry("620x200")
        self.resizable(False, False)
        self.attributes("-topmost", True)
        self.result: tuple[str, bool] = ("cancel", False)

        self.apply_all_var = ctk.BooleanVar(value=False)

        ctk.CTkLabel(
            self,
            text="An item with the same name already exists:",
            anchor="w",
        ).pack(fill="x", padx=14, pady=(14, 6))
        ctk.CTkLabel(
            self,
            text=file_name,
            anchor="w",
            font=ctk.CTkFont(weight="bold"),
        ).pack(fill="x", padx=14, pady=(0, 8))
        ctk.CTkCheckBox(
            self,
            text="Apply to all files",
            variable=self.apply_all_var,
        ).pack(anchor="w", padx=14, pady=(0, 10))

        btn_row = ctk.CTkFrame(self, fg_color="transparent")
        btn_row.pack(fill="x", padx=14, pady=(0, 12))
        btn_w = 110
        ctk.CTkButton(btn_row, text="Replace", width=btn_w, command=self._on_replace).pack(side="left", padx=(0, 8))
        ctk.CTkButton(btn_row, text="Rename", width=btn_w, command=self._on_rename).pack(side="left", padx=(0, 8))
        ctk.CTkButton(btn_row, text="Skip", width=btn_w, command=self._on_skip).pack(side="left", padx=(0, 8))
        ctk.CTkButton(btn_row, text="Cancel", width=btn_w, command=self._on_cancel).pack(side="right")

        self.protocol("WM_DELETE_WINDOW", self._on_cancel)

    def _close_with(self, action: str):
        self.result = (action, bool(self.apply_all_var.get()))
        self.destroy()

    def _on_replace(self):
        self._close_with("replace")

    def _on_rename(self):
        self._close_with("rename")

    def _on_skip(self):
        self._close_with("skip")

    def _on_cancel(self):
        self._close_with("cancel")

    def show_modal(self) -> tuple[str, bool]:
        """Show conflict dialog and block until user picks an action."""
        self.grab_set()
        self.focus_force()
        self.wait_window()
        return self.result


def open_conflict_dialog(parent, file_name: str) -> tuple[str, bool]:
    """Show conflict dialog and return (action, apply_to_all)."""
    dialog = ConflictDialog(parent, file_name)
    return dialog.show_modal()


def _format_progress_duration(seconds: float) -> str:
    """Compact duration for live progress / ETA (e.g. ``1:05``, ``1:02:03``)."""
    s = max(0, int(round(float(seconds))))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{sec:02d}"
    return f"{m}:{sec:02d}"


class FileOpProgressDialog(ctk.CTkToplevel):
    """Modal progress dialog for multi-item copy/move (DnD / paste) and Upscale."""

    # Progress bar fill colors by phase (Upscale: load=blue, run=green).
    _PHASE_BAR = {
        "load": "#1f6aa5",
        "upscale": "#2d6a4f",
        "done": "#2d6a4f",
        "error": "#9b2226",
        "idle": None,  # theme default
    }
    _PHASE_STATUS = {
        "load": "#3a9ef0",
        "upscale": "#52b788",
        "done": "#52b788",
        "error": "#e63946",
        "idle": None,
    }
    _PHASE_LABEL = {
        "load": "Loading model",
        "upscale": "Upscaling",
        "done": "Done",
        "error": "Error",
        "idle": "Working",
    }

    # Wait until upscaling has been running long enough for a stable ETA.
    _ETA_MIN_ELAPSED_S = 15.0
    _ETA_MIN_GAIN = 0.05
    _ETA_MIN_OVERALL = 0.10

    def __init__(
        self,
        parent,
        title: str,
        total: int,
        action_label: str = "Working",
        *,
        topmost: bool = True,
        show_preview: bool = False,
        preview_fit: bool = False,
    ):
        super().__init__(parent)
        self.title(title)
        self._show_preview = bool(show_preview)
        self._preview_fit = bool(preview_fit)
        self.geometry("520x540" if self._show_preview else "460x230")
        self.resizable(False, False)
        # topmost=True keeps short DnD ops visible; False lets long jobs (Upscale)
        # sink with the app when the user switches away.
        self._want_topmost = bool(topmost)
        try:
            self.attributes("-topmost", self._want_topmost)
        except Exception:
            pass
        self._cancelled = False
        self._on_cancel_cb = None
        self._total = max(1, int(total))
        self._action_label = action_label
        self._phase = "idle"
        self._default_bar_color = None
        self._default_status_color = None
        self._preview_path = None
        self._preview_mtime = 0.0
        self._preview_poll_after = None
        self._preview_image = None
        self._preview_polling = False
        self._eta_t0: float | None = None
        self._eta_frac0: float | None = None
        self._last_overall_frac = 0.0

        try:
            self.transient(parent)
        except Exception:
            pass

        self.phase_var = tk.StringVar(value="")
        self.status_var = tk.StringVar(value=f"{action_label} 0 / {self._total}")
        self.detail_var = tk.StringVar(value="Preparing…")
        self.eta_var = tk.StringVar(value="")

        self.phase_label = ctk.CTkLabel(
            self,
            textvariable=self.phase_var,
            anchor="w",
            font=ctk.CTkFont(size=12, weight="bold"),
        )
        self.phase_label.pack(fill="x", padx=16, pady=(14, 0))
        self.phase_label.pack_forget()  # shown only when set_phase() is used

        self.status_label = ctk.CTkLabel(
            self,
            textvariable=self.status_var,
            anchor="w",
            font=ctk.CTkFont(weight="bold"),
        )
        self.status_label.pack(fill="x", padx=16, pady=(8, 6))
        self.detail_label = ctk.CTkLabel(
            self,
            textvariable=self.detail_var,
            anchor="center",
            justify="center",
            wraplength=480,
        )
        self.detail_label.pack(fill="x", padx=16, pady=(0, 4))
        self.eta_label = ctk.CTkLabel(
            self,
            textvariable=self.eta_var,
            anchor="center",
            justify="center",
            text_color="#9a9a9a",
            font=ctk.CTkFont(size=12),
        )
        self.eta_label.pack(fill="x", padx=16, pady=(0, 10))

        self.progress = ctk.CTkProgressBar(self, orientation="horizontal", mode="determinate")
        self.progress.pack(fill="x", padx=16, pady=(0, 12))
        self.progress.set(0)
        try:
            self._default_bar_color = self.progress.cget("progress_color")
        except Exception:
            self._default_bar_color = None
        try:
            self._default_status_color = self.status_label.cget("text_color")
        except Exception:
            self._default_status_color = None

        self._indeterminate = self._total <= 1
        if self._indeterminate:
            try:
                self.progress.configure(mode="indeterminate")
                self.progress.start()
            except Exception:
                self._indeterminate = False

        self.preview_label = None
        self.preview_caption = None
        if self._show_preview:
            preview_frame = ctk.CTkFrame(self, fg_color="#1a1a1a", corner_radius=8)
            preview_frame.pack(fill="both", expand=True, padx=16, pady=(0, 10))
            self.preview_label = ctk.CTkLabel(
                preview_frame,
                text="Current input preview…",
                text_color="#777777",
                width=480,
                height=270,
            )
            self.preview_label.pack(fill="both", expand=True, padx=8, pady=(8, 4))
            self.preview_caption = ctk.CTkLabel(
                preview_frame,
                text=(
                    "1st: before · then last result while batch runs"
                    if self._preview_fit
                    else "Shows the current input (1:1 center crop)"
                ),
                text_color="#888888",
                font=ctk.CTkFont(size=11),
                anchor="w",
            )
            self.preview_caption.pack(fill="x", padx=10, pady=(0, 8))

        btn_row = ctk.CTkFrame(self, fg_color="transparent")
        btn_row.pack(fill="x", padx=16, pady=(0, 14))
        self.cancel_btn = ctk.CTkButton(
            btn_row,
            text="Cancel",
            width=100,
            command=self._on_cancel,
        )
        self.cancel_btn.pack(side="right")

        self.protocol("WM_DELETE_WINDOW", self._on_cancel)

    def set_cancel_callback(self, callback) -> None:
        """Optional hook fired immediately when the user hits Cancel (hard kill)."""
        self._on_cancel_cb = callback

    def _on_cancel(self):
        if self._cancelled:
            return
        self._cancelled = True
        self.detail_var.set("Canceling… stopping GPU worker")
        try:
            if self._indeterminate:
                self.progress.stop()
        except Exception:
            pass
        try:
            self.cancel_btn.configure(state="disabled")
        except Exception:
            pass
        cb = self._on_cancel_cb
        if cb is not None:
            try:
                cb()
            except Exception:
                pass

    @property
    def cancelled(self) -> bool:
        return bool(self._cancelled)

    def show(self):
        """Show modal progress UI without blocking the caller (worker updates via after)."""
        try:
            self.grab_set()
        except Exception:
            pass
        self.lift()
        # Avoid focus_force for non-topmost long jobs — steals focus from other apps.
        if self._want_topmost:
            try:
                self.focus_force()
            except Exception:
                pass

    def set_phase(self, phase: str, label: str | None = None):
        """
        Switch visual phase (Upscale): ``load`` (blue) / ``upscale`` (green).

        Safe no-op for DnD callers that never set a phase.
        """
        phase = (phase or "idle").lower().strip()
        if phase not in self._PHASE_BAR:
            phase = "idle"
        self._phase = phase
        try:
            if not self.winfo_exists():
                return
            text = label or self._PHASE_LABEL.get(phase, "")
            if text:
                self.phase_var.set(text)
                if not self.phase_label.winfo_ismapped():
                    self.phase_label.pack(fill="x", padx=16, pady=(14, 0), before=self.status_label)
            bar = self._PHASE_BAR.get(phase)
            if bar:
                self.progress.configure(progress_color=bar)
            elif self._default_bar_color is not None:
                self.progress.configure(progress_color=self._default_bar_color)
            status_color = self._PHASE_STATUS.get(phase)
            if status_color:
                self.phase_label.configure(text_color=status_color)
                self.status_label.configure(text_color=status_color)
            elif self._default_status_color is not None:
                self.status_label.configure(text_color=self._default_status_color)
        except Exception:
            pass

    def _switch_to_determinate(self):
        """Stop spinner and show a real progress fraction (single-file upscale)."""
        if not self._indeterminate:
            return
        try:
            self.progress.stop()
            self.progress.configure(mode="determinate")
        except Exception:
            pass
        self._indeterminate = False

    def _update_eta_label(self, overall_frac: float, phase: str):
        """Show elapsed / ETA once upscaling has produced a stable rate."""
        now = time.monotonic()
        overall = max(0.0, min(1.0, float(overall_frac)))
        self._last_overall_frac = overall

        if phase == "done":
            if self._eta_t0 is not None:
                elapsed = now - self._eta_t0
                self.eta_var.set(f"Elapsed {_format_progress_duration(elapsed)}")
            return

        if phase != "upscale":
            # Keep previous ETA text during brief load flickers mid-batch.
            if self._eta_t0 is None:
                self.eta_var.set("")
            return

        if self._eta_t0 is None:
            if overall >= 0.05:
                self._eta_t0 = now
                self._eta_frac0 = overall
            self.eta_var.set("")
            return

        elapsed = now - self._eta_t0
        gained = max(0.0, overall - float(self._eta_frac0 or 0.0))
        elapsed_txt = _format_progress_duration(elapsed)

        if (
            elapsed < self._ETA_MIN_ELAPSED_S
            or gained < self._ETA_MIN_GAIN
            or overall < self._ETA_MIN_OVERALL
        ):
            self.eta_var.set(f"Elapsed {elapsed_txt} · estimating…")
            return

        rate = gained / elapsed
        if rate <= 1e-12:
            self.eta_var.set(f"Elapsed {elapsed_txt}")
            return
        remain_s = max(0.0, 1.0 - overall) / rate
        if remain_s > 48 * 3600:
            self.eta_var.set(f"Elapsed {elapsed_txt}")
            return
        self.eta_var.set(
            f"Elapsed {elapsed_txt} · ~{_format_progress_duration(remain_s)} remaining"
        )

    def set_progress(
        self,
        current: int,
        total: int | None = None,
        detail: str = "",
        phase: str | None = None,
        file_frac: float | None = None,
    ):
        """Update bar and labels. Call from the Tk main thread only.

        ``current`` is completed items (0-based while a file is in progress).
        Optional ``file_frac`` (0..1) is progress within the current item and
        enables percent / ETA for single-file jobs.
        """
        if phase:
            self.set_phase(phase)
        if total is not None and total > 0:
            self._total = int(total)
        cur = max(0, int(current))
        tot = max(1, self._total)
        ff = None
        if file_frac is not None:
            try:
                ff = max(0.0, min(1.0, float(file_frac)))
            except (TypeError, ValueError):
                ff = None
        overall = min(1.0, (cur + (ff if ff is not None else 0.0)) / tot)
        try:
            if not self.winfo_exists():
                return
            prefix = self._action_label
            if self._phase == "load":
                prefix = "Loading"
            elif self._phase == "upscale":
                prefix = self._action_label

            if ff is not None and cur < tot:
                display_cur = cur + 1
                pct = int(round(ff * 100.0))
                self.status_var.set(f"{prefix} {display_cur} / {tot} · {pct}%")
            else:
                self.status_var.set(f"{prefix} {min(cur, tot)} / {tot}")

            # Keep "Stopping…" text once cancel is requested (worker CBs would
            # otherwise overwrite it with tile/pass progress).
            if detail and not self._cancelled:
                self.detail_var.set(detail)

            if ff is not None and ff > 0:
                self._switch_to_determinate()
            if not self._indeterminate:
                self.progress.set(overall)

            if not self._cancelled:
                self._update_eta_label(overall, self._phase)
        except Exception:
            pass

    def set_preview_caption(self, text: str):
        """Update the small caption under the preview image."""
        if self.preview_caption is None:
            return
        try:
            if self.winfo_exists():
                self.preview_caption.configure(text=text or "")
        except Exception:
            pass

    def set_preview_path(self, path: str | None):
        """Start or retarget preview JPEG polling (source image for current file)."""
        if not self._show_preview or self.preview_label is None:
            return
        self._preview_path = path
        self._preview_mtime = 0.0
        if path and not self._preview_polling:
            self._preview_polling = True
            self._poll_preview()
        # Immediate load when the host just rewrote the same path.
        if path:
            try:
                self._preview_mtime = 0.0
                self._load_preview_image(path)
                if os.path.isfile(path):
                    self._preview_mtime = os.path.getmtime(path)
            except OSError:
                pass

    def stop_preview_polling(self):
        self._preview_polling = False
        aid = self._preview_poll_after
        self._preview_poll_after = None
        if aid is not None:
            try:
                self.after_cancel(aid)
            except Exception:
                pass

    def _poll_preview(self):
        if not self._preview_polling:
            return
        try:
            if not self.winfo_exists():
                self._preview_polling = False
                return
        except Exception:
            self._preview_polling = False
            return

        path = self._preview_path
        try:
            if path and os.path.isfile(path):
                mtime = os.path.getmtime(path)
                if mtime > self._preview_mtime:
                    self._preview_mtime = mtime
                    self._load_preview_image(path)
        except OSError:
            pass

        try:
            self._preview_poll_after = self.after(500, self._poll_preview)
        except Exception:
            self._preview_polling = False

    def _load_preview_image(self, path: str):
        """
        Display the preview JPEG in the preview pane.

        SeedVR previews are a 1:1 center crop at pane size. BiRefNet previews are
        letterboxed to the pane; if the file is larger, fit-to-frame is used when
        ``preview_fit`` is enabled.
        """
        if self.preview_label is None:
            return
        try:
            from PIL import Image

            with open(path, "rb") as f:
                with Image.open(f) as img:
                    img_copy = img.convert("RGB").copy()

            pane_w, pane_h = 480, 270
            w, h = img_copy.size

            if self._preview_fit and (w != pane_w or h != pane_h):
                from birefnet_preview_hook import fit_image_to_preview

                img_copy = fit_image_to_preview(img_copy, pane_w=pane_w, pane_h=pane_h)
                w, h = img_copy.size
            elif not self._preview_fit and (w > pane_w or h > pane_h):
                x0 = max(0, (w - pane_w) // 2)
                y0 = max(0, (h - pane_h) // 2)
                img_copy = img_copy.crop(
                    (x0, y0, min(w, x0 + pane_w), min(h, y0 + pane_h))
                )
                w, h = img_copy.size

            photo = ctk.CTkImage(
                light_image=img_copy,
                dark_image=img_copy,
                size=(w, h),
            )
            self._preview_image = photo  # keep ref
            self.preview_label.configure(image=photo, text="")
        except Exception:
            pass

    def close(self):
        self.stop_preview_polling()
        try:
            if self._indeterminate:
                self.progress.stop()
        except Exception:
            pass
        try:
            self.grab_release()
        except Exception:
            pass
        try:
            if self.winfo_exists():
                self.destroy()
        except Exception:
            pass


def open_file_op_progress_dialog(
    parent,
    title: str,
    total: int,
    action_label: str = "Working",
    *,
    topmost: bool = True,
    show_preview: bool = False,
    preview_fit: bool = False,
) -> FileOpProgressDialog:
    """Create and show a modal file-operation progress dialog."""
    dialog = FileOpProgressDialog(
        parent,
        title,
        total,
        action_label=action_label,
        topmost=topmost,
        show_preview=show_preview,
        preview_fit=preview_fit,
    )
    dialog.show()
    return dialog


def get_conflict_rename_path(dst_path: str) -> str:
    """Return a non-existing sibling path for a conflict target."""
    directory = os.path.dirname(dst_path)
    name = os.path.basename(dst_path)
    if os.path.isdir(dst_path):
        stem, ext = name, ""
    else:
        stem, ext = os.path.splitext(name)

    counter = 1
    while True:
        candidate = os.path.join(directory, f"{stem} ({counter}){ext}")
        if not os.path.exists(candidate):
            return candidate
        counter += 1




def add_hover_effect(widget):
    widget.bind("<Enter>", lambda e: widget.configure(font=("Helvetica", 14, "underline")))
    widget.bind("<Leave>", lambda e: widget.configure(font=("Helvetica", 14)))
    



def setup_menu(app):
    app.menu_bar = ctk.CTkFrame(app, fg_color=app.BackroundColor, height=28)
    app.menu_bar.pack(side="top", fill="x")

    # --- File Menu ---
    app._file_menu = build_file_menu(app, app.menu_bar)
    
    app.file_button = ctk.CTkLabel(
        app.menu_bar,
        text="File",
        text_color=app.thumb_TextColor,
        font=("Helvetica", 14),
        cursor="hand2"
    )
    app.file_button.pack(side="left", padx=10, pady=2)
    app.file_button.bind("<Button-1>", lambda e: app._file_menu.tk_popup(
        app.file_button.winfo_rootx(), 
        app.file_button.winfo_rooty() + app.file_button.winfo_height()
    ))

    # --- View Menu ---
    app._view_menu = build_view_menu(app)
    
    app.view_button = ctk.CTkLabel(
        app.menu_bar,
        text="View",
        text_color=app.thumb_TextColor,
        font=("Helvetica", 14),
        cursor="hand2"
    )
    app.view_button.pack(side="left", padx=10, pady=2)
    app.view_button.bind("<Button-1>", lambda e: app._view_menu.tk_popup(
        app.view_button.winfo_rootx(), 
        app.view_button.winfo_rooty() + app.view_button.winfo_height()
    ))

    # --- Edit Menu (rebuild on open so Paste / selection handlers stay fresh) ---
    app._edit_menu = build_edit_menu(app)

    app.edit_button = ctk.CTkLabel(
        app.menu_bar,
        text="Edit",
        text_color=app.thumb_TextColor,
        font=("Helvetica", 14),
        cursor="hand2"
    )
    app.edit_button.pack(side="left", padx=10, pady=2)

    def _popup_edit_menu(_event=None):
        app._edit_menu = build_edit_menu(app)
        app._edit_menu.tk_popup(
            app.edit_button.winfo_rootx(),
            app.edit_button.winfo_rooty() + app.edit_button.winfo_height(),
        )

    app.edit_button.bind("<Button-1>", _popup_edit_menu)

    # --- Rating Menu ---
    app._rating_menu = build_rating_menu(app)

    app.rating_button = ctk.CTkLabel(
        app.menu_bar,
        text="Rating",
        text_color=app.thumb_TextColor,
        font=("Helvetica", 14),
        cursor="hand2"
    )
    app.rating_button.pack(side="left", padx=10, pady=2)
    app.rating_button.bind("<Button-1>", lambda e: app._rating_menu.tk_popup(
        app.rating_button.winfo_rootx(), 
        app.rating_button.winfo_rooty() + app.rating_button.winfo_height()
    ))

    # --- Favorites Menu (pinned folder locations) ---
    app._favorites_menu = build_favorites_menu(app)
    app.favorites_button = ctk.CTkLabel(
        app.menu_bar,
        text="Favorites",
        text_color=app.thumb_TextColor,
        font=("Helvetica", 14),
        cursor="hand2",
    )
    app.favorites_button.pack(side="left", padx=10, pady=2)
    app.favorites_button.bind(
        "<Button-1>",
        lambda e: (
            rebuild_favorites_menu(app),
            app._favorites_menu.tk_popup(
                app.favorites_button.winfo_rootx(),
                app.favorites_button.winfo_rooty() + app.favorites_button.winfo_height(),
            ),
        ),
    )

    # --- Help Menu ---
    app._help_menu = build_help_menu(app)
    app.help_button = ctk.CTkLabel(
        app.menu_bar,
        text="Help",
        text_color=app.thumb_TextColor,
        font=("Helvetica", 14),
        cursor="hand2"
    )
    app.help_button.pack(side="left", padx=10, pady=2)
    app.help_button.bind("<Button-1>", lambda e: app._help_menu.tk_popup(
        app.help_button.winfo_rootx(),
        app.help_button.winfo_rooty() + app.help_button.winfo_height()
    ))



def show_hotkeys_window(app):
    """
    Displays a read-only table of current hotkeys (grouped by category).
    Uses ``app.hotkeys_map`` when set, otherwise defaults from ``hotkeys.DEFAULT_HOTKEYS``.
    """
    current_hotkeys = getattr(app, "hotkeys_map", None) or {}
    hm = {**DEFAULT_HOTKEYS, **current_hotkeys}
    if not hm:
        logging.warning("Hotkeys map empty.")
        return

    if hasattr(app, 'hotkeys_window') and app.hotkeys_window is not None and app.hotkeys_window.winfo_exists():
        app.hotkeys_window.focus()
        return

    hk_window = ctk.CTkToplevel(app)
    hk_window.title("Keyboard Shortcuts")
    hk_window.geometry("620x680")
    hk_window.attributes('-topmost', True) 
    
    app.hotkeys_window = hk_window

    ctk.CTkLabel(hk_window, text="Keyboard Shortcuts", font=("Helvetica", 18, "bold")).pack(pady=(15, 6))
    ctk.CTkLabel(
        hk_window,
        text="Context menus show the same keys where applicable.",
        font=("Helvetica", 11),
        text_color="gray70",
    ).pack(pady=(0, 8))

    filter_var = tk.StringVar()
    filter_frame = ctk.CTkFrame(hk_window, fg_color="transparent")
    filter_frame.pack(fill="x", padx=12, pady=(0, 6))
    ctk.CTkLabel(filter_frame, text="Filter:", anchor="w").pack(side="left", padx=(0, 8))
    filter_entry = ctk.CTkEntry(
        filter_frame,
        textvariable=filter_var,
        placeholder_text="Type action or key...",
        height=30,
    )
    filter_entry.pack(side="left", fill="x", expand=True)

    scroll_frame = ctk.CTkScrollableFrame(hk_window)
    scroll_frame.pack(fill="both", expand=True, padx=10, pady=10)

    sections = iter_help_sections(hm)

    def render_shortcuts(*_):
        for child in scroll_frame.winfo_children():
            child.destroy()

        needle = filter_var.get().strip().casefold()
        row = 0
        visible_count = 0

        for section_title, items in sections:
            visible_items = []
            for action, seq in items:
                readable_action = action_label(action)
                readable_key = format_accelerator_menu(seq) if isinstance(seq, str) else str(seq)
                searchable_text = f"{section_title} {readable_action} {readable_key} {action} {seq}".casefold()
                if not needle or needle in searchable_text:
                    visible_items.append((readable_action, readable_key))

            if not visible_items:
                continue

            ctk.CTkLabel(
                scroll_frame,
                text=section_title,
                font=("Helvetica", 13, "bold"),
                anchor="w",
            ).grid(row=row, column=0, columnspan=2, sticky="ew", padx=8, pady=(14, 6))
            row += 1

            for readable_action, readable_key in visible_items:
                ctk.CTkLabel(scroll_frame, text=readable_action, anchor="w").grid(
                    row=row, column=0, sticky="w", padx=14, pady=4
                )
                key_label = ctk.CTkLabel(
                    scroll_frame,
                    text=f" {readable_key} ",
                    font=("Consolas", 12, "bold"),
                    fg_color="#3a3a3a",
                    corner_radius=4,
                )
                key_label.grid(row=row, column=1, sticky="e", padx=10, pady=4)
                row += 1
                visible_count += 1

        if visible_count == 0:
            ctk.CTkLabel(
                scroll_frame,
                text="No shortcuts match the current filter.",
                text_color="gray70",
                anchor="center",
            ).grid(row=0, column=0, columnspan=2, sticky="ew", padx=10, pady=30)

        scroll_frame.grid_columnconfigure(0, weight=1)
        scroll_frame.grid_columnconfigure(1, weight=0)

    filter_var.trace_add("write", render_shortcuts)
    render_shortcuts()

    def clear_filter_or_close(_event=None):
        if filter_var.get():
            filter_var.set("")
            return "break"
        close_win()
        return "break"

    filter_entry.bind("<Escape>", clear_filter_or_close)

    def focus_filter(_event=None):
        filter_entry.focus_set()
        return "break"

    hk_window.bind("<Control-f>", focus_filter)

    def close_win():
        app.hotkeys_window = None
        hk_window.destroy()

    hk_window.protocol("WM_DELETE_WINDOW", close_win)
    ctk.CTkButton(hk_window, text="Close", command=close_win).pack(pady=15)
    filter_entry.focus_set()


# Helper: Show menu below button
def show_menu_popup(app, menu, widget):
    x = widget.winfo_rootx()
    y = widget.winfo_rooty() + widget.winfo_height()
    menu.tk_popup(x, y)


def build_file_menu(app, *_):
    file_menu = create_menu(app, app)
    file_menu.add_command(
        label="Batch Convert / Rename...",
        command=app.open_batch_convert_dialog,
    )
    # Defer Save As past menu grab release so Windows does not stall the dialog.
    file_menu.add_command(
        label="Export File List...",
        command=lambda: app.after(1, app.export_file_list),
    )
    file_menu.add_separator()
    file_menu.add_command(label="Exit program", command=app.exit_program)
    return file_menu





# VIEW MENU

def build_view_menu(app):
    view_menu = create_menu(app, app)

    view_menu.add_command(label="Show Playlist", command=app.Open_playlist)
    
    if not hasattr(app, "wide_folders_check_var"):
        app.wide_folders_check_var = tk.BooleanVar(value=(app.folder_view_mode.get() == "Wide"))
    view_menu.add_checkbutton(label="Show Wide Folders",
                              variable=app.wide_folders_check_var)

    _acc_ip = menu_accel(DEFAULT_HOTKEYS, "toggle_info_panel")
    _ip_opts = {
        "label": "Show Info Panel",
        "variable": tk.BooleanVar(value=True),
        "command": lambda: app.toggle_infopanel_menu(from_view_menu=True),
    }
    if _acc_ip:
        _ip_opts["accelerator"] = _acc_ip
    app.show_infopanel_var = _ip_opts["variable"]
    view_menu.add_checkbutton(**_ip_opts)

    _acc_tl = menu_accel(DEFAULT_HOTKEYS, "toggle_timeline")
    _tl_opts = {
        "label": "Show Timeline Widget",
        "variable": tk.BooleanVar(value=True),
        "command": lambda: app.toggle_timeline_menu(from_view_menu=True),
    }
    if _acc_tl:
        _tl_opts["accelerator"] = _acc_tl
    app.show_timeline_var = _tl_opts["variable"]
    view_menu.add_checkbutton(**_tl_opts)

    if not hasattr(app, "captions_mode_enabled_var"):
        app.captions_mode_enabled_var = ctk.BooleanVar(value=False)
    view_menu.add_checkbutton(
        label="Enable Captions and Prompt Preview",
        variable=app.captions_mode_enabled_var,
        command=lambda: app.set_captions_mode_enabled(
            app.captions_mode_enabled_var.get(),
            save_prefs=True,
        ),
    )

    thumbnail_size_menu = create_menu(app, view_menu)
    for size in ["160x120", "240x180", "320x240", "400x300", "480x360"]:
        thumbnail_size_menu.add_radiobutton(label=size, variable=app.thumbnail_size_option, value=size,
                                            command=lambda s=size: app.change_thumbnail_size(s))
    view_menu.add_cascade(label="Thumbnail Size", menu=thumbnail_size_menu)

    wide_folder_size_menu = create_menu(app, view_menu)
    for size in [ "280x120", "320x160", "380x240", "400x320", "480x360"]:
        wide_folder_size_menu.add_radiobutton(label=size, variable=app.widefolder_size, value=size,
                                              command=lambda s=size: app.change_wide_folder_size(s))
    view_menu.add_cascade(label="Wide Folder Size", menu=wide_folder_size_menu)

    wide_folder_columns_menu = create_menu(app, view_menu)
    for num in range(1, 5):
        wide_folder_columns_menu.add_radiobutton(label=f"{num} Columns",
                                                 command=lambda n=num: app.set_wide_folder_columns(n))
    view_menu.add_cascade(label="Wide Folder Columns", menu=wide_folder_columns_menu)

    if not hasattr(app, "wide_folder_preview_count_var"):
        app.wide_folder_preview_count_var = tk.IntVar(
            value=int(getattr(app, "vg_wide_preview_count", 5) or 5)
        )
    wide_folder_slots_menu = create_menu(app, view_menu)
    for num in (3, 4, 5, 6, 7, 8):
        wide_folder_slots_menu.add_radiobutton(
            label=f"{num} Slots",
            variable=app.wide_folder_preview_count_var,
            value=num,
            command=lambda n=num: app.set_wide_folder_preview_count(n),
        )
    view_menu.add_cascade(label="Wide Folder Preview Slots", menu=wide_folder_slots_menu)

    # --- "Show for files" Submenu ---
    show_for_files_menu = create_menu(app, view_menu)
    view_menu.add_cascade(label="Show for files by", menu=show_for_files_menu)
    show_for_files_menu.configure(selectcolor='white')

    # --- Checkbutton Options for File Info ---
    app.file_info_options = [
        ("All Fields", "all_fields"),
        ("Name", "name"),
        ("Path", "path"),
        ("Duration", "duration"),
        ("File Size", "file_size"),
        ("Date/Time", "date_time"),
        ("Dimensions", "dimensions"),
        ("Keywords", "keywords"),
    ]
    app.file_info_vars = {}

    default_vals = {
        "name": ctk.BooleanVar(value=True),
        "duration": ctk.BooleanVar(value=True),
        "file_size": ctk.BooleanVar(value=False),
        "date_time": ctk.BooleanVar(value=False),
        "dimensions": ctk.BooleanVar(value=False),
        "keywords": ctk.BooleanVar(value=True)
    }

    for label, option in app.file_info_options:
        var = default_vals.get(option, ctk.BooleanVar(value=False))
        command = app.toggle_all_fields if option == "all_fields" else app.sync_all_fields_checkbox
        show_for_files_menu.add_checkbutton(label=label, variable=var, command=command)
        app.file_info_vars[option] = var

    return view_menu



def _edit_primary_path(app):
    """First path from current thumbnail selection, or None."""
    thumbs = getattr(app, "selected_thumbnails", None) or []
    if not thumbs:
        return None
    try:
        return thumbs[0][0]
    except (IndexError, TypeError):
        return None


def _edit_need_selection(app, title="Edit"):
    path = _edit_primary_path(app)
    if not path:
        messagebox.showinfo(
            title,
            "Select one or more thumbnails first.",
            parent=app,
        )
        return None
    return path


def _edit_need_image(app, title="Image"):
    path = _edit_need_selection(app, title)
    if not path:
        return None
    if not str(path).lower().endswith(IMAGE_FORMATS):
        messagebox.showinfo(title, "Select an image thumbnail first.", parent=app)
        return None
    return path


def _edit_need_video(app, title="Video"):
    path = _edit_need_selection(app, title)
    if not path:
        return None
    if not str(path).lower().endswith(VIDEO_FORMATS):
        messagebox.showinfo(title, "Select a video thumbnail first.", parent=app)
        return None
    return path


def _edit_add_accel(opts: dict, hotkeys, action: str) -> dict:
    acc = menu_accel(hotkeys, action)
    if acc:
        opts["accelerator"] = acc
    return opts


def build_edit_menu(app):
    """Edit: full thumbnail RMB parity + app settings."""
    edit_menu = create_menu(app, app)
    _hk = getattr(app, "hotkeys_map", None) or DEFAULT_HOTKEYS

    def _open_selection():
        path = _edit_need_selection(app, "Open")
        if not path:
            return
        lower = path.lower()
        if lower.endswith(VIDEO_FORMATS) and hasattr(app, "play_video_selection"):
            app.play_video_selection(path)
        elif lower.endswith(IMAGE_FORMATS) and hasattr(app, "open_image_viewer"):
            app.open_image_viewer(path, os.path.basename(path))
        else:
            try:
                os.startfile(path)
            except Exception as exc:
                messagebox.showerror("Open", f"Could not open file:\n{exc}", parent=app)

    def _image_crop():
        path = _edit_need_image(app, "Crop")
        if path and hasattr(app, "start_image_crop_from_grid"):
            app.start_image_crop_from_grid(path)

    def _image_resize():
        path = _edit_need_image(app, "Resize")
        if path and hasattr(app, "start_image_resize_from_grid"):
            app.start_image_resize_from_grid(path)

    def _image_canvas():
        path = _edit_need_image(app, "Canvas Size")
        if path and hasattr(app, "start_image_canvas_size_from_grid"):
            app.start_image_canvas_size_from_grid(path)

    def _image_transform(op: str, title: str):
        path = _edit_need_image(app, title)
        if path and hasattr(app, "start_image_transform_from_grid"):
            app.start_image_transform_from_grid(path, op)

    def _compare_images():
        if not getattr(app, "selected_thumbnails", None):
            messagebox.showinfo(
                "Compare Images",
                "Select at least two images to compare.",
                parent=app,
            )
            return
        if not hasattr(app, "selected_image_paths_for_compare"):
            return
        paths = app.selected_image_paths_for_compare(None)
        if len(paths) < 2:
            messagebox.showinfo(
                "Compare Images",
                "Select at least two images to compare.",
                parent=app,
            )
            return
        app.open_image_compare(paths)

    def _batch_convert():
        path = _edit_primary_path(app)
        if hasattr(app, "open_batch_convert_dialog"):
            app.open_batch_convert_dialog(path)

    def _convert_video():
        path = _edit_need_video(app, "Convert Video")
        if not path or not hasattr(app, "open_convert_video_dialog"):
            return
        paths = (
            app.selected_video_paths_for_convert(path)
            if hasattr(app, "selected_video_paths_for_convert")
            else [path]
        )
        app.open_convert_video_dialog(paths or [path])

    def _crop_video():
        path = _edit_need_video(app, "Crop Video")
        if path and hasattr(app, "open_video_crop_dialog"):
            app.open_video_crop_dialog(path)

    def _compare_videos():
        if not getattr(app, "selected_thumbnails", None):
            messagebox.showinfo(
                "Compare Videos",
                "Select at least two videos to compare.",
                parent=app,
            )
            return
        if not hasattr(app, "selected_video_paths_for_compare"):
            return
        paths = app.selected_video_paths_for_compare(None)
        if len(paths) < 2:
            messagebox.showinfo(
                "Compare Videos",
                "Select at least two videos to compare.",
                parent=app,
            )
            return
        app.open_video_compare(paths)

    def _merge_videos():
        if not getattr(app, "selected_thumbnails", None):
            messagebox.showinfo(
                "Merge Videos",
                "Select at least two videos to merge.",
                parent=app,
            )
            return
        if not hasattr(app, "selected_video_paths_for_merge"):
            return
        # Menu has no RMB target — use full video selection (≥2).
        paths = [
            p
            for p, _, _ in (getattr(app, "selected_thumbnails", None) or [])
            if p and os.path.isfile(p) and str(p).lower().endswith(VIDEO_FORMATS)
        ]
        # de-dupe preserve order
        seen = set()
        uniq = []
        for p in paths:
            key = os.path.normcase(os.path.normpath(p))
            if key in seen:
                continue
            seen.add(key)
            uniq.append(os.path.normpath(p))
        if len(uniq) < 2:
            messagebox.showinfo(
                "Merge Videos",
                "Select at least two videos to merge.",
                parent=app,
            )
            return
        app.open_merge_videos_dialog(uniq)

    def _upscale():
        if hasattr(app, "open_upscale_dialog"):
            app.open_upscale_dialog()
        else:
            messagebox.showinfo("Upscale", "Upscale is not available.")

    def _fast_upscale():
        if hasattr(app, "open_fast_upscale_dialog"):
            app.open_fast_upscale_dialog()
        else:
            messagebox.showinfo("Upscale", "Upscale is not available.")

    def _topaz_upscale():
        if hasattr(app, "open_topaz_upscale_dialog"):
            app.open_topaz_upscale_dialog()
        else:
            messagebox.showinfo("Photo AI", "Photo AI upscale is not available.")

    def _rife():
        if hasattr(app, "open_rife_dialog"):
            app.open_rife_dialog()
        else:
            messagebox.showinfo("RIFE", "RIFE is not available.")

    def _remove_bg():
        if hasattr(app, "open_birefnet_dialog"):
            app.open_birefnet_dialog()
        else:
            messagebox.showinfo(
                "Remove Background",
                "Remove Background is not available.",
            )

    def _keywords():
        path = _edit_need_selection(app, "Keywords")
        if path and hasattr(app, "open_keyword_window"):
            app.open_keyword_window(path)

    def _remove_keywords():
        path = _edit_need_selection(app, "Keywords")
        if path and hasattr(app, "open_remove_keyword_window"):
            app.open_remove_keyword_window(path)

    def _playlist(existing=True):
        if not getattr(app, "selected_thumbnails", None):
            messagebox.showinfo(
                "Playlist",
                "Select one or more thumbnails first.",
                parent=app,
            )
            return
        if hasattr(app, "add_selected_to_playlist"):
            app.add_selected_to_playlist(new_playlist=not existing)

    def _auto_tag():
        if hasattr(app, "auto_tag_selected_items"):
            app.auto_tag_selected_items()

    def _refresh_thumbs():
        if not getattr(app, "selected_thumbnails", None):
            messagebox.showinfo(
                "Refresh Thumbnail",
                "Select one or more thumbnails first.",
                parent=app,
            )
            return
        if hasattr(app, "refresh_selected_thumbnails"):
            app.refresh_selected_thumbnails()

    def _rename():
        path = _edit_need_selection(app, "Rename")
        if path and hasattr(app, "rename_item"):
            app.rename_item(path)

    def _delete():
        path = _edit_need_selection(app, "Delete")
        if not path or not hasattr(app, "confirm_delete_item"):
            return
        if hasattr(app, "paths_for_file_action_context"):
            paths = app.paths_for_file_action_context(path)
        else:
            paths = [p for p, _, _ in (getattr(app, "selected_thumbnails", None) or [])]
        app.confirm_delete_item(paths=paths or [path])

    def _copy(cut=False):
        path = _edit_need_selection(app, "Cut" if cut else "Copy")
        if path and hasattr(app, "copy_thumb_paths_to_clipboard"):
            app.copy_thumb_paths_to_clipboard(path, cut=cut)

    def _copy_path():
        path = _edit_need_selection(app, "Copy path")
        if path and hasattr(app, "copy_full_file_path_as_text"):
            app.copy_full_file_path_as_text(path)

    # --- Open ---
    edit_menu.add_command(label="Open", command=_open_selection)
    edit_menu.add_separator()

    # --- Image ---
    edit_menu.add_command(
        **_edit_add_accel({"label": "Crop…", "command": _image_crop}, _hk, "image_crop")
    )
    edit_menu.add_command(
        **_edit_add_accel(
            {"label": "Resize…", "command": _image_resize}, _hk, "image_resize"
        )
    )
    edit_menu.add_command(label="Canvas Size…", command=_image_canvas)
    edit_menu.add_command(
        **_edit_add_accel(
            {
                "label": "Rotate Left",
                "command": lambda: _image_transform("rotate_left", "Rotate Left"),
            },
            _hk,
            "image_rotate_left",
        )
    )
    edit_menu.add_command(
        **_edit_add_accel(
            {
                "label": "Rotate Right",
                "command": lambda: _image_transform("rotate_right", "Rotate Right"),
            },
            _hk,
            "image_rotate_right",
        )
    )
    edit_menu.add_command(
        **_edit_add_accel(
            {
                "label": "Flip Horizontal",
                "command": lambda: _image_transform("flip_h", "Flip Horizontal"),
            },
            _hk,
            "image_flip_h",
        )
    )
    edit_menu.add_command(
        **_edit_add_accel(
            {
                "label": "Flip Vertical",
                "command": lambda: _image_transform("flip_v", "Flip Vertical"),
            },
            _hk,
            "image_flip_v",
        )
    )
    edit_menu.add_command(
        **_edit_add_accel(
            {"label": "Compare Images…", "command": _compare_images},
            _hk,
            "image_compare",
        )
    )
    edit_menu.add_command(label="Batch Convert / Rename…", command=_batch_convert)
    edit_menu.add_separator()

    # --- Video ---
    edit_menu.add_command(label="Convert Video…", command=_convert_video)
    edit_menu.add_command(label="Crop Video…", command=_crop_video)
    edit_menu.add_command(
        **_edit_add_accel(
            {"label": "Compare Videos…", "command": _compare_videos},
            _hk,
            "image_compare",
        )
    )
    edit_menu.add_command(label="Merge Videos…", command=_merge_videos)
    edit_menu.add_separator()

    # --- AI ---
    # Upscale… + presets first; SeedVR / Photo AI below a final separator.
    upscale_menu = tk.Menu(edit_menu, tearoff=0)
    upscale_menu.add_command(
        **_edit_add_accel(
            {"label": "Upscale…", "command": _fast_upscale}, _hk, "fast_upscale"
        )
    )
    if hasattr(app, "add_upscale_favorites_to_menu"):
        try:
            app.add_upscale_favorites_to_menu(
                upscale_menu, backends=("spandrel", "topaz")
            )
        except Exception:
            pass
    upscale_menu.add_separator()
    upscale_menu.add_command(
        **_edit_add_accel(
            {"label": "SeedVR 2…", "command": _upscale}, _hk, "seedvr_upscale"
        )
    )
    _topaz_ready = False
    try:
        from topaz_config import runtime_status as _topaz_rt

        _topaz_ready = bool(_topaz_rt().get("ready"))
    except Exception:
        _topaz_ready = False
    upscale_menu.add_command(
        label="Photo AI…",
        command=_topaz_upscale,
        state=("normal" if _topaz_ready else "disabled"),
    )
    edit_menu.add_cascade(label="Upscale", menu=upscale_menu)
    edit_menu.add_command(
        **_edit_add_accel(
            {"label": "RIFE Interpolate…", "command": _rife}, _hk, "rife_interpolate"
        )
    )
    edit_menu.add_command(
        **_edit_add_accel(
            {"label": "Remove Background…", "command": _remove_bg},
            _hk,
            "remove_background",
        )
    )
    edit_menu.add_separator()

    # --- Tags / playlist / refresh ---
    edit_menu.add_command(
        **_edit_add_accel(
            {"label": "Add Keywords", "command": _keywords}, _hk, "keywords"
        )
    )
    edit_menu.add_command(label="Remove Keywords", command=_remove_keywords)
    edit_menu.add_command(
        **_edit_add_accel(
            {"label": "Add to Existing Playlist", "command": lambda: _playlist(True)},
            _hk,
            "add_to_playlist",
        )
    )
    edit_menu.add_command(
        **_edit_add_accel(
            {"label": "Add to New Playlist", "command": lambda: _playlist(False)},
            _hk,
            "new_playlist",
        )
    )
    edit_menu.add_command(
        **_edit_add_accel(
            {"label": "Auto Tag", "command": _auto_tag}, _hk, "auto_tag"
        )
    )
    edit_menu.add_command(label="Refresh Thumbnail", command=_refresh_thumbs)
    edit_menu.add_separator()

    # --- File ops / clipboard ---
    _rn = {"label": "Rename", "command": _rename}
    _rn_acc = rename_accelerators_label(_hk)
    if _rn_acc:
        _rn["accelerator"] = _rn_acc
    edit_menu.add_command(**_rn)
    edit_menu.add_command(
        **_edit_add_accel({"label": "Delete", "command": _delete}, _hk, "delete")
    )
    edit_menu.add_command(
        **_edit_add_accel(
            {"label": "Copy", "command": lambda: _copy(False)},
            _hk,
            "files_clipboard_copy",
        )
    )
    edit_menu.add_command(label="Copy full file path", command=_copy_path)
    edit_menu.add_command(
        **_edit_add_accel(
            {"label": "Cut", "command": lambda: _copy(True)},
            _hk,
            "files_clipboard_cut",
        )
    )
    if hasattr(app, "add_clipboard_paste_cascade"):
        app.add_clipboard_paste_cascade(
            edit_menu, getattr(app, "current_directory", None)
        )
    edit_menu.add_separator()

    # --- Virtual Library ---
    try:
        virtual_libraries = list(load_virtual_folders()["virtual_folders"].keys())
    except Exception:
        virtual_libraries = []
    add_vl = create_menu(app, edit_menu)
    for name in virtual_libraries:
        add_vl.add_command(
            label=name,
            command=lambda n=name: (
                app.add_to_virtual_library(
                    getattr(app, "selected_thumbnails", None) or [], n
                )
                if hasattr(app, "add_to_virtual_library")
                else None
            ),
        )
    if virtual_libraries:
        add_vl.add_separator()
    if hasattr(app, "create_virtual_library"):
        add_vl.add_command(
            label="Create New Virtual Library",
            command=app.create_virtual_library,
        )
    edit_menu.add_cascade(label="Add to Virtual Library", menu=add_vl)

    active_vl = None
    cd = getattr(app, "current_directory", None)
    if isinstance(cd, str) and cd.startswith("virtual_library://"):
        active_vl = cd.split("://", 1)[1].strip() or None
        if active_vl and active_vl not in virtual_libraries:
            active_vl = None
    if active_vl and hasattr(app, "remove_from_virtual_library"):
        edit_menu.add_command(
            label=f"Remove from Virtual Library ({active_vl})",
            command=lambda n=active_vl: app.remove_from_virtual_library(
                getattr(app, "selected_thumbnails", None) or [], n
            ),
        )
    else:
        edit_menu.add_command(
            label="Remove from Virtual Library",
            state=tk.DISABLED,
        )
    edit_menu.add_separator()

    # --- App ---
    edit_menu.add_command(
        **_edit_add_accel(
            {"label": "Search...", "command": app.open_search_window},
            _hk,
            "search",
        )
    )
    edit_menu.add_separator()
    edit_menu.add_command(label="Keyboard Shortcuts", command=app.open_hotkeys_window)
    edit_menu.add_command(label="Optimize database", command=app.optimize_database)
    edit_menu.add_command(
        **_edit_add_accel(
            {"label": "Preferences", "command": app.open_preferences_window},
            _hk,
            "open_preferences",
        )
    )

    plugins_menu = create_menu(app, edit_menu)
    plugins_menu.add_command(
        label="AutoTag Settings...",
        command=app.open_autotag_settings_window,
    )
    edit_menu.add_cascade(label="Plugins", menu=plugins_menu)
    app.plugins_menu = plugins_menu

    return edit_menu


def build_help_menu(app):
    help_menu = create_menu(app, app)
    help_menu.add_command(label="Help", command=lambda: open_help_page(app))
    _log_acc = menu_accel(DEFAULT_HOTKEYS, "toggle_log") or "F12"
    help_menu.add_command(
        label="Show Debug Console",
        command=app.toggle_log_window,
        accelerator=_log_acc,
    )
    help_menu.add_command(label="About", command=lambda: show_about_window(app))
    return help_menu


def open_help_page(app):
    url = getattr(app, "help_url", "https://github.com/saffmila/vibe-player")
    try:
        webbrowser.open(url, new=2)
    except Exception as e:
        logging.info(f"[HELP] Failed to open URL: {e}")


def show_about_window(app):
    if hasattr(app, 'about_window') and app.about_window is not None and app.about_window.winfo_exists():
        app.about_window.focus()
        return

    about_window = ctk.CTkToplevel(app)
    app.about_window = about_window
    about_window.title("About Vibe Player")
    about_window.geometry("640x740")
    about_window.attributes('-topmost', True)

    def _close_about():
        app.about_window = None
        about_window.destroy()

    about_window.protocol("WM_DELETE_WINDOW", _close_about)

    ACCENT = "#4A9EFF"        # blue for titles / section headers / links
    ACCENT_HOVER = "#7FBEFF"  # lighter blue on hover
    BODY = "#E8E8E8"          # light/white body text
    MUTED = "#9AA0A6"         # subtle (version, copyright)

    APP_NAME = "Vibe Video Player"
    APP_VERSION = "1.0"
    coffee_url = getattr(app, "coffee_url", "https://buymeacoffee.com/saffmila")
    github_url = getattr(app, "help_url", "https://github.com/saffmila/vibe-player")

    def _collect_system_info():
        lines = [f"{APP_NAME} {APP_VERSION}"]
        try:
            lines.append(f"OS: {platform.platform()}")
        except Exception:
            pass
        try:
            lines.append(f"Python: {platform.python_version()}")
        except Exception:
            pass
        try:
            lines.append(f"CustomTkinter: {getattr(ctk, '__version__', 'unknown')}")
        except Exception:
            pass
        try:
            import vlc  # type: ignore
            ver = vlc.libvlc_get_version()
            if isinstance(ver, bytes):
                ver = ver.decode("utf-8", "ignore")
            lines.append(f"VLC: {ver}")
        except Exception:
            pass
        return "\n".join(lines)

    def _copy_system_info():
        try:
            about_window.clipboard_clear()
            about_window.clipboard_append(_collect_system_info())
            copy_btn.configure(text="Copied!")
            about_window.after(1500, lambda: copy_btn.winfo_exists() and copy_btn.configure(text="Copy System Info"))
        except Exception as e:
            logging.info(f"[ABOUT] Failed to copy system info: {e}")

    # --- Bottom: copyright + action bar (pinned, so they stay visible) ---
    ctk.CTkLabel(
        about_window,
        text=f"\u00a9 2026 Milan Saffek  \u00b7  Open Source  \u00b7  Built with passion",
        font=ctk.CTkFont(size=11), text_color=MUTED,
    ).pack(side="bottom", pady=(0, 12))

    ctk.CTkButton(
        about_window, text="Close", command=_close_about, width=140
    ).pack(side="bottom", pady=(0, 6))

    btns = ctk.CTkFrame(about_window, fg_color="transparent")
    btns.pack(side="bottom", pady=(8, 4))
    ctk.CTkButton(
        btns, text="Buy Me a Coffee", width=150,
        command=lambda: webbrowser.open(coffee_url, new=2)
    ).pack(side="left", padx=6)
    ctk.CTkButton(
        btns, text="Open GitHub", width=130,
        command=lambda: webbrowser.open(github_url, new=2)
    ).pack(side="left", padx=6)
    copy_btn = ctk.CTkButton(
        btns, text="Copy System Info", width=150,
        fg_color="transparent", border_width=1, command=_copy_system_info
    )
    copy_btn.pack(side="left", padx=6)

    # --- Main content ---
    frame = ctk.CTkFrame(about_window, fg_color="transparent")
    frame.pack(fill="both", expand=True, padx=20, pady=(18, 6))

    def _divider():
        ctk.CTkFrame(frame, height=1, fg_color="#3A3A3A").pack(fill="x", padx=50, pady=9)

    def _section(title, body, body_bold=False):
        ctk.CTkLabel(
            frame, text=title,
            font=ctk.CTkFont(size=15, weight="bold"), text_color=ACCENT,
        ).pack(pady=(2, 3))
        ctk.CTkLabel(
            frame, text=body, justify="center", wraplength=540,
            font=ctk.CTkFont(size=13, weight="bold" if body_bold else "normal"),
            text_color=BODY,
        ).pack(pady=(0, 2))

    # Header: logo + title + version (with build month) + author (accent blue)
    icon_dir = os.path.join(getattr(app, "default_directory", "."), "icons")
    logo_image = None
    for _name in ("vibe_player.png", "vibe_player.ico"):
        _p = os.path.join(icon_dir, _name)
        if os.path.exists(_p):
            try:
                _img = Image.open(_p).convert("RGBA")
                logo_image = ctk.CTkImage(light_image=_img, dark_image=_img, size=(72, 72))
                break
            except Exception as e:
                logging.info(f"[ABOUT] Failed to load logo {_p}: {e}")
    if logo_image is not None:
        ctk.CTkLabel(frame, image=logo_image, text="").pack(pady=(2, 4))
        # Keep a strong reference so Tk doesn't garbage-collect the image.
        about_window._about_logo = logo_image

    ctk.CTkLabel(
        frame, text=APP_NAME,
        font=ctk.CTkFont(size=28, weight="bold"), text_color=ACCENT,
    ).pack(pady=(0, 0))
    ctk.CTkLabel(
        frame, text=f"Version {APP_VERSION}  \u00b7  June 2026",
        font=ctk.CTkFont(size=13), text_color=MUTED,
    ).pack(pady=(2, 4))
    ctk.CTkLabel(
        frame, text="by Milan Saffek",
        font=ctk.CTkFont(size=16, weight="bold"), text_color=ACCENT,
    ).pack(pady=(0, 6))

    _divider()
    _section(
        "Technical Background",
        "This player is powered by the VLC Media Player engine (via python-vlc) "
        "and features a modern interface built with CustomTkinter.",
    )
    _divider()
    _section(
        "License & Open Source",
        "Vibe Player is Open Source software. You can find the source code, report bugs, "
        "or download the latest updates on our GitHub repository.",
    )
    # Clickable GitHub link
    link = ctk.CTkLabel(
        frame, text=github_url,
        font=ctk.CTkFont(size=13, underline=True), text_color=ACCENT, cursor="hand2",
    )
    link.pack(pady=(2, 2))
    link.bind("<Button-1>", lambda _e: webbrowser.open(github_url, new=2))
    link.bind("<Enter>", lambda _e: link.configure(text_color=ACCENT_HOVER))
    link.bind("<Leave>", lambda _e: link.configure(text_color=ACCENT))
    _divider()
    _section(
        "Support the Project",
        "If you enjoy using Vibe Player, consider supporting its further development.\n"
        "Your contributions help keep the project alive!",
        body_bold=True,
    )
    _divider()
    _section(
        "Special Thanks",
        "A huge thanks to the open-source community and the developers of VLC and "
        "CustomTkinter. Created with passion for the community.",
    )


def build_edit_menuOld(app):
    """
    Legacy version of build_edit_menu without Search and Keyboard Shortcuts.
    Kept for backward compatibility.
    """
    # Create the main options menu using your custom helper function.
    options_menu = create_menu(app, app)

    # --- Main Items ---
    # Add a command to optimize the database.
    options_menu.add_command(label="Optimize database", command=app.optimize_database)
    # Add a command to open the preferences window.
    options_menu.add_command(label="Preferences", command=app.open_preferences_window)

    # --- "Show for files" Submenu ---
    # Create a submenu that will be nested within the main options menu.
    show_for_files_menu = create_menu(app, options_menu)
    # Attach the submenu to the main menu under the "Show for files" label.
    options_menu.add_cascade(label="Show for files", menu=show_for_files_menu)
    
    show_for_files_menu.configure(selectcolor='white')

    # --- Checkbutton Options for File Info ---
    # Define the labels and internal keys for the display options.
    app.file_info_options = [
        ("All Fields", "all_fields"),
        ("Name", "name"),
        ("Path", "path"),
        ("Duration", "duration"),
        ("File Size", "file_size"),
        ("Date/Time", "date_time"),
        ("Dimensions", "dimensions"),
        ("Keywords", "keywords"),
    ]
    app.file_info_vars = {}

    default_vals = {
        "name": ctk.BooleanVar(value=True),
        "duration": ctk.BooleanVar(value=True),
        "file_size": ctk.BooleanVar(value=False),
        "date_time": ctk.BooleanVar(value=False),
        "dimensions": ctk.BooleanVar(value=False),
        "keywords": ctk.BooleanVar(value=True)
    }

    # Loop through each option to create a checkbutton menu item.
    for label, option in app.file_info_options:
        var = default_vals.get(option, ctk.BooleanVar(value=False))
        
        if option == "all_fields":
            command = app.toggle_all_fields
        else:
            command = app.sync_all_fields_checkbox

        show_for_files_menu.add_checkbutton(label=label, variable=var, command=command)
        app.file_info_vars[option] = var

    plugins_menu = create_menu(app, options_menu)
    plugins_menu.add_command(
        label="AutoTag Settings...",
        command=app.open_autotag_settings_window
    )
    options_menu.add_cascade(label="Plugins", menu=plugins_menu)
    app.plugins_menu = plugins_menu

    return options_menu
    





# RATING MENU

RATING_COLORS = ("lightblue", "lightgreen", "yellow", "purple", "red")

# VLC marquee uses 0xBBGGRR
_RATING_VLC_COLORS = {
    1: 0xE6D8AD,  # lightblue
    2: 0x90EE90,  # lightgreen
    3: 0x00FFFF,  # yellow
    4: 0x800080,  # purple
    5: 0x0000FF,  # red
}

# Pyglet label RGBA
_RATING_PYGLET_COLORS = {
    1: (173, 216, 230, 255),
    2: (144, 238, 144, 255),
    3: (255, 255, 0, 255),
    4: (128, 0, 128, 255),
    5: (255, 0, 0, 255),
}


def _normalize_rating_value(rating) -> int:
    try:
        return int(rating or 0)
    except (TypeError, ValueError):
        return 0


def _current_file_rating(app, file_path) -> int:
    db = getattr(app, "database", None)
    if db is None or not file_path:
        return 0
    rating = db.get_rating(file_path)
    return int(rating) if rating else 0


def rating_color_name(rating) -> str:
    """Tk/canvas color for rating 1–5 (same palette as menu circles)."""
    r = _normalize_rating_value(rating)
    if 1 <= r <= 5:
        return RATING_COLORS[r - 1]
    return "gray70"


def rating_vlc_marquee_color(rating) -> int:
    """VLC marquee BBGGRR; default HUD gray when unrated."""
    return _RATING_VLC_COLORS.get(_normalize_rating_value(rating), 0xB0B3B8)


def rating_pyglet_rgba(rating) -> tuple[int, int, int, int]:
    """Pyglet label RGBA for the rating suffix."""
    return _RATING_PYGLET_COLORS.get(_normalize_rating_value(rating), (176, 179, 184, 230))


def format_hud_rating_suffix(rating) -> str:
    """Compact HUD fragment: ``  |  ★3`` or ``  |  ★-`` when cleared."""
    r = _normalize_rating_value(rating)
    return f"  |  ★{r}" if r > 0 else "  |  ★-"


def hud_rating_suffix_for_path(app, file_path) -> str:
    return format_hud_rating_suffix(_current_file_rating(app, file_path))


def _default_apply_rating(app, file_path, rating) -> None:
    save_rating = getattr(app, "save_rating", None)
    if callable(save_rating):
        save_rating(file_path, rating)


def _populate_rating_menu_items(
    rating_menu,
    app,
    file_path,
    *,
    current: int | None = None,
    apply_fn: Callable[[int], Any] | None = None,
) -> None:
    """Fill submenu rows. No accelerators — label is already ``1``…``5`` (avoids ``2`` + ``2``)."""
    if apply_fn is None:
        if not file_path or not callable(getattr(app, "save_rating", None)):
            return
        apply_fn = lambda r, fp=file_path: _default_apply_rating(app, fp, r)
    if current is None:
        current = _current_file_rating(app, file_path)

    for i in range(1, 6):
        prefix = "▶  " if i == current else "      "
        rating_menu.add_command(
            label=f"{prefix}{i}",
            command=lambda i=i: apply_fn(i),
        )

    rating_menu.add_separator()
    rating_menu.add_command(
        label=f"{'▶  ' if current == 0 else '      '}Clear rating",
        command=lambda: apply_fn(0),
    )


def append_rating_submenu(
    menu,
    app,
    file_path,
    *,
    hotkeys_map=None,
    guard_menu_fn=None,
    apply_fn: Callable[[int], Any] | None = None,
) -> None:
    """Append ``Rating ▶`` cascade (1–5 + Clear). Default: ``app.save_rating(path, n)``."""
    if not file_path:
        return
    if apply_fn is None and not callable(getattr(app, "save_rating", None)):
        return
    if apply_fn is None and not os.path.isfile(file_path):
        return

    current = _current_file_rating(app, file_path)
    rating_menu = create_menu(app, menu)
    if guard_menu_fn:
        guard_menu_fn(rating_menu)
    _populate_rating_menu_items(
        rating_menu,
        app,
        file_path,
        current=current,
        apply_fn=apply_fn,
    )
    cascade_label = f"Rating  [{current}]" if current else "Rating"
    menu.add_cascade(label=cascade_label, menu=rating_menu)


def append_rating_cascade_to_flat_menu(
    flat_menu: CTkFlatContextMenu,
    app,
    file_path,
    *,
    hotkeys_map=None,
    apply_fn: Callable[[int], Any] | None = None,
) -> None:
    """``CTkFlatContextMenu`` row that opens the same Rating submenu on click."""
    if not file_path:
        return
    if apply_fn is None and not callable(getattr(app, "save_rating", None)):
        return
    if apply_fn is None and not os.path.isfile(file_path):
        return

    current = _current_file_rating(app, file_path)
    cascade_label = f"Rating  [{current}]" if current else "Rating"

    def populate(sub):
        _populate_rating_menu_items(
            sub,
            app,
            file_path,
            current=current,
            apply_fn=apply_fn,
        )

    flat_menu.add_tk_cascade(cascade_label, populate)


def show_rating_panel_from_menu(app):
    """Same compact window as thumbnail context menu → Edit Rating."""
    thumbs = getattr(app, "selected_thumbnails", None) or []
    if not thumbs:
        messagebox.showinfo(
            "Rating",
            "Select one or more thumbnails first, then open Show rating panel again.",
            parent=app,
        )
        return
    app.edit_rating("")


def build_rating_menu(app):
    rating_menu = create_menu(app, app)

    rating_filter_menu = create_menu(app, rating_menu)
    for i in range(1, 6):
        _ro = {"label": f"Rating {i}", "command": lambda i=i: set_rating_filter(app, i)}
        _ra = menu_accel(DEFAULT_HOTKEYS, f"rate_{i}")
        if _ra:
            _ro["accelerator"] = _ra
        rating_filter_menu.add_command(**_ro)
    _r0f = {"label": "No rating", "command": lambda: set_rating_filter(app, 0)}
    _r0a = menu_accel(DEFAULT_HOTKEYS, "rate_0")
    if _r0a:
        _r0f["accelerator"] = _r0a
    rating_filter_menu.add_command(**_r0f)
    rating_menu.add_cascade(label="Rating Filter", menu=rating_filter_menu)

    edit_rating_menu = create_menu(app, rating_menu)
    for i in range(1, 6):
        _eo = {"label": f"Set Rating {i}", "command": lambda i=i: app.set_rating(i)}
        _ea = menu_accel(DEFAULT_HOTKEYS, f"rate_{i}")
        if _ea:
            _eo["accelerator"] = _ea
        edit_rating_menu.add_command(**_eo)
    rating_menu.add_cascade(label="Edit Rating", menu=edit_rating_menu)

    rating_menu.add_separator()
    rating_menu.add_command(
        label="Show rating panel…",
        command=lambda: show_rating_panel_from_menu(app),
    )

    return rating_menu


def set_rating_filter( app, rating):
    app.selected_rating = rating
    # self.refresh_thumbnails()  # Call a method to refresh the thumbnails based on the new filter
    app.update_thumbnail_info()

def update_vlc_settings(app):
        app.save_preferences()
        messagebox.showinfo("Settings Updated", "Please restart the video player for changes to take effect.")


def _draw_thin_clipboard(color: tuple[int, int, int, int], size: int = 128) -> Image.Image:
    """Thin line-art clipboard, supersampled so it stays light at toolbar size."""
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    stroke = 4
    draw.rounded_rectangle((30, 32, 98, 114), radius=11, outline=color, width=stroke)
    draw.rounded_rectangle((50, 16, 78, 40), radius=7, outline=color, width=stroke)
    draw.rounded_rectangle((46, 64, 82, 68), radius=2, fill=color)
    draw.rounded_rectangle((46, 82, 74, 86), radius=2, fill=color)
    return canvas


def _recolor_rgba_keep_alpha(img: Image.Image, color: tuple[int, int, int, int]) -> Image.Image:
    src = img.convert("RGBA")
    recolored = Image.new("RGBA", src.size, color)
    recolored.putalpha(src.getchannel("A"))
    return recolored


def _build_paste_dir_icons(icons_dir: str, size: int = 16) -> tuple[ctk.CTkImage, ctk.CTkImage]:
    """Idle (muted gray) + hover (blue) clipboard icons. Optional ``paste.png`` overrides the glyph."""
    icon_path = os.path.join(icons_dir, "paste.png")
    if os.path.isfile(icon_path):
        idle_src = Image.open(icon_path).convert("RGBA")
        hover_src = _recolor_rgba_keep_alpha(idle_src, (74, 157, 232, 255))
    else:
        idle_src = _draw_thin_clipboard((196, 196, 196, 230))
        hover_src = _draw_thin_clipboard((74, 157, 232, 255))
    idle = ctk.CTkImage(light_image=idle_src, dark_image=idle_src, size=(size, size))
    hover = ctk.CTkImage(light_image=hover_src, dark_image=hover_src, size=(size, size))
    return idle, hover


def _bind_paste_dir_icon(widget, app) -> None:
    """Icon-only Paste & Go: blue on hover, click opens the clipboard folder."""

    def _on_enter(_event=None):
        try:
            widget.configure(image=app.paste_icon_hover)
        except Exception:
            pass

    def _on_leave(_event=None):
        try:
            widget.configure(image=app.paste_icon)
        except Exception:
            pass

    def _on_click(_event=None):
        app.paste_and_go_directory()

    widget.bind("<Enter>", _on_enter, add="+")
    widget.bind("<Leave>", _on_leave, add="+")
    widget.bind("<Button-1>", _on_click, add="+")


def setup_gui(app):
    """
    Initializes and sets up the main graphical user interface components.
    This version refines the toolbar with smaller icons, increased padding for a cleaner look,
    and smaller fonts in dropdown menus for better visual hierarchy.
    """
    # FIX: changed self to app (because function argument is 'app')
    icons_dir = os.path.join(app.default_directory, "icons") 
    
    logging.debug("setup_gui: building toolbar and main layout")

    # --- Event Bindings ---
    app.bind('<Configure>', app.on_window_resize) 

    # --- UI Styling Constants ---
    DROPDOWN_FONT = ctk.CTkFont(family="Segoe UI", size=10)
    dropdown_frame_color = "#181a1d"
    dropdown_button_color = "#181a1d"
    ctkbuttons_color = "gray30"
    ctkbuttons_hover_color = "gray47"
    segmented_button_selected_color = "#3a7ebf"
    
    # --- Toolbar Frame ---
    app.toolbar_frame = ctk.CTkFrame(app)
    app.toolbar_frame.pack(side=ctk.TOP, fill=ctk.X, padx=5, pady=5)
    logging.info("[DEBUG-GUI] 'toolbar_frame' created and packed.")

    # =====================================================================
    # === LEFT-ALIGNED WIDGETS (Navigation and Filtering) ===
    # =====================================================================

    # --- Quick Access ComboBox ---
    app.quick_access_combo = ctk.CTkComboBox(
        app.toolbar_frame,
        values=app.recent_directories,
        width=300,
        command=app.quick_access_selected,
        dropdown_font=DROPDOWN_FONT,
        fg_color=dropdown_frame_color,
        border_color=dropdown_frame_color,
        button_color=dropdown_button_color
    )
    app.quick_access_combo.bind("<Return>", app.quick_access_selected)

    # --- Paste & Go (icon only, leftmost in the toolbar) ---
    try:
        app.paste_icon, app.paste_icon_hover = _build_paste_dir_icons(icons_dir, size=16)
        app.paste_dir_button = ctk.CTkLabel(
            app.toolbar_frame,
            image=app.paste_icon,
            text="",
            width=18,
            height=22,
            fg_color="transparent",
            cursor="hand2",
        )
        app.paste_dir_button.pack(side=ctk.LEFT, padx=(8, 4), pady=5)
        _bind_paste_dir_icon(app.paste_dir_button, app)
    except Exception as e:
        logging.error(f"[GUI-ERROR] Failed to build paste icon: {e}")
        app.paste_dir_button = ctk.CTkLabel(
            app.toolbar_frame,
            text="⎘",
            text_color="#c4c4c4",
            width=18,
            height=22,
            fg_color="transparent",
            cursor="hand2",
        )
        app.paste_dir_button.pack(side=ctk.LEFT, padx=(8, 4), pady=5)
        app.paste_dir_button.bind(
            "<Enter>",
            lambda _e: app.paste_dir_button.configure(text_color="#4a9de8"),
            add="+",
        )
        app.paste_dir_button.bind(
            "<Leave>",
            lambda _e: app.paste_dir_button.configure(text_color="#c4c4c4"),
            add="+",
        )
        app.paste_dir_button.bind(
            "<Button-1>", lambda _e: app.paste_and_go_directory(), add="+"
        )
    app._paste_dir_tooltip = Tooltip(
        app.paste_dir_button,
        app.get_paste_dir_tooltip_text,
        delay_ms=350,
        anchor="w",
    )
    app.quick_access_combo.pack(side=ctk.LEFT, padx=(2, 8), pady=8)

    # --- Parent Directory Button ---
    try:
        folder_image = Image.open(os.path.join(icons_dir, "folder.png")) 
        app.folder_icon = ctk.CTkImage(light_image=folder_image, size=(18, 18))
        app.parent_dir_button = ctk.CTkButton(
            app.toolbar_frame,
            image=app.folder_icon,
            command=app.go_to_parent_directory,
            width=26, height=26, text="",
            fg_color=ctkbuttons_color,
            hover_color=ctkbuttons_hover_color
        )
        app.parent_dir_button.pack(side=ctk.LEFT, padx=4, pady=5)
    except Exception as e:
        logging.error(f"[GUI-ERROR] Failed to load 'folder.png': {e}")
        app.parent_dir_button = ctk.CTkButton(app.toolbar_frame, text="Up", command=app.go_to_parent_directory, width=35)
        app.parent_dir_button.pack(side=ctk.LEFT, padx=4, pady=5)

    # --- Refresh current directory (soft reload of folder listing) ---
    try:
        refresh_image = Image.open(os.path.join(icons_dir, "refresh.png"))
        app.refresh_icon = ctk.CTkImage(light_image=refresh_image, size=(18, 18))
        app.refresh_dir_button = ctk.CTkButton(
            app.toolbar_frame,
            image=app.refresh_icon,
            command=app.refresh_current_directory,
            width=26, height=26, text="",
            fg_color=ctkbuttons_color,
            hover_color=ctkbuttons_hover_color
        )
        app.refresh_dir_button.pack(side=ctk.LEFT, padx=4, pady=5)
    except Exception as e:
        logging.error(f"[GUI-ERROR] Failed to load 'refresh.png': {e}")
        app.refresh_dir_button = ctk.CTkButton(
            app.toolbar_frame, text="↻", command=app.refresh_current_directory, width=35
        )
        app.refresh_dir_button.pack(side=ctk.LEFT, padx=4, pady=5)

    # --- Sort Dropdown ---
    _SORT_KEYS = ["Filename", "Size", "Date", "Dimensions", "File Type", "Rating"]
    _SORT_REVERSE_LABEL_OFF = "↕ Reverse order"
    _SORT_REVERSE_LABEL_ON = "↕ Reverse order ●"

    def _sort_dropdown_values():
        reverse_on = bool(getattr(app, "sort_reverse", False))
        reverse_label = _SORT_REVERSE_LABEL_ON if reverse_on else _SORT_REVERSE_LABEL_OFF
        return list(_SORT_KEYS) + [reverse_label]

    _saved_sort = getattr(app, "_pending_sort_option", None)
    if _saved_sort not in _SORT_KEYS:
        _saved_sort = "Filename"
    app.sort_reverse = bool(
        getattr(app, "_pending_sort_reverse", getattr(app, "sort_reverse", False))
    )
    app.sort_option = ctk.StringVar(value=_saved_sort)
    # CTkComboBox overwrites the StringVar with the chosen row before command runs,
    # so Reverse would wipe the real key — keep the last real key separately.
    app._last_sort_key = _saved_sort
    app._sort_keys = tuple(_SORT_KEYS)
    app._sort_reverse_label_off = _SORT_REVERSE_LABEL_OFF
    app._sort_reverse_label_on = _SORT_REVERSE_LABEL_ON

    def _sync_sort_dropdown_values():
        try:
            app.sort_dropdown.configure(values=_sort_dropdown_values())
        except Exception:
            pass

    def _on_sort_option_chosen(choice):
        app._toolbar_combo_begin()
        reverse_labels = (_SORT_REVERSE_LABEL_OFF, _SORT_REVERSE_LABEL_ON)
        if choice in reverse_labels:
            app.sort_reverse = not bool(getattr(app, "sort_reverse", False))
            # Keep the real sort key selected — Reverse is a toggle, not a mode.
            # Do not read sort_option here: ComboBox already set it to the reverse label.
            current = getattr(app, "_last_sort_key", None)
            if current not in _SORT_KEYS:
                current = "Filename"
            app.sort_option.set(current)
            try:
                app.sort_dropdown.set(current)
            except Exception:
                pass
            _sync_sort_dropdown_values()
        elif choice in _SORT_KEYS:
            app._last_sort_key = choice
            app.sort_option.set(choice)
        if hasattr(app, "save_preferences"):
            try:
                app.save_preferences()
            except Exception:
                logging.debug("Failed to save sort preference", exc_info=True)
        app.display_thumbnails(app.current_directory, preserve_scroll=True)

    app.sort_dropdown = ctk.CTkComboBox(
        app.toolbar_frame,
        variable=app.sort_option,
        values=_sort_dropdown_values(),
        command=_on_sort_option_chosen,
        width=130,
        dropdown_font=DROPDOWN_FONT,
        fg_color=dropdown_frame_color,
        border_color=dropdown_frame_color,
        button_color=dropdown_button_color
    )
    app.sort_dropdown.set(app.sort_option.get())
    app.sort_dropdown.pack(side=ctk.LEFT, padx=(45, 6), pady=5)
    app._sync_sort_dropdown_values = _sync_sort_dropdown_values

    # --- Thumbnail Size Dropdown ---
    thumbnail_size_choices = ["160x120", "240x180", "320x240", "400x300", "480x360"]
    default_thumb_size_str = f"{app.thumbnail_size[0]}x{app.thumbnail_size[1]}"
    if default_thumb_size_str not in thumbnail_size_choices:
        default_thumb_size_str = "320x240"
    app.thumbnail_size_option = ctk.StringVar(value=default_thumb_size_str)

    app.thumbnail_size_menu = ctk.CTkComboBox(
        app.toolbar_frame,
        values=thumbnail_size_choices,
        command=app.change_both_thumbnail_sizes,
        variable=app.thumbnail_size_option,
        width=100,
        dropdown_font=DROPDOWN_FONT,
        fg_color=dropdown_frame_color,
        border_color=dropdown_frame_color,
        button_color=dropdown_button_color
    )
    app.thumbnail_size_menu.set(app.thumbnail_size_option.get())
    app.thumbnail_size_menu.pack(side=ctk.LEFT, padx=6, pady=5)

    # --- Filter Dropdown ---
    app.filter_option = ctk.StringVar(value="Both")
    filter_dropdown = ctk.CTkComboBox(
        app.toolbar_frame,
        variable=app.filter_option,
        values=["Images", "Videos", "Both"],
        command=lambda choice: (
            app._toolbar_combo_begin(),
            app.display_thumbnails(app.current_directory, preserve_scroll=True),
        ),
        width=90,
        dropdown_font=DROPDOWN_FONT,
        fg_color=dropdown_frame_color,
        border_color=dropdown_frame_color,
        button_color=dropdown_button_color
    )
    filter_dropdown.pack(side=ctk.LEFT, padx=6, pady=5)
    
    # --- Folders View Mode ---
    app.folder_view_segmented_button = ctk.CTkSegmentedButton(
        app.toolbar_frame,
        values=["Standard", "Wide"],
        variable=app.folder_view_mode,
        height=24,
        font=DROPDOWN_FONT,
        fg_color=ctkbuttons_color,
        selected_color=segmented_button_selected_color,
        selected_hover_color="#4a9de8"
    )
    app.folder_view_segmented_button.pack(side=ctk.LEFT, padx=6, pady=4)
    
    # =====================================================================
    # === RATING WIDGET ===
    # =====================================================================
    rating_section_frame = ctk.CTkFrame(app.toolbar_frame, fg_color="transparent")
    rating_section_frame.pack(side=ctk.LEFT, padx=(50, 0), pady=5)

    rating_label = ctk.CTkLabel(
        rating_section_frame,
        text="Rating:",
        font=ctk.CTkFont(family="Segoe UI", size=11),
        text_color="#8A8A8A"
    )
    rating_label.pack(side=ctk.LEFT, padx=(0, 10))

    rating_colors = ["#5a7e8c", "#4a754a", "#b3a369", "#754a75", "#a65f5f"]
    app.rating_buttons = []

    for i in range(1, 6):
        button_color = rating_colors[i-1]
        rating_button = ctk.CTkButton(
            rating_section_frame,
            width=24, height=24, corner_radius=6, text=str(i),
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            fg_color="transparent", border_width=1, border_color=button_color,
            hover_color=button_color,
            command=lambda rating_value=i: app.set_rating(rating_value)
        )
        rating_button.pack(side=ctk.LEFT, padx=4)
        app.rating_buttons.append(rating_button)

    remove_rating_button = ctk.CTkButton(
        rating_section_frame,
        text="🗑️",
        font=ctk.CTkFont(family="Segoe UI", size=12),
        text_color="#8A8A8A",
        width=24, height=24,
        fg_color="transparent",
        hover_color="#404040",
        command=lambda: app.set_rating(0)
    )
    remove_rating_button.pack(side=ctk.LEFT, padx=(10, 0))

    # =====================================================================
    # === RIGHT-ALIGNED WIDGETS (Actions) ===
    # =====================================================================

    # --- Settings Button ---
    try:
        settings_image = Image.open(os.path.join(icons_dir, "settings.png"))
        app.settings_icon = ctk.CTkImage(light_image=settings_image, size=(18, 18))
        app.settings_button = ctk.CTkButton(
            app.toolbar_frame,
            image=app.settings_icon,
            command=app.open_preferences_window,
            width=26, height=26, text="",
            fg_color=ctkbuttons_color,
            hover_color=ctkbuttons_hover_color
        )
        app.settings_button.pack(side=ctk.RIGHT, padx=(4, 5), pady=5)
    except Exception as e:
        logging.error(f"[GUI-ERROR] Failed to load 'settings.png': {e}")
        app.settings_button = ctk.CTkButton(app.toolbar_frame, text="Settings", command=app.open_preferences_window, width=70)
        app.settings_button.pack(side=ctk.RIGHT, padx=(4, 5), pady=5)

    # --- Playlist Button ---
    try:
        playlist_image = Image.open(os.path.join(icons_dir, "playlist_ico.png")) 
        app.playlist_icon = ctk.CTkImage(light_image=playlist_image, size=(18, 18))
        app.playlist_button = ctk.CTkButton(
            app.toolbar_frame,
            image=app.playlist_icon,
            command=app.Open_playlist,
            width=26, height=26, text="",
            fg_color=ctkbuttons_color,
            hover_color=ctkbuttons_hover_color
        )
        app.playlist_button.pack(side=ctk.RIGHT, padx=4, pady=5)
    except Exception as e:
        logging.error(f"[GUI-ERROR] Failed to load 'playlist_ico.png': {e}")
        app.playlist_button = ctk.CTkButton(app.toolbar_frame, text="Playlist", command=app.Open_playlist, width=70)
        app.playlist_button.pack(side=ctk.RIGHT, padx=4, pady=5)

    # --- Search Button ---
    try:
        search_image = Image.open(os.path.join(icons_dir, "zoom.png"))
        app.search_icon = ctk.CTkImage(light_image=search_image, size=(18, 18))
        app.search_button = ctk.CTkButton(
            app.toolbar_frame,
            image=app.search_icon,
            command=app.open_search_window,
            width=26, height=26, text="",
            fg_color=ctkbuttons_color,
            hover_color=ctkbuttons_hover_color
        )
        app.search_button.pack(side=ctk.RIGHT, padx=(15, 4), pady=5)
    except Exception as e:
        logging.error(f"[GUI-ERROR] Failed to load 'zoom.png': {e}")
        app.search_button = ctk.CTkButton(app.toolbar_frame, text="Search", command=app.open_search_window, width=70)
        app.search_button.pack(side=ctk.RIGHT, padx=(15, 4), pady=5)

    logging.info("--- [DEBUG-GUI] setup_gui function completed successfully. ---")





def create_preferences_window(app):
    
    # --- FIX 1: Singleton Window Check ---
    # Check if the attribute exists, AND it's not None, AND the window widget still exists
    if hasattr(app, 'preferences_window') and app.preferences_window is not None and app.preferences_window.winfo_exists():
        app.preferences_window.focus()  # If it exists, bring it to the front
        return  # And exit the function, don't create a new one
    
    preferences_window = ctk.CTkToplevel(app)
    app.preferences_window = preferences_window  # Store the reference in the main app object
    preferences_window.title("Preferences")
    preferences_window.geometry("620x500")
    preferences_window.attributes('-topmost', True) 

    # --- FIX 1: Close Handler (for 'X' button and Save button) ---
    def on_close():
        # Function to be called when the window is closed
        # This clears the reference in the main app, allowing the window to be reopened
        app.preferences_window = None  # Clear the reference
        preferences_window.destroy()   # Destroy the Tkinter window
    # Bind the custom close function to the window's 'X' button (close protocol)
    preferences_window.protocol("WM_DELETE_WINDOW", on_close)

    pref_scale = 0.69

    def pref_px(value, minimum=1):
        return max(minimum, int(round(value * pref_scale)))

    pref_panel_bg = "#343434"
    pref_separator_color = "#484848"
    pref_group_kwargs = {
        "fg_color": "transparent",
    }
    pref_body_font = ctk.CTkFont(family="Helvetica", size=pref_px(13, 8))
    pref_heading_font = ctk.CTkFont(family="Helvetica", size=pref_px(16, 10), weight="bold")
    pref_heading_texts = set()

    main_frame = ctk.CTkFrame(preferences_window, fg_color="transparent")
    main_frame.pack(fill=tk.BOTH, expand=True, padx=8, pady=(8, 4))
    main_frame.grid_columnconfigure(1, weight=1)
    main_frame.grid_rowconfigure(0, weight=1)

    nav_frame = ctk.CTkFrame(main_frame, width=150)
    nav_frame.grid(row=0, column=0, sticky="nsw", padx=(0, 8))
    nav_frame.grid_propagate(False)

    content_shell = ctk.CTkFrame(main_frame, fg_color=pref_panel_bg)
    content_shell.grid(row=0, column=1, sticky="nsew")
    content_shell.grid_rowconfigure(0, weight=1)
    content_shell.grid_columnconfigure(0, weight=1)

    section_frames = {}
    section_buttons = {}

    def _show_preferences_section(name):
        for section_name, frame in section_frames.items():
            if section_name == name:
                frame.grid(row=0, column=0, sticky="nsew")
            else:
                frame.grid_remove()
        for section_name, button in section_buttons.items():
            selected = section_name == name
            button.configure(
                fg_color=("#5f6f7f", "#37424d") if selected else ("gray75", "gray25"),
                text_color=("white", "white") if selected else ("gray15", "gray85"),
            )

    def _add_preferences_section(name):
        section_outer = ctk.CTkFrame(content_shell, fg_color=pref_panel_bg)
        section_outer.grid_rowconfigure(0, weight=1)
        section_outer.grid_columnconfigure(0, weight=1)

        canvas = ctk.CTkCanvas(section_outer, bg=pref_panel_bg, highlightthickness=0)
        canvas.grid(row=0, column=0, sticky="nsew")
        scrollbar = ctk.CTkScrollbar(
            section_outer,
            orientation=tk.VERTICAL,
            command=canvas.yview,
            width=pref_px(16, 10),
        )
        scrollbar.grid(row=0, column=1, sticky="ns")
        canvas.configure(yscrollcommand=scrollbar.set)

        section_content = ctk.CTkFrame(canvas, fg_color=pref_panel_bg)
        section_content_id = canvas.create_window((0, 0), window=section_content, anchor="nw")

        def _on_section_configure(event):
            canvas.configure(scrollregion=canvas.bbox("all"))
            canvas.itemconfig(section_content_id, width=canvas.winfo_width())

        section_content.bind("<Configure>", _on_section_configure)
        canvas.bind("<Configure>", lambda e: canvas.itemconfig(section_content_id, width=e.width))

        def _on_mousewheel(event):
            canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")
            return "break"

        canvas.bind("<MouseWheel>", _on_mousewheel)
        section_content.bind("<MouseWheel>", _on_mousewheel)

        section_frames[name] = section_outer
        nav_button = ctk.CTkButton(
            nav_frame,
            text=name,
            command=lambda n=name: _show_preferences_section(n),
            anchor="w",
            height=pref_px(30, 18),
            font=pref_body_font,
        )
        nav_button.pack(fill="x", padx=6, pady=(6 if not section_buttons else 2, 2))
        section_buttons[name] = nav_button
        section_outer.grid_remove()
        return section_content

    def _safe_config(widget, **kwargs):
        for key, value in kwargs.items():
            try:
                widget.configure(**{key: value})
            except Exception:
                pass

    def _add_preferences_separator(parent):
        separator = ctk.CTkFrame(
            parent,
            height=1,
            fg_color=pref_separator_color,
            corner_radius=0,
        )
        separator.pack(fill="x", padx=12, pady=(8, 4))
        return separator

    def _compact_preferences_tree(widget):
        for child in widget.winfo_children():
            if isinstance(child, ctk.CTkLabel):
                try:
                    label_text = child.cget("text")
                except Exception:
                    label_text = ""
                label_font = pref_heading_font if label_text in pref_heading_texts else pref_body_font
                _safe_config(child, font=label_font, height=pref_px(20, 12))
            elif isinstance(child, ctk.CTkButton):
                _safe_config(child, font=pref_body_font, height=pref_px(28, 18), corner_radius=pref_px(6, 3))
            elif isinstance(child, ctk.CTkCheckBox):
                _safe_config(
                    child,
                    font=pref_body_font,
                    height=pref_px(24, 16),
                    checkbox_width=pref_px(18, 12),
                    checkbox_height=pref_px(18, 12),
                    border_width=pref_px(3, 1),
                )
            elif isinstance(child, ctk.CTkRadioButton):
                _safe_config(
                    child,
                    font=pref_body_font,
                    height=pref_px(24, 16),
                    radiobutton_width=pref_px(18, 12),
                    radiobutton_height=pref_px(18, 12),
                    border_width=pref_px(3, 1),
                )
            elif isinstance(child, ctk.CTkOptionMenu):
                _safe_config(
                    child,
                    font=pref_body_font,
                    dropdown_font=pref_body_font,
                    height=pref_px(28, 18),
                )
            elif isinstance(child, ctk.CTkSwitch):
                _safe_config(
                    child,
                    font=pref_body_font,
                    height=pref_px(24, 16),
                    switch_width=pref_px(36, 22),
                    switch_height=pref_px(18, 12),
                )
            elif isinstance(child, ctk.CTkEntry):
                _safe_config(child, font=pref_body_font, height=pref_px(28, 18))
            elif isinstance(child, ctk.CTkSlider):
                _safe_config(
                    child,
                    height=pref_px(20, 15),
                    corner_radius=0,
                    button_length=pref_px(12, 8),
                    button_corner_radius=pref_px(6, 4),
                    fg_color="#555555",
                    progress_color="#555555",
                    button_color="#1f6fae",
                    button_hover_color="#2f84c8",
                )
            _compact_preferences_tree(child)

    if hasattr(app, "ensure_audio_devices_loaded"):
        app.ensure_audio_devices_loaded()
    audio_devices = getattr(app, "audio_devices", [])
    audio_device_options = [f"{d['name']} ({d['index']})" for d in audio_devices] if audio_devices else ["No devices found"]

    video_section = _add_preferences_section("Video Options")
    vlc_filters_section = _add_preferences_section("VLC Video Filters")
    audio_section = _add_preferences_section("Audio Options")
    thumbnail_section = _add_preferences_section("Thumbnail Options")
    image_viewer_section = _add_preferences_section("Image Viewer")
    general_section = _add_preferences_section("General Options")
    interface_section = _add_preferences_section("Player Interface")
    file_ops_section = _add_preferences_section("File Operations")
    # Debug prefs only when launched via run_debug.bat (main.py --debug)
    _debug_prefs = bool(getattr(app, "debug_prefs_enabled", False))
    debug_section = _add_preferences_section("Debug") if _debug_prefs else None
    pref_heading_texts.update({
        "Video Options",
        "VLC Video Filters",
        "Audio Options",
        "Thumbnail Options",
        "Image viewer",
        "General Options",
        "Player Interface Settings",
        "Delete behavior",
        "Drag and drop",
    })
    if _debug_prefs:
        pref_heading_texts.add("Debug")

    # === VIDEO OPTIONS ===
    video_options_frame = ctk.CTkFrame(video_section)
    video_options_frame.pack(fill="both", expand=True, padx=10, pady=10)
    ctk.CTkLabel(video_options_frame, text="Video Options", font=pref_heading_font).pack(anchor="w", padx=5, pady=5)

    hud_enabled_var = ctk.BooleanVar(value=getattr(app, "video_show_hud", True))
    ctk.CTkCheckBox(
        video_options_frame, 
        text="Enable Video HUD Info (Overlay text)", 
        variable=hud_enabled_var
    ).pack(anchor="w", padx=10, pady=5)

    gpu_upscale_var = ctk.BooleanVar(value=getattr(app, "gpu_upscale", False))
    ctk.CTkCheckBox(
        video_options_frame,
        text="Enable GPU Upscaling (RTX / FSR)",
        variable=gpu_upscale_var,
        command=lambda: setattr(app, "gpu_upscale", gpu_upscale_var.get())
    ).pack(anchor="w", padx=10, pady=5)

    _add_preferences_separator(video_options_frame)
    video_output_frame = ctk.CTkFrame(video_options_frame, **pref_group_kwargs)
    video_output_frame.pack(fill="x", padx=10, pady=(0, 6))
    video_output_var = ctk.StringVar(value=app.video_output_var.get())
    for option in ['direct3d11', 'direct3d9', 'glwin32', 'vmem']:
        ctk.CTkRadioButton(
            video_output_frame,
            text=option,
            variable=video_output_var,
            value=option,
            command=lambda: app.video_output_var.set(video_output_var.get())
        ).pack(anchor="w", padx=5)

    _add_preferences_separator(video_options_frame)
    capture_method_frame = ctk.CTkFrame(video_options_frame, **pref_group_kwargs)
    capture_method_frame.pack(fill="x", padx=10, pady=(0, 6))
    capture_method_var = ctk.StringVar(value=app.capture_method_var.get())
    for option in ['Imageio', 'OpenCV', 'FFmpeg']:
        ctk.CTkRadioButton(
            capture_method_frame,
            text=option,
            variable=capture_method_var,
            value=option,
            command=lambda: app.capture_method_var.set(capture_method_var.get())
        ).pack(anchor="w", padx=5)

    # === VLC VIDEO FILTERS ===
    vlc_filters_frame = ctk.CTkFrame(vlc_filters_section)
    vlc_filters_frame.pack(fill="both", expand=True, padx=10, pady=10)
    ctk.CTkLabel(vlc_filters_frame, text="VLC Video Filters", font=pref_heading_font).pack(anchor="w", padx=5, pady=5)

    vlc_postproc_var = ctk.BooleanVar(value=getattr(app, "vlc_enable_postproc", False))
    ctk.CTkCheckBox(
        vlc_filters_frame,
        text="Post-processing",
        variable=vlc_postproc_var
    ).pack(anchor="w", padx=10, pady=5)

    _add_preferences_separator(vlc_filters_frame)
    postproc_quality_frame = ctk.CTkFrame(vlc_filters_frame, **pref_group_kwargs)
    postproc_quality_frame.pack(fill="x", padx=10, pady=(0, 6))
    ctk.CTkLabel(postproc_quality_frame, text="Post-processing quality (0-6)").pack(anchor="w", padx=5)
    vlc_postproc_quality_var = ctk.IntVar(value=int(getattr(app, "vlc_postproc_quality", 6)))
    ctk.CTkSlider(
        postproc_quality_frame,
        from_=0,
        to=6,
        number_of_steps=6,
        variable=vlc_postproc_quality_var
    ).pack(fill="both", expand=True, padx=5, pady=5)

    vlc_gradfun_var = ctk.BooleanVar(value=getattr(app, "vlc_enable_gradfun", False))
    ctk.CTkCheckBox(
        vlc_filters_frame,
        text="Debanding (smooth color gradients)",
        variable=vlc_gradfun_var
    ).pack(anchor="w", padx=10, pady=5)

    vlc_deinterlace_var = ctk.BooleanVar(value=getattr(app, "vlc_enable_deinterlace", False))
    ctk.CTkCheckBox(
        vlc_filters_frame,
        text="Deinterlace (for interlaced/TV sources)",
        variable=vlc_deinterlace_var
    ).pack(anchor="w", padx=10, pady=5)

    vlc_skiploopfilter_var = ctk.BooleanVar(value=getattr(app, "vlc_skiploopfilter_disable", False))
    ctk.CTkCheckBox(
        vlc_filters_frame,
        text="Improve decode quality (disable loop-filter skipping)",
        variable=vlc_skiploopfilter_var
    ).pack(anchor="w", padx=10, pady=5)

    # === AUDIO OPTIONS ===
    audio_options_frame = ctk.CTkFrame(audio_section)
    audio_options_frame.pack(fill="both", expand=True, padx=10, pady=10)
    ctk.CTkLabel(audio_options_frame, text="Audio Options", font=pref_heading_font).pack(anchor="w", padx=5, pady=5)

    _add_preferences_separator(audio_options_frame)
    audio_output_frame = ctk.CTkFrame(audio_options_frame, **pref_group_kwargs)
    audio_output_frame.pack(fill="x", padx=10, pady=(0, 6))
    audio_output_var = ctk.StringVar(value=app.audio_output_var.get())
    for option in ['directsound', 'waveout', 'alsa']:
        ctk.CTkRadioButton(
            audio_output_frame,
            text=option,
            variable=audio_output_var,
            value=option,
            command=lambda: app.audio_output_var.set(audio_output_var.get())
        ).pack(anchor="w", padx=5)

    _add_preferences_separator(audio_options_frame)
    hardware_decoding_frame = ctk.CTkFrame(audio_options_frame, **pref_group_kwargs)
    hardware_decoding_frame.pack(fill="x", padx=10, pady=(0, 6))
    hardware_decoding_var = ctk.StringVar(value=app.hardware_decoding_var.get())
    for option in ['none', 'dxva2', 'd3d11va', 'cuda']:
        ctk.CTkRadioButton(
            hardware_decoding_frame,
            text=option,
            variable=hardware_decoding_var,
            value=option,
            command=lambda: app.hardware_decoding_var.set(hardware_decoding_var.get())
        ).pack(anchor="w", padx=5)

    _add_preferences_separator(audio_options_frame)
    audio_device_frame = ctk.CTkFrame(audio_options_frame, **pref_group_kwargs)
    audio_device_frame.pack(fill="x", padx=10, pady=(0, 6))
    ctk.CTkLabel(audio_device_frame, text="Audio Device").pack(anchor="w", padx=5)
    audio_device_var = ctk.StringVar(value=app.audio_device_var.get())
    audio_device_dropdown = ctk.CTkOptionMenu(
        audio_device_frame,
        variable=audio_device_var,
        values=audio_device_options
    )
    audio_device_dropdown.pack(fill="both", expand=True, padx=5, pady=5)

    # === THUMBNAIL OPTIONS ===
    thumbnail_options_frame = ctk.CTkFrame(thumbnail_section)
    thumbnail_options_frame.pack(fill="both", expand=True, padx=10, pady=10)
    ctk.CTkLabel(thumbnail_options_frame, text="Thumbnail Options", font=pref_heading_font).pack(anchor="w", padx=5, pady=5)

    _add_preferences_separator(thumbnail_options_frame)
    thumbnail_format_frame = ctk.CTkFrame(thumbnail_options_frame, **pref_group_kwargs)
    thumbnail_format_frame.pack(fill="x", padx=10, pady=(0, 6))
    thumbnail_format_var = ctk.StringVar(value=app.thumbnail_format)
    for option in ['PNG', 'JPG']:
        ctk.CTkRadioButton(thumbnail_format_frame, text=option, variable=thumbnail_format_var, value=option.lower()).pack(anchor="w", padx=5)

    _add_preferences_separator(thumbnail_options_frame)
    thumbnail_size_frame = ctk.CTkFrame(thumbnail_options_frame, **pref_group_kwargs)
    thumbnail_size_frame.pack(fill="x", padx=10, pady=(0, 6))
    thumbnail_size_var = ctk.StringVar(value=f"{app.thumbnail_size[0]}x{app.thumbnail_size[1]}")
    thumbnail_size_dropdown = ctk.CTkOptionMenu(thumbnail_size_frame, variable=thumbnail_size_var, values=["160x120", "240x180", "320x240", "400x300", "460x320"])
    thumbnail_size_dropdown.pack(fill="both", expand=True, padx=5, pady=5)

    _add_preferences_separator(thumbnail_options_frame)
    thumbnail_time_frame = ctk.CTkFrame(thumbnail_options_frame, **pref_group_kwargs)
    thumbnail_time_frame.pack(fill="x", padx=10, pady=(0, 6))
    ctk.CTkLabel(thumbnail_time_frame, text="Thumbnail Time (in % of video duration)").pack(anchor="w", padx=5)
    # thumbnail_time_var = tk.IntVar(value=int(app.thumbnail_time * 100))
    # thumbnail_time_slider = ctk.CTkSlider(thumbnail_time_frame, from_=0, to=100, variable=thumbnail_time_var)
    # thumbnail_time_slider.pack(fill="both", expand=True, padx=5, pady=5)
    # Prefer app.thumbnail_time_var over a new local
    thumbnail_time_slider = ctk.CTkSlider(
        thumbnail_time_frame,
        from_=0,
        to=100,
        variable=app.thumbnail_time_var
    )
    thumbnail_time_slider.pack(fill="both", expand=True, padx=5, pady=5)

    _add_preferences_separator(thumbnail_options_frame)
    search_page_size_frame = ctk.CTkFrame(thumbnail_options_frame, **pref_group_kwargs)
    search_page_size_frame.pack(fill="x", padx=10, pady=(0, 6))
    ctk.CTkLabel(search_page_size_frame, text="Search results page size").pack(anchor="w", padx=5)
    search_results_page_size_var = ctk.StringVar(
        value=str(getattr(app, "search_results_page_size", 250))
    )
    search_page_size_entry = ctk.CTkEntry(
        search_page_size_frame,
        textvariable=search_results_page_size_var
    )
    search_page_size_entry.pack(fill="both", expand=True, padx=5, pady=(2, 5))

    # === CACHE PATH ===
    _add_preferences_separator(thumbnail_options_frame)
    cache_path_frame = ctk.CTkFrame(thumbnail_options_frame, **pref_group_kwargs)
    cache_path_frame.pack(fill="x", padx=10, pady=(0, 6))
    cache_path_var = ctk.StringVar(value=app.thumbnail_cache_path)
    cache_path_entry = ctk.CTkEntry(cache_path_frame, textvariable=cache_path_var)
    cache_path_entry.pack(side="left", fill="both", expand=True, padx=5)
    ctk.CTkButton(cache_path_frame, text="Browse", command=lambda: browse_cache_path(app, cache_path_var)).pack(side="left", padx=5)

    _add_preferences_separator(thumbnail_options_frame)
    cache_actions_frame = ctk.CTkFrame(thumbnail_options_frame, **pref_group_kwargs)
    cache_actions_frame.pack(fill="x", padx=10, pady=(0, 6))
    ctk.CTkButton(
        cache_actions_frame,
        text="Clear Cache",
        command=lambda: clear_cache(app)
    ).pack(side="left", fill="x", expand=True, padx=5, pady=5)
    ctk.CTkButton(
        cache_actions_frame,
        text="Open Cache Folder",
        command=lambda: open_cache_folder(app)
    ).pack(side="left", fill="x", expand=True, padx=5, pady=5)

    # === IMAGE VIEWER ===
    image_viewer_frame = ctk.CTkFrame(image_viewer_section)
    image_viewer_frame.pack(fill="x", padx=10, pady=10)
    ctk.CTkLabel(
        image_viewer_frame,
        text="Image viewer",
        font=pref_heading_font,
    ).pack(anchor="w", padx=5, pady=(4, 6))

    image_viewer_pyglet_var = ctk.BooleanVar(
        value=getattr(app, "image_viewer_use_pyglet", False)
    )
    switch_row = ctk.CTkFrame(image_viewer_frame, fg_color="transparent")
    switch_row.pack(anchor="w", fill="x", padx=10, pady=(0, 4))

    ctk.CTkLabel(
        switch_row,
        text="GPU Accelerated Viewer (Experimental)",
        font=("Helvetica", 13),
        text_color=("gray20", "gray80"),
    ).pack(side="left", padx=(0, 16))
    ctk.CTkSwitch(
        switch_row,
        text="",
        variable=image_viewer_pyglet_var,
        onvalue=True,
        offvalue=False,
    ).pack(side="left")

    ctk.CTkLabel(
        image_viewer_frame,
        text="Warning: May cause freezes on laptops with hybrid graphics.",
        font=("Helvetica", 11),
        text_color=("gray35", "gray65"),
        wraplength=520,
        justify="left",
    ).pack(anchor="w", padx=10, pady=(2, 6))

    image_viewer_fs_var = ctk.BooleanVar(
        value=bool(getattr(app, "image_viewer_open_fullscreen", True))
    )
    ctk.CTkCheckBox(
        image_viewer_frame,
        text="Open images in fullscreen",
        variable=image_viewer_fs_var,
    ).pack(anchor="w", padx=10, pady=(4, 2))
    ctk.CTkLabel(
        image_viewer_frame,
        text="When off, opens a window sized to the image (fits the screen).",
        font=("Helvetica", 11),
        text_color=("gray35", "gray65"),
        wraplength=520,
        justify="left",
    ).pack(anchor="w", padx=10, pady=(2, 6))

    # === GENERAL OPTIONS ===
    general_options_frame = ctk.CTkFrame(general_section)
    general_options_frame.pack(fill="both", expand=True, padx=10, pady=10)
    ctk.CTkLabel(general_options_frame, text="General Options", font=pref_heading_font).pack(anchor="w", padx=5, pady=5)

    memory_cache_var = ctk.BooleanVar(value=app.memory_cache)
    memory_cache_checkbox = ctk.CTkCheckBox(general_options_frame, text="Enable Memory Cache", variable=memory_cache_var)
    memory_cache_checkbox.pack(anchor="w", padx=10, pady=5)

    auto_play_var = tk.BooleanVar(value=app.auto_play)
    ctk.CTkCheckBox(general_options_frame, text="Start Play Video Automatically", variable=auto_play_var).pack(anchor="w", padx=5, pady=5)
    preview_window_strip_limit_var = ctk.BooleanVar(
        value=bool(getattr(app, "preview_window_strip_limit", True))
    )
    ctk.CTkCheckBox(
        general_options_frame,
        text="Preview window strip limit",
        variable=preview_window_strip_limit_var,
    ).pack(anchor="w", padx=5, pady=5)
    play_broken_videos_var = ctk.BooleanVar(
        value=bool(getattr(app, "play_broken_videos", True))
    )
    ctk.CTkCheckBox(
        general_options_frame,
        text="Play broken videos (if possible)",
        variable=play_broken_videos_var,
    ).pack(anchor="w", padx=5, pady=5)
    
    
    # Player Interface Settings

    interface_frame = ctk.CTkFrame(interface_section)
    interface_frame.pack(fill="x", pady=10)

    ctk.CTkLabel(interface_frame, text="Player Interface Settings", font=pref_heading_font).pack(
        anchor="w", padx=10, pady=(8, 4)
    )

    def _pref_spinner_row(parent, label, value, lo, hi, on_change):
        """Label + − / value / + spinner row (shows numeric value)."""
        row = ctk.CTkFrame(parent, fg_color="transparent")
        row.pack(fill="x", padx=12, pady=(6, 2))
        ctk.CTkLabel(row, text=label, anchor="w").pack(side="left", fill="x", expand=True)

        ctrl = ctk.CTkFrame(row, fg_color="transparent")
        ctrl.pack(side="right")
        var = tk.StringVar(value=str(int(value)))

        def _apply(_event=None):
            try:
                v = int(float(var.get().strip()))
            except (TypeError, ValueError):
                v = int(value)
            v = max(int(lo), min(int(hi), v))
            var.set(str(v))
            try:
                on_change(v)
            except Exception:
                logging.debug("pref spinner on_change failed", exc_info=True)

        def _bump(delta):
            try:
                cur = int(float(var.get().strip()))
            except (TypeError, ValueError):
                cur = int(lo)
            var.set(str(max(int(lo), min(int(hi), cur + int(delta)))))
            _apply()

        ctk.CTkButton(
            ctrl, text="−", width=30, height=28, command=lambda: _bump(-1)
        ).pack(side="left", padx=(0, 3))
        entry = ctk.CTkEntry(ctrl, textvariable=var, width=56, justify="center", height=28)
        entry.pack(side="left")
        entry.bind("<Return>", _apply)
        entry.bind("<FocusOut>", _apply)
        ctk.CTkButton(
            ctrl, text="+", width=30, height=28, command=lambda: _bump(1)
        ).pack(side="left", padx=(3, 0))
        return var

    _pref_spinner_row(
        interface_frame,
        "Left panel font size",
        app.base_font_size,
        8,
        30,
        app.set_tree_font_size,
    )
    _pref_spinner_row(
        interface_frame,
        "Right panel font size",
        app.thumbFontSize,
        7,
        20,
        app.set_thumb_font_size,
    )

    # --- Wide folders (visually separated) ---
    wide_block = ctk.CTkFrame(interface_frame, fg_color=("gray85", "gray22"), corner_radius=8)
    wide_block.pack(fill="x", padx=10, pady=(14, 10))
    ctk.CTkLabel(
        wide_block,
        text="Wide folders",
        font=pref_heading_font,
        anchor="w",
    ).pack(anchor="w", padx=12, pady=(10, 2))
    ctk.CTkLabel(
        wide_block,
        text="Title, description and thumbnail strip spacing",
        text_color=("gray40", "gray65"),
        anchor="w",
        font=("Helvetica", 12),
    ).pack(anchor="w", padx=12, pady=(0, 6))

    _pref_spinner_row(
        wide_block,
        "Title size",
        int(getattr(app, "vg_wide_title_font_size", 12) or 12),
        10,
        28,
        app.set_wide_folder_title_font_size,
    )
    _pref_spinner_row(
        wide_block,
        "Description size",
        int(getattr(app, "vg_wide_stats_font_size", 9) or 9),
        8,
        20,
        app.set_wide_folder_stats_font_size,
    )
    _pref_spinner_row(
        wide_block,
        "Horizontal image spacing (px)",
        int(getattr(app, "wide_folder_gap", 15) or 15),
        0,
        40,
        app.set_wide_folder_gap,
    )
    ctk.CTkLabel(wide_block, text="").pack(pady=4)  # bottom padding inside card

    # Debug strip chrome — only visible when app started with run_debug.bat (--debug)
    if debug_section is not None:
        debug_frame = ctk.CTkFrame(debug_section)
        debug_frame.pack(fill="x", pady=10)
        ctk.CTkLabel(
            debug_frame,
            text="Wide folder strip (debug)",
            font=pref_heading_font,
        ).pack(anchor="w", padx=10, pady=(8, 2))
        ctk.CTkLabel(
            debug_frame,
            text="Visible only when launched via run_debug.bat. Values still persist in settings.json.",
            text_color=("gray40", "gray65"),
            anchor="w",
            font=("Helvetica", 12),
            wraplength=420,
            justify="left",
        ).pack(anchor="w", padx=10, pady=(0, 8))

        _dbg_color_row = ctk.CTkFrame(debug_frame, fg_color="transparent")
        _dbg_color_row.pack(fill="x", padx=12, pady=(6, 2))
        ctk.CTkLabel(_dbg_color_row, text="Container color (#RRGGBB)", anchor="w").pack(
            side="left", fill="x", expand=True
        )
        _tile_bg_var = tk.StringVar(
            value=str(getattr(app, "wide_folder_tile_bg", "#000000") or "#000000")
        )
        _tile_bg_entry = ctk.CTkEntry(
            _dbg_color_row, textvariable=_tile_bg_var, width=96, justify="center", height=28
        )
        _tile_bg_entry.pack(side="right")

        def _apply_tile_bg(_event=None):
            try:
                app.set_wide_folder_tile_bg(_tile_bg_var.get())
                _tile_bg_var.set(str(getattr(app, "wide_folder_tile_bg", "#000000")))
            except Exception:
                logging.debug("debug tile bg apply failed", exc_info=True)

        _tile_bg_entry.bind("<Return>", _apply_tile_bg)
        _tile_bg_entry.bind("<FocusOut>", _apply_tile_bg)

        def _set_tile_opacity_pct(pct: int):
            app.set_wide_folder_tile_bg_alpha(int(round(max(0, min(100, int(pct))) * 2.55)))

        _cur_alpha = int(getattr(app, "wide_folder_tile_bg_alpha", 255) or 255)
        _pref_spinner_row(
            debug_frame,
            "Container opacity (%)",
            int(round(_cur_alpha / 2.55)),
            0,
            100,
            _set_tile_opacity_pct,
        )
        _pref_spinner_row(
            debug_frame,
            "Side pad past first/last thumb (px)",
            int(getattr(app, "wide_folder_strip_end_pad_px", 40) or 40),
            0,
            120,
            app.set_wide_folder_strip_end_pad,
        )
        _pref_spinner_row(
            debug_frame,
            "Tile inset / frame (px)",
            int(getattr(app, "wide_folder_tile_inset_px", 8) or 8),
            0,
            24,
            app.set_wide_folder_tile_inset,
        )
        _pref_spinner_row(
            debug_frame,
            "Vertical spacing between rows (px)",
            int(getattr(app, "vg_wide_inter_row_gap", 10) or 10),
            0,
            80,
            app.set_wide_folder_inter_row_gap,
        )

        ctk.CTkLabel(
            debug_frame,
            text="SeedVR / RIFE promo strip",
            font=("Helvetica", 13),
            anchor="w",
        ).pack(anchor="w", padx=12, pady=(12, 2))
        _pref_spinner_row(
            debug_frame,
            "Promo strip side pad (px each side)",
            int(getattr(app, "promo_strip_pad_x", 4) or 0),
            0,
            40,
            app.set_promo_strip_pad_x,
        )
        _pref_spinner_row(
            debug_frame,
            "Promo strip top pad (px)",
            int(getattr(app, "promo_strip_pad_top", 4) or 0),
            0,
            40,
            app.set_promo_strip_pad_top,
        )

        ctk.CTkLabel(
            debug_frame,
            text="Title / filmstrip divider",
            font=("Helvetica", 13),
            anchor="w",
        ).pack(anchor="w", padx=12, pady=(12, 2))

        _div_show_var = tk.BooleanVar(
            value=bool(getattr(app, "wide_folder_show_divider", False))
        )

        def _on_div_show():
            try:
                app.set_wide_folder_show_divider(bool(_div_show_var.get()))
            except Exception:
                logging.debug("debug divider show apply failed", exc_info=True)

        ctk.CTkCheckBox(
            debug_frame,
            text="Show divider",
            variable=_div_show_var,
            command=_on_div_show,
        ).pack(anchor="w", padx=12, pady=(4, 2))

        _div_color_row = ctk.CTkFrame(debug_frame, fg_color="transparent")
        _div_color_row.pack(fill="x", padx=12, pady=(6, 2))
        ctk.CTkLabel(_div_color_row, text="Divider color (#RRGGBB)", anchor="w").pack(
            side="left", fill="x", expand=True
        )
        _div_color_var = tk.StringVar(
            value=str(getattr(app, "wide_folder_divider_color", "#4a5056") or "#4a5056")
        )
        _div_color_entry = ctk.CTkEntry(
            _div_color_row, textvariable=_div_color_var, width=96, justify="center", height=28
        )
        _div_color_entry.pack(side="right")

        def _apply_div_color(_event=None):
            try:
                app.set_wide_folder_divider_color(_div_color_var.get())
                _div_color_var.set(str(getattr(app, "wide_folder_divider_color", "#4a5056")))
            except Exception:
                logging.debug("debug divider color apply failed", exc_info=True)

        _div_color_entry.bind("<Return>", _apply_div_color)
        _div_color_entry.bind("<FocusOut>", _apply_div_color)

        _pref_spinner_row(
            debug_frame,
            "Divider width (px)",
            int(getattr(app, "wide_folder_divider_width", 1) or 1),
            1,
            12,
            app.set_wide_folder_divider_width,
        )

        ctk.CTkLabel(
            debug_frame,
            text="Card outline (idle / selection)",
            font=("Helvetica", 13),
            anchor="w",
        ).pack(anchor="w", padx=12, pady=(12, 2))

        _pref_spinner_row(
            debug_frame,
            "Default border width (px)",
            int(getattr(app, "wide_folder_borderWidth", 0) or 0),
            0,
            10,
            app.set_wide_folder_border_width,
        )
        _idle_border_row = ctk.CTkFrame(debug_frame, fg_color="transparent")
        _idle_border_row.pack(fill="x", padx=12, pady=(6, 2))
        ctk.CTkLabel(_idle_border_row, text="Default border color (#RRGGBB)", anchor="w").pack(
            side="left", fill="x", expand=True
        )
        _idle_border_var = tk.StringVar(
            value=str(getattr(app, "wide_folder_borderColor", "#555555") or "#555555")
        )
        _idle_border_entry = ctk.CTkEntry(
            _idle_border_row, textvariable=_idle_border_var, width=96, justify="center", height=28
        )
        _idle_border_entry.pack(side="right")

        def _apply_idle_border(_event=None):
            try:
                app.set_wide_folder_border_color(_idle_border_var.get())
                _idle_border_var.set(str(getattr(app, "wide_folder_borderColor", "#555555")))
            except Exception:
                logging.debug("debug idle border color apply failed", exc_info=True)

        _idle_border_entry.bind("<Return>", _apply_idle_border)
        _idle_border_entry.bind("<FocusOut>", _apply_idle_border)

        _pref_spinner_row(
            debug_frame,
            "Selection border width (px)",
            int(getattr(app, "wide_folder_sel_outline_width", 3) or 3),
            1,
            10,
            app.set_wide_folder_sel_outline_width,
        )
        _sel_border_row = ctk.CTkFrame(debug_frame, fg_color="transparent")
        _sel_border_row.pack(fill="x", padx=12, pady=(6, 2))
        ctk.CTkLabel(_sel_border_row, text="Selection border color (#RRGGBB)", anchor="w").pack(
            side="left", fill="x", expand=True
        )
        _sel_border_var = tk.StringVar(
            value=str(getattr(app, "wide_folder_sel_outline_color", getattr(app, "thumbSelColor", "#4f575f")) or getattr(app, "thumbSelColor", "#4f575f"))
        )
        _sel_border_entry = ctk.CTkEntry(
            _sel_border_row, textvariable=_sel_border_var, width=96, justify="center", height=28
        )
        _sel_border_entry.pack(side="right")

        def _apply_sel_border(_event=None):
            try:
                app.set_wide_folder_sel_outline_color(_sel_border_var.get())
                _sel_border_var.set(str(getattr(app, "wide_folder_sel_outline_color", getattr(app, "thumbSelColor", "#4f575f"))))
            except Exception:
                logging.debug("debug sel border color apply failed", exc_info=True)

        _sel_border_entry.bind("<Return>", _apply_sel_border)
        _sel_border_entry.bind("<FocusOut>", _apply_sel_border)

        ctk.CTkLabel(debug_frame, text="").pack(pady=4)

    # === FILE OPERATIONS (collapsible) ===
    advanced_outer = ctk.CTkFrame(file_ops_section)
    advanced_outer.pack(fill="x", padx=10, pady=(5, 5))
    adv_open = {"v": False}
    adv_body = ctk.CTkFrame(advanced_outer)

    dnd_confirm_var = ctk.BooleanVar(value=getattr(app, "dnd_confirm_dialogs", True))
    delete_to_trash_var = ctk.BooleanVar(
        value=bool(getattr(app, "delete_to_trash", True))
    )

    def _toggle_advanced():
        adv_open["v"] = not adv_open["v"]
        if adv_open["v"]:
            adv_body.pack(fill="x", padx=0, pady=(4, 0))
            adv_toggle_btn.configure(text="File operations  ▼")
        else:
            adv_body.pack_forget()
            adv_toggle_btn.configure(text="File operations  ▶")

    adv_toggle_btn = ctk.CTkButton(
        advanced_outer,
        text="File operations  ▶",
        command=_toggle_advanced,
        fg_color=("gray75", "gray25"),
        anchor="w",
        height=32,
    )
    adv_toggle_btn.pack(fill="x")
    _toggle_advanced()

    ctk.CTkLabel(
        adv_body,
        text="Delete behavior",
        font=("Helvetica", 14),
    ).pack(anchor="w", padx=8, pady=(4, 2))
    ctk.CTkCheckBox(
        adv_body,
        text="Move deleted items to Recycle Bin (recommended)",
        variable=delete_to_trash_var,
    ).pack(anchor="w", padx=12, pady=4)

    ctk.CTkLabel(
        adv_body,
        text="Drag and drop",
        font=("Helvetica", 14),
    ).pack(anchor="w", padx=8, pady=(4, 2))
    ctk.CTkCheckBox(
        adv_body,
        text="Confirm before each drag-and-drop copy/move",
        variable=dnd_confirm_var,
    ).pack(anchor="w", padx=12, pady=4)
    copy_move_captions_var = ctk.BooleanVar(
        value=bool(getattr(app, "copy_move_with_captions", True))
    )
    ctk.CTkCheckBox(
        adv_body,
        text="Include caption (.txt) when copying/moving images and videos",
        variable=copy_move_captions_var,
    ).pack(anchor="w", padx=12, pady=4)
    ctk.CTkLabel(
        adv_body,
        text=(
            "Internal (thumbnails / folder tree): no modifier = Move, Ctrl = Copy.\n"
            "From Windows Explorer: no modifier = Copy, Shift = Move.\n"
            "Caption sidecars use the same stem (photo.png → photo.txt, clip.mp4 → clip.txt)."
        ),
        font=("Helvetica", 12),
        text_color=("gray30", "gray70"),
        justify="left",
        anchor="w",
    ).pack(anchor="w", padx=12, pady=(0, 8))

    ctk.CTkLabel(
        adv_body,
        text="Folder browser",
        font=("Helvetica", 14),
    ).pack(anchor="w", padx=8, pady=(4, 2))
    auto_refresh_folder_var = ctk.BooleanVar(
        value=bool(getattr(app, "auto_refresh_folder", False))
    )
    ctk.CTkCheckBox(
        adv_body,
        text="Auto-refresh when files change in the current folder",
        variable=auto_refresh_folder_var,
    ).pack(anchor="w", padx=12, pady=4)
    ctk.CTkLabel(
        adv_body,
        text=(
            "Experimental — reloads the whole grid (can flicker). "
            "Prefer toolbar Refresh / F5. Uses a long debounce when enabled."
        ),
        font=("Helvetica", 12),
        text_color=("gray30", "gray70"),
        justify="left",
        anchor="w",
    ).pack(anchor="w", padx=12, pady=(0, 8))

    def save_and_close_action():
        app.dnd_confirm_dialogs = dnd_confirm_var.get()
        app.copy_move_with_captions = bool(copy_move_captions_var.get())
        app.delete_to_trash = bool(delete_to_trash_var.get())
        app.auto_refresh_folder = bool(auto_refresh_folder_var.get())
        if app.auto_refresh_folder:
            cd = getattr(app, "current_directory", None)
            if cd and hasattr(app, "start_directory_watcher"):
                app.start_directory_watcher(cd)
        elif hasattr(app, "stop_directory_watcher"):
            app.stop_directory_watcher()
        app.play_broken_videos = bool(play_broken_videos_var.get())
        app.preview_window_strip_limit = bool(preview_window_strip_limit_var.get())
        if getattr(app, "info_panel", None) and hasattr(app.info_panel, "multiTimeline_limit_var"):
            app.info_panel.multiTimeline_limit_var.set(app.preview_window_strip_limit)
        if hasattr(app, "play_broken_videos_var"):
            app.play_broken_videos_var.set(app.play_broken_videos)
        app.image_viewer_use_pyglet = image_viewer_pyglet_var.get()
        app.image_viewer_open_fullscreen = bool(image_viewer_fs_var.get())
        app.video_show_hud = hud_enabled_var.get()
        app.gpu_upscale = gpu_upscale_var.get()
        app.vlc_enable_postproc = vlc_postproc_var.get()
        app.vlc_postproc_quality = int(vlc_postproc_quality_var.get())
        app.vlc_postproc_quality = max(0, min(6, app.vlc_postproc_quality))
        app.vlc_enable_gradfun = vlc_gradfun_var.get()
        app.vlc_enable_deinterlace = vlc_deinterlace_var.get()
        app.vlc_skiploopfilter_disable = vlc_skiploopfilter_var.get()
        try:
            app.search_results_page_size = max(1, int(search_results_page_size_var.get()))
        except (TypeError, ValueError):
            app.search_results_page_size = 250
        # 1. Call the original save_preferences function (defined elsewhere)
        save_preferences(
            app,
            thumbnail_format_var.get(),
            cache_path_var.get(),
            auto_play_var.get(),
            memory_cache_var.get(),
            capture_method_var.get(),
            video_output_var.get(),
            audio_output_var.get(),
            hardware_decoding_var.get(),
            audio_device_var.get(),
            thumbnail_size_var.get(),
            app.thumbnail_time_var.get() / 100.0  # Pass the slider value correctly
        )
        
        on_close()        

    # === SAVE BUTTONS ===
    button_frame = ctk.CTkFrame(preferences_window)
    button_frame.pack(fill="x", padx=8, pady=(0, 8))
    ctk.CTkButton(
        button_frame,
        text="Save and Close",
        command=save_and_close_action
    ).pack(side="right", fill="x", padx=4, pady=5)

    _compact_preferences_tree(preferences_window)
    _show_preferences_section("Video Options")






def list_audio_devices():
    """Query and return list of audio device names. Requires sounddevice (sd)."""
    try:
        import sounddevice as sd
        devices = sd.query_devices()
        device_list = [device['name'] for device in devices]
        return device_list
    except ImportError:
        return []


def collect_file_info_display(app) -> dict:
    """Snapshot View → Show for files checkbox states (excludes derived all_fields)."""
    keys = ("name", "path", "duration", "file_size", "date_time", "dimensions", "keywords")
    defaults = {
        "name": True,
        "path": False,
        "duration": True,
        "file_size": False,
        "date_time": False,
        "dimensions": False,
        "keywords": True,
    }
    out = {}
    vars_map = getattr(app, "file_info_vars", {}) or {}
    for key in keys:
        var = vars_map.get(key)
        if var is None:
            continue
        try:
            out[key] = bool(var.get())
        except Exception:
            out[key] = defaults.get(key, False)
    return out


def apply_file_info_display(app, saved) -> None:
    """Restore View → Show for files checkbox states from settings."""
    keys = ("name", "path", "duration", "file_size", "date_time", "dimensions", "keywords")
    defaults = {
        "name": True,
        "path": False,
        "duration": True,
        "file_size": False,
        "date_time": False,
        "dimensions": False,
        "keywords": True,
    }
    if not isinstance(saved, dict):
        saved = {}
    vars_map = getattr(app, "file_info_vars", {}) or {}
    if not vars_map:
        return
    for key in keys:
        var = vars_map.get(key)
        if var is None:
            continue
        var.set(bool(saved.get(key, defaults.get(key, False))))
    all_checked = all(vars_map[k].get() for k in keys if k in vars_map)
    if "all_fields" in vars_map:
        vars_map["all_fields"].set(all_checked)


def _spandrel_post_process_for_save(app) -> dict:
    from spandrel_post_process import post_process_from_controller

    return post_process_from_controller(app)


def save_preferences(app,thumbnail_format,cache_path,auto_play,memory_cache,capture_method,video_output,audio_output,hardware_decoding,audio_device,thumbnail_size,thumbnail_time):
    selected_audio_device = app.audio_device_var.get()
    audio_device_id = selected_audio_device.split('(')[-1].strip(')')

    _sort_keys = ("Filename", "Size", "Date", "Dimensions", "File Type", "Rating")
    _sort_val = (
        app.sort_option.get()
        if getattr(app, "sort_option", None) is not None
        else getattr(app, "_pending_sort_option", "Filename")
    )
    if _sort_val not in _sort_keys:
        _sort_val = getattr(app, "_last_sort_key", None)
        if _sort_val not in _sort_keys:
            _sort_val = getattr(app, "_pending_sort_option", "Filename")
            if _sort_val not in _sort_keys:
                _sort_val = "Filename"

    _sp_pp = _spandrel_post_process_for_save(app)
    preferences = {
        "capture_method": app.capture_method_var.get(),
        "thumbnail_size": f"{app.thumbnail_size[0]}x{app.thumbnail_size[1]}",
        "thumbnail_format": thumbnail_format,
        "thumbnail_cache_path": cache_path,
        "memory_cache": memory_cache,
        "auto_play": auto_play,
        "video_output": app.video_output_var.get(),
        "audio_output": app.audio_output_var.get(),
        "hardware_decoding": app.hardware_decoding_var.get(),
        "audio_device": audio_device_id,  # Save device ID
        "thumbnail_time": app.thumbnail_time_var.get() / 100,  # Store as a percentage (0.0 to 1.0)
        "numwidefolders_in_col": app.numwidefolders_in_col,
        "vg_wide_preview_count": int(getattr(app, "vg_wide_preview_count", 5) or 5),
        "wide_folders_check_var": app.wide_folders_check_var.get(),
        "widefolder_size": f"{app.widefolder_size[0]}x{app.widefolder_size[1]}",
        "thumb_font_size": app.thumbFontSize,
        "vg_wide_title_font_size": int(getattr(app, "vg_wide_title_font_size", 12) or 12),
        "vg_wide_stats_font_size": int(getattr(app, "vg_wide_stats_font_size", 9) or 9),
        "wide_folder_gap": int(getattr(app, "wide_folder_gap", 15) or 15),
        "wide_folder_tile_bg": str(getattr(app, "wide_folder_tile_bg", "#000000") or "#000000"),
        "wide_folder_tile_bg_alpha": int(getattr(app, "wide_folder_tile_bg_alpha", 255) or 255),
        "wide_folder_strip_end_pad_px": int(getattr(app, "wide_folder_strip_end_pad_px", 40) or 40),
        "promo_strip_pad_x": int(getattr(app, "promo_strip_pad_x", 4) or 0),
        "promo_strip_pad_top": int(getattr(app, "promo_strip_pad_top", 4) or 0),
        "wide_folder_tile_inset_px": int(getattr(app, "wide_folder_tile_inset_px", 8) or 8),
        "wide_folder_show_divider": bool(getattr(app, "wide_folder_show_divider", False)),
        "wide_folder_divider_color": str(
            getattr(app, "wide_folder_divider_color", "#4a5056") or "#4a5056"
        ),
        "wide_folder_divider_width": int(getattr(app, "wide_folder_divider_width", 1) or 1),
        "vg_wide_inter_row_gap": int(getattr(app, "vg_wide_inter_row_gap", 10) or 10),
        "wide_folder_borderWidth": int(getattr(app, "wide_folder_borderWidth", 0) or 0),
        "wide_folder_borderColor": str(
            getattr(app, "wide_folder_borderColor", "#555555") or "#555555"
        ),
        "wide_folder_sel_outline_width": int(
            getattr(app, "wide_folder_sel_outline_width", 3) or 3
        ),
        "wide_folder_sel_outline_color": str(
            getattr(app, "wide_folder_sel_outline_color", getattr(app, "thumbSelColor", "#4f575f"))
            or getattr(app, "thumbSelColor", "#4f575f")
        ),
        "tree_font_size": app.base_font_size,
        "info_panel_expanded": app.info_panel_container.expanded if app.info_panel_container else True,
        "timeline_widget_expanded": app.timeline_container.expanded if app.timeline_container else True,
        "bottom_panel_mode": getattr(app, "bottom_panel_mode", "Timeline"),
        "captions_mode_enabled": (
            bool(app.captions_mode_enabled_var.get())
            if getattr(app, "captions_mode_enabled_var", None) is not None
            else False
        ),
        "caption_autosave": (
            bool(app.caption_autosave_var.get())
            if getattr(app, "caption_autosave_var", None) is not None
            else True
        ),
        "prompt_autoload": (
            bool(app.prompt_autoload_var.get())
            if getattr(app, "prompt_autoload_var", None) is not None
            else True
        ),
        "info_panel_restore_height": (
            app.info_panel_container.get_restore_height()
            if app.info_panel_container and hasattr(app.info_panel_container, "get_restore_height")
            else 150
        ),
        "timeline_widget_restore_height": (
            app.timeline_container.get_restore_height()
            if app.timeline_container and hasattr(app.timeline_container, "get_restore_height")
            else 150
        ),
        "video_show_hud": getattr(app, "video_show_hud", True),
        "gpu_upscale": getattr(app, "gpu_upscale", False),
        "vlc_enable_postproc": getattr(app, "vlc_enable_postproc", False),
        "vlc_postproc_quality": int(getattr(app, "vlc_postproc_quality", 6)),
        "vlc_enable_gradfun": getattr(app, "vlc_enable_gradfun", False),
        "vlc_enable_deinterlace": getattr(app, "vlc_enable_deinterlace", False),
        "vlc_skiploopfilter_disable": getattr(app, "vlc_skiploopfilter_disable", False),
        "preview_auto_play": (
            app.info_panel.preview_auto_play_var.get()
            if getattr(app, "info_panel", None) and hasattr(app.info_panel, "preview_auto_play_var")
            else True
        ),
        "play_broken_videos": bool(getattr(app, "play_broken_videos", True)),
        "timeline_strip_count": getattr(app, "timeline_strip_count", 20),
        "preview_window_strip_limit": bool(getattr(app, "preview_window_strip_limit", True)),
        "search_results_page_size": int(getattr(app, "search_results_page_size", 250)),
        "dnd_confirm_dialogs": getattr(app, "dnd_confirm_dialogs", True),
        "copy_move_with_captions": bool(getattr(app, "copy_move_with_captions", True)),
        "delete_to_trash": bool(getattr(app, "delete_to_trash", True)),
        "auto_refresh_folder": bool(getattr(app, "auto_refresh_folder", False)),
        "sort_option": _sort_val,
        "sort_reverse": bool(getattr(app, "sort_reverse", False)),
        "image_viewer_use_pyglet": bool(getattr(app, "image_viewer_use_pyglet", False)),
        "image_viewer_open_fullscreen": bool(
            getattr(app, "image_viewer_open_fullscreen", True)
        ),
        "seedvr2_weights_dir": getattr(app, "seedvr2_weights_dir", "") or default_weights_dir(),
        "seedvr2_runner_dir": getattr(app, "seedvr2_runner_dir", "") or "",
        "seedvr2_python": getattr(app, "seedvr2_python", "") or "",
        "seedvr2_cuda_device": str(getattr(app, "seedvr2_cuda_device", "0") or "0"),
        "birefnet_cuda_device": str(getattr(app, "birefnet_cuda_device", "0") or "0"),
        "birefnet_model_variant": str(
            getattr(app, "birefnet_model_variant", "general") or "general"
        ),
        "birefnet_mask_feather": int(getattr(app, "birefnet_mask_feather", 0) or 0),
        "birefnet_mask_threshold": int(getattr(app, "birefnet_mask_threshold", 0) or 0),
        "birefnet_mask_morph": int(getattr(app, "birefnet_mask_morph", 0) or 0),
        "birefnet_advanced_open": bool(getattr(app, "birefnet_advanced_open", False)),
        "birefnet_suffix": str(getattr(app, "birefnet_suffix", "_nobg") or "_nobg"),
        "birefnet_bg_mode": (
            "color"
            if str(getattr(app, "birefnet_bg_mode", "transparent") or "transparent").strip().lower()
            == "color"
            else "transparent"
        ),
        "birefnet_bg_color": str(getattr(app, "birefnet_bg_color", "#FFFFFF") or "#FFFFFF"),
        "seedvr2_dit_model": getattr(app, "seedvr2_dit_model", "") or DEFAULT_DIT_MODEL,
        "seedvr2_keep_vram": bool(getattr(app, "seedvr2_keep_vram", False)),
        "fast_upscale_backend": (
            "topaz"
            if str(getattr(app, "fast_upscale_backend", "spandrel") or "")
            .strip()
            .lower()
            == "topaz"
            else "spandrel"
        ),
        "spandrel_model": str(getattr(app, "spandrel_model", "") or ""),
        "spandrel_models_dir": str(getattr(app, "spandrel_models_dir", "") or ""),
        "spandrel_model_filter": str(getattr(app, "spandrel_model_filter", "") or ""),
        "spandrel_scale_mode": str(
            getattr(app, "spandrel_scale_mode", "Model") or "Model"
        ),
        "spandrel_custom_scale": float(
            getattr(app, "spandrel_custom_scale", 3) or 3
        ),
        "spandrel_tiling": bool(getattr(app, "spandrel_tiling", False)),
        "spandrel_advanced_open": bool(getattr(app, "spandrel_advanced_open", False)),
        "spandrel_show_preview": bool(getattr(app, "spandrel_show_preview", True)),
        "spandrel_tile_size": int(getattr(app, "spandrel_tile_size", 512) or 512),
        "spandrel_max_tile": (
            (lambda n: n if n in (0, 256, 512, 768, 1024) else 0)(
                int(getattr(app, "spandrel_max_tile", 0) or 0)
            )
            if str(getattr(app, "spandrel_max_tile", 0) or "0").lstrip("-").isdigit()
            else 0
        ),
        "spandrel_cuda_device": str(getattr(app, "spandrel_cuda_device", "0") or "0"),
        "spandrel_output_format": (
            lambda f: (
                "jpg"
                if f in ("jpg", "jpeg")
                else f if f in ("png", "tiff", "webp") else "jpg"
            )
        )(str(getattr(app, "spandrel_output_format", "jpg") or "jpg").strip().lower()),
        "spandrel_output_quality": (
            (lambda n: max(1, min(100, n)))(
                int(getattr(app, "spandrel_output_quality", 92) or 92)
            )
            if str(getattr(app, "spandrel_output_quality", 92) or "92")
            .lstrip("-")
            .isdigit()
            else 92
        ),
        "spandrel_png_compress": (
            (lambda n: max(0, min(9, n)))(
                int(getattr(app, "spandrel_png_compress", 3) or 3)
            )
            if str(getattr(app, "spandrel_png_compress", 3) or "3")
            .lstrip("-")
            .isdigit()
            else 3
        ),
        "spandrel_post_process": dict(_sp_pp),
        "spandrel_sharpen_enabled": bool(_sp_pp.get("enabled")),
        "spandrel_sharpen_amount": max(
            0, min(100, int(round(float(_sp_pp.get("sharpen_strength") or 35))))
        ),
        "spandrel_model_meta": (
            getattr(app, "spandrel_model_meta", None)
            if isinstance(getattr(app, "spandrel_model_meta", None), dict)
            else {}
        ),
        "spandrel_model_sort": (
            str(getattr(app, "spandrel_model_sort", "Name") or "Name").strip()
            if str(getattr(app, "spandrel_model_sort", "Name") or "Name").strip()
            in ("Name", "Rating", "Speed")
            else "Name"
        ),
        "spandrel_favorite_presets": (
            list(getattr(app, "spandrel_favorite_presets", None) or [])
            if isinstance(getattr(app, "spandrel_favorite_presets", None), list)
            else []
        ),
        "topaz_scale": int(getattr(app, "topaz_scale", 4) or 4),
        "topaz_model": str(
            getattr(app, "topaz_model", "High Fidelity V2") or "High Fidelity V2"
        ),
        "topaz_output_format": (
            lambda f: (
                "jpg"
                if f in ("jpg", "jpeg")
                else f if f in ("png", "tiff", "webp") else "png"
            )
        )(str(getattr(app, "topaz_output_format", "png") or "png").strip().lower()),
        "topaz_favorite_presets": (
            list(getattr(app, "topaz_favorite_presets", None) or [])
            if isinstance(getattr(app, "topaz_favorite_presets", None), list)
            else []
        ),
        "fast_upscale_suffix": str(getattr(app, "fast_upscale_suffix", "") or ""),
        "topaz_suffix": str(getattr(app, "topaz_suffix", "") or ""),
        "file_info_display": collect_file_info_display(app),
    }
    # Save splitter positions (fractions 0-1) when panes are visible
    try:
        if hasattr(app, "paned_window") and app.paned_window.winfo_exists():
            pw = app.paned_window.winfo_width()
            if pw > 10:
                coord = app.paned_window.sash_coord(0)
                if coord:
                    preferences["splitter_main_fraction"] = coord[0] / pw
                    logging.info(f"[SPLITTER SAVE] main: coord={coord}, width={pw} -> fraction={preferences['splitter_main_fraction']:.4f}")
        if hasattr(app, "left_split") and app.left_split.winfo_exists() and len(app.left_split.panes()) > 1:
            # Collapsed proxy sash (~0.98) must not overwrite the real expanded fraction.
            info_panel = getattr(app, "info_panel_container", None)
            if info_panel is None or getattr(info_panel, "expanded", True):
                lh = app.left_split.winfo_height()
                if lh > 10:
                    coord = app.left_split.sash_coord(0)
                    if coord:
                        preferences["splitter_left_fraction"] = coord[1] / lh
                        logging.info(f"[SPLITTER SAVE] left: coord={coord}, height={lh} -> fraction={preferences['splitter_left_fraction']:.4f}")
        if hasattr(app, "right_split") and app.right_split.winfo_exists() and len(app.right_split.panes()) > 1:
            timeline_panel = getattr(app, "timeline_container", None)
            if timeline_panel is None or getattr(timeline_panel, "expanded", True):
                rh = app.right_split.winfo_height()
                if rh > 10:
                    coord = app.right_split.sash_coord(0)
                    if coord:
                        preferences["splitter_right_fraction"] = coord[1] / rh
                        logging.info(f"[SPLITTER SAVE] right: coord={coord}, height={rh} -> fraction={preferences['splitter_right_fraction']:.4f}")
            else:
                logging.info("[SPLITTER SAVE] right: skipped (timeline collapsed)")
    except Exception as e:
        logging.info(f"[SPLITTER SAVE] Exception: {e}")

    # Ensure settings are handled as a dictionary
    if os.path.exists("settings.json"):
        with open("settings.json", "r") as pref_file:
            settings = json.load(pref_file)
            if not isinstance(settings, dict):
                settings = {}
    else:
        settings = {}

    # Preserve splitter values if we couldn't read them (e.g. during load, layout not ready)
    for key in ("splitter_main_fraction", "splitter_left_fraction", "splitter_right_fraction"):
        if key not in preferences and key in settings:
            preferences[key] = settings[key]

    logging.info(f"Saving preferences: {preferences}")  # Debug statement

    # Update the preferences in the settings dictionary
    settings.update(preferences)
    settings.pop("force_gpu_on_windows", None)  # legacy key no longer used
    settings.pop("multiTimeline_limit", None)  # renamed to preview_window_strip_limit

    # Save the updated settings
    with open("settings.json", "w") as pref_file:
        json.dump(settings, pref_file)

    # Update the app attributes with the saved preferences
    app.thumbnail_format = preferences["thumbnail_format"]
    # app.thumbnail_size = preferences["thumbnail_size"]
    app.capture_method = preferences["capture_method"]
    app.thumbnail_size = app.parse_thumbnail_size(preferences["thumbnail_size"])  # Parse back to tuple
    app.thumbnail_cache_path = preferences["thumbnail_cache_path"]
    app.auto_play = preferences["auto_play"]
    app.video_output = preferences["video_output"]
    app.audio_output = preferences["audio_output"]
    app.hardware_decoding = preferences["hardware_decoding"]
    app.audio_device = preferences["audio_device"]  # Update audio_device in app
    app.numwidefolders_in_col = preferences["numwidefolders_in_col"]
    _slots = int(preferences.get("vg_wide_preview_count", getattr(app, "vg_wide_preview_count", 5) or 5))
    app.vg_wide_preview_count = max(3, min(10, _slots))
    if hasattr(app, "wide_folder_preview_count_var"):
        try:
            app.wide_folder_preview_count_var.set(app.vg_wide_preview_count)
        except Exception:
            pass
    app.wide_folders_check_var.set(preferences["wide_folders_check_var"])
    app.widefolder_size = app.parse_thumbnail_size(preferences["widefolder_size"])  # Parse new tuple
    try:
        app.vg_wide_title_font_size = max(
            9, min(36, int(preferences.get("vg_wide_title_font_size", 12)))
        )
        app.vg_wide_stats_font_size = max(
            8, min(28, int(preferences.get("vg_wide_stats_font_size", 9)))
        )
        try:
            app.wide_folder_gap = max(
                0, min(40, int(preferences.get("wide_folder_gap", getattr(app, "wide_folder_gap", 15))))
            )
        except (TypeError, ValueError):
            app.wide_folder_gap = 15
        try:
            raw_bg = str(preferences.get("wide_folder_tile_bg", getattr(app, "wide_folder_tile_bg", "#000000")) or "#000000").strip()
            if not raw_bg.startswith("#"):
                raw_bg = "#" + raw_bg
            hx = raw_bg[1:]
            if len(hx) == 3:
                hx = "".join(c * 2 for c in hx)
            if len(hx) == 6:
                int(hx, 16)
                app.wide_folder_tile_bg = f"#{hx.lower()}"
        except (TypeError, ValueError):
            app.wide_folder_tile_bg = "#000000"
        try:
            app.wide_folder_tile_bg_alpha = max(
                0, min(255, int(preferences.get("wide_folder_tile_bg_alpha", getattr(app, "wide_folder_tile_bg_alpha", 255))))
            )
        except (TypeError, ValueError):
            app.wide_folder_tile_bg_alpha = 255
        try:
            app.wide_folder_strip_end_pad_px = max(
                0, min(120, int(preferences.get("wide_folder_strip_end_pad_px", getattr(app, "wide_folder_strip_end_pad_px", 40))))
            )
        except (TypeError, ValueError):
            app.wide_folder_strip_end_pad_px = 40
        try:
            app.promo_strip_pad_x = max(
                0, min(40, int(preferences.get("promo_strip_pad_x", getattr(app, "promo_strip_pad_x", 4))))
            )
        except (TypeError, ValueError):
            app.promo_strip_pad_x = 4
        try:
            app.promo_strip_pad_top = max(
                0, min(40, int(preferences.get("promo_strip_pad_top", getattr(app, "promo_strip_pad_top", 4))))
            )
        except (TypeError, ValueError):
            app.promo_strip_pad_top = 4
        try:
            app.wide_folder_tile_inset_px = max(
                0, min(24, int(preferences.get("wide_folder_tile_inset_px", getattr(app, "wide_folder_tile_inset_px", 8))))
            )
        except (TypeError, ValueError):
            app.wide_folder_tile_inset_px = 8
        app.wide_folder_show_divider = bool(
            preferences.get("wide_folder_show_divider", getattr(app, "wide_folder_show_divider", False))
        )
        app.vg_wide_show_divider = app.wide_folder_show_divider
        try:
            raw_div = str(
                preferences.get(
                    "wide_folder_divider_color",
                    getattr(app, "wide_folder_divider_color", "#4a5056"),
                )
                or "#4a5056"
            ).strip()
            if not raw_div.startswith("#"):
                raw_div = "#" + raw_div
            hx = raw_div[1:]
            if len(hx) == 3:
                hx = "".join(c * 2 for c in hx)
            if len(hx) == 6:
                int(hx, 16)
                app.wide_folder_divider_color = f"#{hx.lower()}"
        except (TypeError, ValueError):
            app.wide_folder_divider_color = "#4a5056"
        try:
            app.wide_folder_divider_width = max(
                1,
                min(
                    12,
                    int(
                        preferences.get(
                            "wide_folder_divider_width",
                            getattr(app, "wide_folder_divider_width", 1),
                        )
                    ),
                ),
            )
        except (TypeError, ValueError):
            app.wide_folder_divider_width = 1
        try:
            app.vg_wide_inter_row_gap = max(
                0,
                min(
                    80,
                    int(
                        preferences.get(
                            "vg_wide_inter_row_gap",
                            getattr(app, "vg_wide_inter_row_gap", 10),
                        )
                    ),
                ),
            )
        except (TypeError, ValueError):
            app.vg_wide_inter_row_gap = 10
        try:
            app.wide_folder_borderWidth = max(
                0,
                min(
                    10,
                    int(
                        preferences.get(
                            "wide_folder_borderWidth",
                            getattr(app, "wide_folder_borderWidth", 0),
                        )
                    ),
                ),
            )
        except (TypeError, ValueError):
            app.wide_folder_borderWidth = 0
        try:
            raw_b = str(
                preferences.get(
                    "wide_folder_borderColor",
                    getattr(app, "wide_folder_borderColor", "#555555"),
                )
                or "#555555"
            ).strip()
            if not raw_b.startswith("#"):
                raw_b = "#" + raw_b
            hx = raw_b[1:]
            if len(hx) == 3:
                hx = "".join(c * 2 for c in hx)
            if len(hx) == 6:
                int(hx, 16)
                app.wide_folder_borderColor = f"#{hx.lower()}"
        except (TypeError, ValueError):
            app.wide_folder_borderColor = "#555555"
        try:
            app.wide_folder_sel_outline_width = max(
                1,
                min(
                    10,
                    int(
                        preferences.get(
                            "wide_folder_sel_outline_width",
                            getattr(app, "wide_folder_sel_outline_width", 3),
                        )
                    ),
                ),
            )
        except (TypeError, ValueError):
            app.wide_folder_sel_outline_width = 3
        try:
            raw_s = str(
                preferences.get(
                    "wide_folder_sel_outline_color",
                    getattr(app, "wide_folder_sel_outline_color", getattr(app, "thumbSelColor", "#4f575f")),
                )
                or getattr(app, "thumbSelColor", "#4f575f")
            ).strip()
            if not raw_s.startswith("#"):
                raw_s = "#" + raw_s
            hx = raw_s[1:]
            if len(hx) == 3:
                hx = "".join(c * 2 for c in hx)
            if len(hx) == 6:
                int(hx, 16)
                app.wide_folder_sel_outline_color = f"#{hx.lower()}"
        except (TypeError, ValueError):
            app.wide_folder_sel_outline_color = getattr(app, "thumbSelColor", "#4f575f")
        if hasattr(app, "_sync_wide_folder_border_flags"):
            app._sync_wide_folder_border_flags()
        if hasattr(app, "_vg_apply_wide_label_fonts"):
            app._vg_apply_wide_label_fonts()
    except (TypeError, ValueError):
        pass
    app.thumbnail_time = preferences["thumbnail_time"]
    app.search_results_page_size = int(preferences.get("search_results_page_size", 250))
    if getattr(app, "search_results_active", False) and hasattr(app, "_update_search_load_more_action"):
        app._update_search_load_more_action()
    app.play_broken_videos = bool(preferences.get("play_broken_videos", True))
    app.preview_window_strip_limit = bool(preferences.get("preview_window_strip_limit", True))
    if getattr(app, "info_panel", None) and hasattr(app.info_panel, "multiTimeline_limit_var"):
        app.info_panel.multiTimeline_limit_var.set(app.preview_window_strip_limit)
    if hasattr(app, "play_broken_videos_var"):
        app.play_broken_videos_var.set(app.play_broken_videos)

    app.dnd_confirm_dialogs = bool(preferences.get("dnd_confirm_dialogs", True))
    app.copy_move_with_captions = bool(preferences.get("copy_move_with_captions", True))
    app.delete_to_trash = bool(preferences.get("delete_to_trash", True))
    app.auto_refresh_folder = bool(preferences.get("auto_refresh_folder", False))
    if app.auto_refresh_folder:
        cd = getattr(app, "current_directory", None)
        if cd and hasattr(app, "start_directory_watcher"):
            app.start_directory_watcher(cd)
    elif hasattr(app, "stop_directory_watcher"):
        app.stop_directory_watcher()
    app.image_viewer_use_pyglet = bool(
        preferences.get("image_viewer_use_pyglet", False)
    )
    app.image_viewer_open_fullscreen = bool(
        preferences.get("image_viewer_open_fullscreen", True)
    )
    app.apply_preferences()
    logging.info(f"Preferences saved: {preferences}")




def browse_cache_path(app, cache_path_var):
    selected_path = filedialog.askdirectory()
    if selected_path:
        cache_path_var.set(selected_path)
        app.thumbnail_cache_path = selected_path
        app.save_preferences()
        logging.info(f"Cache path set: {cache_path_var.get()}")

def clear_cache(app):
    cache_dir = app.thumbnail_cache_path
    if os.path.exists(cache_dir):
        shutil.rmtree(cache_dir)
        os.makedirs(cache_dir)
        messagebox.showinfo("Cache Cleared", "Thumbnail cache cleared successfully.")
    else:
        messagebox.showinfo("Cache Folder Not Found", "The thumbnail cache folder does not exist.")

def open_cache_folder(app):
    cache_dir = app.thumbnail_cache_path
    if os.path.exists(cache_dir):
        os.startfile(cache_dir)
    else:
        messagebox.showinfo("Cache Folder Not Found", "The thumbnail cache folder does not exist.")


def _resolve_search_path_prefix(app):
    """Return the folder scope for search, or None when scope limiting is off.

    - Pinned scope (tree ``Search folder``) uses ``search_scope_path``.
    - Otherwise the live ``current_directory`` (checkbox label means current view).
    """
    try:
        if not bool(app.search_scope_only_var.get()):
            return None
    except Exception:
        return None
    if getattr(app, "search_scope_pinned", False):
        scope = getattr(app, "search_scope_path", None) or getattr(app, "current_directory", None)
    else:
        scope = getattr(app, "current_directory", None)
    return scope if scope else None


def perform_search(app, search_param, keyword, operator, media_scope="All"):
    if not keyword.strip():  # Check if the keyword is empty or just spaces
        logging.info("Empty search keyword. Please provide a valid keyword.")
        return

    # Validate operator to ensure it's one of the allowed ones
    valid_operators = ['<', '<=', '>', '>=', '=', '!=', 'AND', 'OR']
    if operator not in valid_operators:
        logging.info(f"Invalid operator: {operator}. Expected one of {valid_operators}")
        return

    path_prefix = _resolve_search_path_prefix(app)

    # If operator is AND/OR, assume a non-comparison search
    if operator in ['AND', 'OR']:
        logging.info(f"Performing non-comparison search with AND/OR operator: {operator}")
        app.search_database(
            search_param, keyword, operator, media_scope=media_scope, path_prefix=path_prefix
        )
        
    else:
        logging.info(f"Performing comparison search with operator: {operator}")
        app.search_database(
            search_param,
            keyword,
            "AND",
            operator,
            media_scope=media_scope,
            path_prefix=path_prefix,
        )  # Default AND for comparisons

    
    

def create_search_window(app):
    search_window = ctk.CTkToplevel(app)
    search_window.title("Search")
    
    _sw, _sh = 760, 540
    if hasattr(app, "_center_toplevel_window"):
        app._center_toplevel_window(search_window, _sw, _sh)
    else:
        search_window.geometry(f"{_sw}x{_sh}")
    search_window.minsize(680, 460)
    search_window.attributes('-topmost', True) 
    # Top row: field selectors + Search button (query entry is on the next full-width row).
    search_frame = ctk.CTkFrame(search_window)
    search_frame.pack(side=ctk.TOP, fill=ctk.X, padx=10, pady=5)

    # Add a label for the search parameter
    search_label = ctk.CTkLabel(search_frame, text="Search by:")
    search_label.pack(side=ctk.LEFT, padx=(0, 10))

    # Extract the search values from file_info_options
    search_values = [option[1] for option in app.file_info_options] + ['rating']  # Add 'rating' explicitly
    search_param_combobox = ctk.CTkComboBox(search_frame, values=search_values, width=140)
    search_param_combobox.set('all_fields')  # Default to "All Fields"
    search_param_combobox.pack(side=ctk.LEFT, padx=(0, 10))

    # Add AND/OR/<=/>=/=/!= combobox
    and_or_combobox = ctk.CTkComboBox(
        search_frame,
        values=['AND', 'OR', '<=', '>=', '=', '!='],  # Add comparison operators
        width=88,
    )
    and_or_combobox.set('AND')  # Default to AND
    and_or_combobox.pack(side=ctk.LEFT, padx=(10, 10))

    scope_label = ctk.CTkLabel(search_frame, text="Type:")
    scope_label.pack(side=ctk.LEFT, padx=(0, 6))

    media_scope_combobox = ctk.CTkComboBox(
        search_frame,
        values=["All", "Videos", "Images"],
        width=88,
    )
    media_scope_combobox.set("All")
    media_scope_combobox.pack(side=ctk.LEFT, padx=(0, 10))

    # Add the search button
    search_button = ctk.CTkButton(
        search_frame,
        text="Search",
        width=90,
        command=lambda: perform_search(
            app,
            search_param_combobox.get(),
            search_entry.get().strip(),
            and_or_combobox.get(),
            media_scope_combobox.get(),
        ),
    )
    search_button.pack(side=ctk.RIGHT, padx=(0, 0))

    # Full-width query row: CTkEntry is cramped in the top bar and x-scrolls poorly
    # on long filenames, so the entry lives here with caret-follow + live preview.
    query_frame = ctk.CTkFrame(search_window, fg_color="transparent")
    query_frame.pack(side=ctk.TOP, fill=ctk.X, padx=10, pady=(0, 4))

    query_label = ctk.CTkLabel(query_frame, text="Query:")
    query_label.pack(side=ctk.LEFT, padx=(0, 8))

    search_entry = ctk.CTkEntry(
        query_frame,
        placeholder_text="keyword / name.ext / wildcards; dimensions: 5000 or 3000x5000",
    )
    search_entry.pack(side=ctk.LEFT, fill=ctk.X, expand=True)

    query_preview = ctk.CTkLabel(
        search_window,
        text="",
        anchor="w",
        text_color="#8fa3b8",
        font=ctk.CTkFont(size=11),
        wraplength=720,
        justify="left",
    )
    query_preview.pack(fill=ctk.X, padx=28, pady=(0, 4))

    def _sync_query_preview(_event=None):
        text = search_entry.get()
        query_preview.configure(text=f"Query text: {text}" if text else "")
        # Keep the caret visible: CTkEntry often fails to x-scroll long strings.
        try:
            inner = search_entry._entry
            # Tcl entry xview <index> puts that character at the left edge — good enough
            # to reveal the typing caret on long DJI-style names.
            inner.tk.call(inner._w, "xview", "insert")
        except Exception:
            try:
                inner = search_entry._entry
                length = max(1, len(inner.get()))
                insert = int(inner.index("insert"))
                inner.xview_moveto(max(0.0, (insert - 10) / float(length)))
            except Exception:
                pass

    search_entry.bind("<KeyRelease>", _sync_query_preview)
    search_entry.bind("<ButtonRelease-1>", _sync_query_preview)
    search_entry.bind("<FocusIn>", _sync_query_preview)
    search_entry.bind("<Left>", lambda e: search_window.after_idle(_sync_query_preview))
    search_entry.bind("<Right>", lambda e: search_window.after_idle(_sync_query_preview))
    search_entry.bind("<Control-a>", lambda e: (search_entry.select_range(0, "end"), "break"))
    search_entry.bind("<Return>", lambda e: search_button.invoke())
    app.search_entry = search_entry
    app.search_query_preview = query_preview

    # Add a CTkTextbox for the keyword list
    keyword_listbox = ctk.CTkTextbox(search_window, height=150, width=50)
    keyword_listbox.pack(fill=ctk.X, padx=10, pady=10)

    def refresh_keyword_list():
        """Re-read keywords from the DB and repaint the textbox (stable, sorted order)."""
        keywords = app.database.get_all_keywords()
        cleaned = sorted({(k or "").strip() for k in keywords if (k or "").strip()})
        keyword_listbox.delete("1.0", ctk.END)
        for kw in cleaned:
            keyword_listbox.insert(ctk.END, f"{kw}\n")

    refresh_keyword_list()

    # Bind double-click event to add selected keyword to search entry
    keyword_listbox.bind("<Double-Button-1>", lambda e: select_keyword_from_textbox(e, keyword_listbox, search_entry))

    # Right-click context menu: manage keywords globally (delete / rename across all files)
    keyword_menu = Menu(search_window, tearoff=0)

    def _keyword_at_event(event):
        """Return the keyword text on the row under the pointer, or '' if none."""
        try:
            index = keyword_listbox.index(f"@{event.x},{event.y}")
            line_number = int(index.split(".")[0])
            return keyword_listbox.get(f"{line_number}.0", f"{line_number}.end").strip()
        except Exception:
            return ""

    def _dialog_parent():
        # Drop the always-on-top flag while a modal dialog is open so it isn't hidden behind it.
        try:
            search_window.attributes("-topmost", False)
        except Exception:
            pass

    def _restore_topmost():
        try:
            search_window.attributes("-topmost", True)
            search_window.lift()
            search_window.focus_force()
        except Exception:
            pass

    def delete_keyword_globally(keyword):
        if not keyword:
            return
        affected = app.database.count_files_with_keyword(keyword)
        if affected == 0:
            _dialog_parent()
            messagebox.showinfo("Delete keyword", f"'{keyword}' is not used by any file.", parent=search_window)
            _restore_topmost()
            refresh_keyword_list()
            return
        _dialog_parent()
        confirm = messagebox.askyesno(
            "Delete keyword",
            f"Delete the keyword '{keyword}' from {affected} file(s)?\n\nThis cannot be undone.",
            icon="warning",
            parent=search_window,
        )
        _restore_topmost()
        if not confirm:
            return
        affected_paths = app.database.delete_keyword_global(keyword)
        refresh_keyword_list()
        if hasattr(app, "refresh_keyword_displays_for_paths"):
            try:
                app.refresh_keyword_displays_for_paths(affected_paths)
            except Exception:
                pass
        logging.info(f"Search menu: deleted keyword '{keyword}' from {len(affected_paths)} file(s)")

    def rename_keyword_globally(keyword):
        if not keyword:
            return
        affected = app.database.count_files_with_keyword(keyword)
        _dialog_parent()
        dialog = ctk.CTkInputDialog(
            text=f"Rename '{keyword}' (used by {affected} file(s)) to:",
            title="Rename keyword",
        )
        new_name = dialog.get_input()
        _restore_topmost()
        if new_name is None:
            return
        new_name = new_name.strip()
        if not new_name or new_name == keyword:
            return
        affected_paths = app.database.rename_keyword_global(keyword, new_name)
        refresh_keyword_list()
        if hasattr(app, "refresh_keyword_displays_for_paths"):
            try:
                app.refresh_keyword_displays_for_paths(affected_paths)
            except Exception:
                pass
        logging.info(f"Search menu: renamed keyword '{keyword}' -> '{new_name}' in {len(affected_paths)} file(s)")

    def show_keyword_menu(event):
        keyword = _keyword_at_event(event)
        if not keyword:
            return
        keyword_menu.delete(0, ctk.END)
        keyword_menu.add_command(label=f"Add '{keyword}' to search", command=lambda: _add_keyword_to_entry(keyword, search_entry))
        keyword_menu.add_separator()
        keyword_menu.add_command(label=f"Rename '{keyword}' everywhere…", command=lambda: rename_keyword_globally(keyword))
        keyword_menu.add_command(label=f"Delete '{keyword}' everywhere", command=lambda: delete_keyword_globally(keyword))
        try:
            keyword_menu.tk_popup(event.x_root, event.y_root)
        finally:
            keyword_menu.grab_release()

    # Button-3 is right-click on Windows/Linux; Button-2 covers right-click on macOS.
    keyword_listbox.bind("<Button-3>", show_keyword_menu)
    keyword_listbox.bind("<Button-2>", show_keyword_menu)

    # Add instructions for using comparison operators
    instructions_label = ctk.CTkLabel(
        search_window,
        text="Instructions:\n"
             "1. Use 'AND' or 'OR' for combining multiple terms.\n"
             "2. Use '=', '!=', '<=', '>=', '<', or '>' to compare numerical fields (e.g., rating).\n"
             "3. Type filters results to All, Videos, or Images.\n"
             "4. Use * as a wildcard (e.g. 013*.png). A bare name.ext matches that filename exactly.\n"
             "5. Double-click a keyword to add it to the search field.\n"
             "6. Right-click a keyword to rename or delete it across all files.",
        wraplength=720, justify="left"
    )
    instructions_label.pack(fill=ctk.X, padx=10, pady=5)

    separator = ctk.CTkFrame(search_window, height=1, fg_color="#2b3440")
    separator.pack(fill=ctk.X, padx=10, pady=(6, 8))

    results_actions_frame = ctk.CTkFrame(search_window, fg_color="transparent")
    results_actions_frame.pack(fill=ctk.X, padx=10, pady=(0, 4))

    restore_hint = ctk.CTkLabel(
        results_actions_frame,
        text="You can return to the last search results from here after browsing folders.",
        anchor="w",
        text_color="#b8c7d9",
    )
    restore_hint.pack(side=ctk.LEFT, fill=ctk.X, expand=True)

    restore_button = ctk.CTkButton(
        results_actions_frame,
        text="Display Last Results",
        width=150,
        state=("normal" if getattr(app, "current_search_results", None) else "disabled"),
        command=app.display_last_search_results,
    )
    app.search_restore_button = restore_button
    if hasattr(app, "_update_search_restore_button_state"):
        app._update_search_restore_button_state()
    restore_button.pack(side=ctk.RIGHT, padx=(10, 0))

    scope_frame = ctk.CTkFrame(search_window, fg_color="transparent")
    scope_frame.pack(fill=ctk.X, padx=10, pady=(0, 2), anchor="w")

    def _on_scope_checkbox_toggle():
        # Checkbox label is "current directory only" — always use the live view folder.
        # Clear any previously pinned RMB folder so a stale drive/path cannot stick.
        app.search_scope_pinned = False
        app.search_scope_path = None
        if hasattr(app, "_update_search_scope_ui"):
            app._update_search_scope_ui()

    scope_checkbox = ctk.CTkCheckBox(
        scope_frame,
        text="Search in current directory only",
        variable=app.search_scope_only_var,
        command=_on_scope_checkbox_toggle,
        onvalue=True,
        offvalue=False,
        width=14,
        height=14,
        checkbox_width=14,
        checkbox_height=14,
        border_width=2,
        font=ctk.CTkFont(size=11),
    )
    scope_checkbox.pack(side=ctk.LEFT, anchor="w")
    app.search_scope_checkbox = scope_checkbox

    scope_path_label = ctk.CTkLabel(
        search_window,
        text="",
        anchor="w",
        text_color="#8fa3b8",
        font=ctk.CTkFont(size=11),
    )
    scope_path_label.pack(fill=ctk.X, padx=28, pady=(0, 2))
    app.search_scope_path_label = scope_path_label
    if hasattr(app, "_update_search_scope_ui"):
        app._update_search_scope_ui()

    clear_results_checkbox = ctk.CTkCheckBox(
        search_window,
        text="Clear previous results",
        variable=app.clear_search_var,
        onvalue=True,
        offvalue=False,
        width=14,
        height=14,
        checkbox_width=14,
        checkbox_height=14,
        border_width=2,
        font=ctk.CTkFont(size=11),
    )
    clear_results_checkbox.pack(pady=(2, 8), padx=10, anchor="w")

    def _focus_entry():
        try:
            if search_entry.winfo_exists():
                search_entry.focus_set()
        except tk.TclError:
            pass

    search_window.after(80, _focus_entry)

    return search_window


def _add_keyword_to_entry(keyword, entry):
    """Append a keyword to the search entry, comma-separating from existing text."""
    keyword = (keyword or "").strip()
    if not keyword:
        return
    if entry.get():
        entry.insert(ctk.END, f", {keyword}")
    else:
        entry.insert(ctk.END, keyword)


def select_keyword_from_textbox(event, textbox, entry):
    # Get the index of the line clicked
    index = textbox.index(f"@{event.x},{event.y}")
    line_number = int(index.split('.')[0])
    line_text = textbox.get(f"{line_number}.0", f"{line_number}.end")
    _add_keyword_to_entry(line_text, entry)



def open_autotag_settings_window(app, settings):
    window = ctk.CTkToplevel()
    window.title("AutoTag Settings")
    window.geometry("420x560")
    window.grab_set()  # modal window
    window.attributes('-topmost', True) 
    # === TAGGING ENGINE SELECTION ===
    model_frame = ctk.CTkFrame(window)
    model_frame.pack(padx=20, pady=(15, 5), fill="x")
    ctk.CTkLabel(model_frame, text="Tagging Model:").pack(anchor="w")

    model_var = tk.StringVar(value=settings.tagging_engine)
    for option in ["CLIP", "YOLO", "VIT"]:
        ctk.CTkRadioButton(model_frame, text=option, variable=model_var, value=option).pack(anchor="w")

    # === DETECTION PRESET SELECTION ===
    preset_frame = ctk.CTkFrame(window)
    preset_frame.pack(padx=20, pady=(10, 5), fill="x")
    ctk.CTkLabel(preset_frame, text="Detection Strength Preset:").pack(anchor="w")

    preset_var = tk.StringVar(value=settings.tagging_preset)
    for option in ["F_SUPER_AGGRESSIVE", "G_HUMAN_FOCUSED", "H_ULTRA_SAFE"]:
        ctk.CTkRadioButton(preset_frame, text=option, variable=preset_var, value=option).pack(anchor="w")

    # === NUMBER OF PASSES ===
    passes_frame = ctk.CTkFrame(window)
    passes_frame.pack(padx=20, pady=(10, 5), fill="x")
    ctk.CTkLabel(passes_frame, text="Number of Passes:").pack(anchor="w")

    passes_var = tk.StringVar(value=str(settings.number_of_passes))
    ctk.CTkOptionMenu(passes_frame, variable=passes_var, values=["1", "2", "3"]).pack(anchor="w", pady=5)
    
    # === CONFIDENCE THRESHOLD ===
    thresh_frame = ctk.CTkFrame(window)
    thresh_frame.pack(padx=20, pady=(10, 5), fill="x")
    ctk.CTkLabel(thresh_frame, text="Confidence Threshold:").pack(anchor="w")

    threshold_var = tk.StringVar(value=str(settings.confidence_threshold))
    ctk.CTkEntry(thresh_frame, textvariable=threshold_var, width=120).pack(anchor="w", pady=5)


    # === SAVE + CLOSE BUTTON ===
    button_frame = ctk.CTkFrame(window)
    button_frame.pack(pady=15)

    def apply_and_close():
        settings.tagging_engine = model_var.get()
        settings.tagging_preset = preset_var.get()
        settings.number_of_passes = int(passes_var.get())
    # Threshold
        try:
            settings.confidence_threshold = float(threshold_var.get())
        except Exception as e:
            logging.info(f"Invalid threshold, keeping previous: {e}")
        # ✅ Save settings
        try:
            settings.save_to_json()
            logging.info(f"Saved AutoTag settings to JSON: {settings.tagging_engine}, {settings.tagging_preset}, passes={settings.number_of_passes}")
        except Exception as e:
            logging.info(f"Failed to save settings: {e}")

        window.destroy()

    ctk.CTkButton(button_frame, text="Save & Close", command=apply_and_close).pack()


class CTkFlatContextMenu(ctk.CTkToplevel):
    """
    Simple flat context menu (commands + separators only) using CustomTkinter.
    Replacement for basic ``tk.Menu`` where native Win32 styling is unwanted.

    * Tkinter/CTk parent only — never use a non-Tk master (e.g. Pyglet window).
    * Dismiss: debounced FocusOut, Escape, global LMB outside menu, or Pyglet LMB.
    * Outer window stays rectangular on this CTk — only the inner ``CTkFrame`` is rounded.
    """

    _current: CTkFlatContextMenu | None = None
    _global_lmb_registered: bool = False

    def __init__(self, parent: tk.Misc, app: Any | None = None, **kwargs: Any):
        fg = (
            getattr(app, "BackroundColor", None)
            or kwargs.pop("fg_color", None)
            or "#2b2b2b"
        )
        # CTkToplevel on some CustomTkinter versions only accepts a subset of kwargs
        # (no corner_radius / border_width). Rounding stays on ``items_frame``.
        super().__init__(parent, fg_color=fg, **kwargs)
        self._app = app
        self._menu_fg = fg
        # Between previous 8px (~too small) and default 11–12 (~large)
        self._menu_font = ctk.CTkFont(family="Segoe UI", size=11)
        self._dismissed = False
        self._focus_out_token: str | None = None  # Tk ``after`` id
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        try:
            self.transient(parent.winfo_toplevel())
        except tk.TclError:
            pass
        # Kill default Tk highlight line (often reads as a harsh black frame on Win32)
        try:
            self.configure(highlightthickness=0)
        except tk.TclError:
            pass

        # Rounded body only on this frame (Toplevel has no corner_radius here.)
        self.items_frame = ctk.CTkFrame(
            self,
            fg_color=fg,
            corner_radius=10,
            border_width=0,
        )
        self.items_frame.pack(fill="both", expand=True, padx=0, pady=0)

        self.bind("<FocusOut>", self._on_focus_out)
        self.bind("<Escape>", lambda e: self._dismiss())
        self.withdraw()

    def _wrap_command(self, command: Callable[[], Any] | None) -> Callable[[], Any] | None:
        if command is None:
            return None
        app = self._app

        def wrapped() -> Any:
            if app and hasattr(app, "_mark_menu_interaction"):
                app._mark_menu_interaction()
            return command()

        return wrapped

    @classmethod
    def _ensure_global_lmb(cls, root: tk.Misc) -> None:
        if cls._global_lmb_registered:
            return
        try:
            root.bind_all("<Button-1>", cls._on_global_button1, add="+")
        except tk.TclError:
            return
        cls._global_lmb_registered = True

    @classmethod
    def _on_global_button1(cls, event: tk.Event) -> None:
        m = cls._current
        if m is None or m._dismissed:
            return
        try:
            if not m.winfo_exists():
                cls._current = None
                return
        except tk.TclError:
            cls._current = None
            return
        if m._hit_test_screen(event.x_root, event.y_root):
            return
        m._dismiss()

    def _hit_test_screen(self, rx: int, ry: int) -> bool:
        try:
            x, y = self.winfo_rootx(), self.winfo_rooty()
            w, h = self.winfo_width(), self.winfo_height()
            return x <= rx < x + w and y <= ry < y + h
        except tk.TclError:
            return False

    @classmethod
    def dismiss_current(cls) -> None:
        if cls._current is not None and cls._current.winfo_exists():
            cls._current._dismiss()
        cls._current = None

    def _dismiss(self) -> None:
        if self._dismissed:
            return
        self._dismissed = True
        if CTkFlatContextMenu._current is self:
            CTkFlatContextMenu._current = None
        if self._focus_out_token:
            try:
                self.after_cancel(self._focus_out_token)
            except tk.TclError:
                pass
            self._focus_out_token = None
        try:
            if self.winfo_exists():
                self.destroy()
        except tk.TclError:
            pass

    def _on_focus_out(self, event: tk.Event | None = None) -> None:
        if self._dismissed:
            return

        def maybe_close() -> None:
            self._focus_out_token = None
            if self._dismissed or not self.winfo_exists():
                return
            try:
                fg = self.focus_get()
            except tk.TclError:
                fg = None
            if fg is not None:
                w = str(fg)
                if w == str(self) or w.startswith(str(self) + "."):
                    return
            self._dismiss()

        if self._focus_out_token:
            try:
                self.after_cancel(self._focus_out_token)
            except tk.TclError:
                pass
        self._focus_out_token = self.after(12, maybe_close)

    def add_command(
        self,
        label: str,
        command: Callable[[], Any] | None = None,
        accelerator: str | None = None,
        *,
        is_selected: bool = False,
    ) -> None:
        run = self._wrap_command(command)
        hover = getattr(self._app, "hover_menu_row", None) or "#4a4a4a"

        item_frame = ctk.CTkFrame(self.items_frame, fg_color="transparent", corner_radius=2)
        item_frame.pack(fill="x", padx=0, pady=0)

        display = f"✓  {label}" if is_selected else label
        row_font = (
            ctk.CTkFont(family="Segoe UI", size=11, weight="bold")
            if is_selected
            else self._menu_font
        )

        lbl_text = ctk.CTkLabel(
            item_frame,
            text=display,
            anchor="w",
            font=row_font,
            height=20,
        )
        lbl_text.pack(side="left", padx=(5, 2), pady=0)

        widgets: tuple[tk.Misc, ...] = (item_frame, lbl_text)
        if accelerator:
            lbl_accel = ctk.CTkLabel(
                item_frame,
                text=accelerator,
                anchor="e",
                text_color="gray",
                font=self._menu_font,
                height=20,
            )
            lbl_accel.pack(side="right", padx=(2, 5), pady=0)
            widgets = (item_frame, lbl_text, lbl_accel)

        def on_enter(_e: tk.Event) -> None:
            item_frame.configure(fg_color=hover)

        def on_leave(_e: tk.Event) -> None:
            item_frame.configure(fg_color="transparent")

        def on_click(_e: tk.Event) -> None:
            cmd = run
            defer_master = self.master
            self._dismiss()
            if cmd and defer_master is not None and defer_master.winfo_exists():
                defer_master.after(0, cmd)

        for w in widgets:
            w.bind("<Enter>", on_enter)
            w.bind("<Leave>", on_leave)
            w.bind("<Button-1>", on_click)
            try:
                w.configure(cursor="hand2")
            except tk.TclError:
                pass

    def add_separator(self) -> None:
        sep_color = getattr(self._app, "separator_color", None) if self._app else None
        sep_color = sep_color or "#555555"
        sep = ctk.CTkFrame(self.items_frame, height=1, fg_color=sep_color)
        sep.pack(fill="x", padx=4, pady=0)

    def add_tk_cascade(
        self,
        label: str,
        populate: Callable[[Menu], None],
    ) -> None:
        """Row that opens a themed ``tk.Menu`` submenu on click (▶)."""
        app = self._app
        hover = getattr(app, "hover_menu_row", None) or "#4a4a4a"

        item_frame = ctk.CTkFrame(self.items_frame, fg_color="transparent", corner_radius=2)
        item_frame.pack(fill="x", padx=0, pady=0)

        lbl_text = ctk.CTkLabel(
            item_frame,
            text=f"{label}  ▶",
            anchor="w",
            font=self._menu_font,
            height=20,
        )
        lbl_text.pack(side="left", padx=(5, 2), pady=0)

        widgets: tuple[tk.Misc, ...] = (item_frame, lbl_text)

        def on_enter(_e: tk.Event) -> None:
            item_frame.configure(fg_color=hover)

        def on_leave(_e: tk.Event) -> None:
            item_frame.configure(fg_color="transparent")

        def on_click(_e: tk.Event) -> None:
            if app and hasattr(app, "_mark_menu_interaction"):
                app._mark_menu_interaction()
            sub = create_menu(app, self)
            populate(sub)
            self.update_idletasks()
            x = item_frame.winfo_rootx() + item_frame.winfo_width()
            y = item_frame.winfo_rooty()
            defer_master = self.master
            self._dismiss()
            if defer_master is not None and defer_master.winfo_exists():
                defer_master.after(0, lambda: sub.tk_popup(int(x), int(y)))

        for w in widgets:
            w.bind("<Enter>", on_enter)
            w.bind("<Leave>", on_leave)
            w.bind("<Button-1>", on_click)
            try:
                w.configure(cursor="hand2")
            except tk.TclError:
                pass

    def tk_popup(self, x: int, y: int) -> None:
        prev = CTkFlatContextMenu._current
        if prev is not None and prev is not self and prev.winfo_exists():
            prev._dismiss()
        CTkFlatContextMenu._current = self
        root = self.winfo_toplevel()
        CTkFlatContextMenu._ensure_global_lmb(root)
        self.update_idletasks()
        self.geometry(f"+{int(x)}+{int(y)}")
        self.deiconify()
        self.lift()
        self.attributes("-topmost", True)
        self.focus_force()
