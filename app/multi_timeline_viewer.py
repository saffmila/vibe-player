"""
Multi-row timeline strip viewer for Vibe Player (shared horizontal scroll).

Stacks several video timelines vertically with synced horizontal scrolling,
Shift+wheel zoom, and click/double-click routing to the main app.
"""

import customtkinter as ctk
import tkinter as tk
from PIL import Image, ImageTk
import os
import threading
import logging


class MultiTimelineViewer(ctk.CTkFrame):
    """
    Displays multiple video timeline strips vertically with a shared horizontal scrollbar.

    Features:
    - Vertical scroll: MouseWheel (strips up/down)
    - Shared CTk horizontal scrollbar at bottom: all strips scroll in sync
    - Shift+Scroll: resize thumbnails (scrollbar visible only when zoomed)
    - Single click: select video in main app
    - Double click: play video in main app
    - Selection border matches main thumbnail style
    - Filename shown as hover tooltip (reuses controller.show_hover_info if available)
    - show_timeline_texts=False: labels hidden by default
    """

    SEL_COLOR        = "#4f575f"
    BORDER_COLOR     = "#2a2a2a"
    BG_STRIP         = "#242424"
    BG_CANVAS        = "#1a1a1a"
    ZOOM_TEXT_COLOR  = "#00bfff"
    THUMB_W_DEFAULT  = 100

    def __init__(self, master, timeline_manager, controller=None,
                 show_timeline_texts=False, **kwargs):
        super().__init__(master, **kwargs)
        self.timeline_manager    = timeline_manager
        self.controller          = controller
        self.show_timeline_texts = show_timeline_texts
        self.image_references     = []
        self._current_load_id    = 0
        self._current_video_paths = []
        self._selected_paths     = set()
        self._anchor_path        = None
        self._strip_frames       = {}      # path -> tk.Frame
        self._strip_entries      = {}      # norm_path -> strip metadata/widgets
        self._thumb_canvases     = []      # shared horizontal scroll
        self._syncing            = False
        self._v_visible          = False
        self._h_visible          = False
        self._user_zoomed        = False
        self._zoom_overlay_visible = False
        self._zoom_overlay_hide_job = None

        self.thumb_w = self.THUMB_W_DEFAULT
        self.thumb_h = 56

        self._build_layout()

    def _build_layout(self):
        self.grid_rowconfigure(0, weight=1)
        self.grid_columnconfigure(0, weight=1)
        self.grid_columnconfigure(1, weight=0)

        self._v_scroll = ctk.CTkScrollbar(
            self,
            orientation="vertical",
            command=self._v_canvas_yview,
            width=14,
            fg_color="#1a1a1a",
            button_color="#555555",
            button_hover_color="#777777",
        )
        self._v_scroll.grid(row=0, column=1, sticky="ns")
        self._v_scroll.grid_remove()

        # Horizontální CTk scrollbar – skrytý dokud není zoom
        self._h_scroll = ctk.CTkScrollbar(
            self, orientation="horizontal", command=self._hscroll_all
        )
        self._v_canvas = tk.Canvas(
            self,
            bg=self.BG_CANVAS,
            yscrollcommand=self._on_vscroll_changed,
            highlightthickness=0,
        )
        self._v_canvas.grid(row=0, column=0, sticky="nsew")

        self._zoom_overlay = tk.Label(
            self._v_canvas,
            text=self._zoom_percent_text(),
            bg=self.BG_CANVAS,
            fg=self.ZOOM_TEXT_COLOR,
            font=("Segoe UI", 10, "bold"),
            padx=3,
            pady=1,
        )

        # Vnitřní frame s obsahem (stripy)
        self._inner = tk.Frame(self._v_canvas, bg=self.BG_CANVAS)
        self._inner_id = self._v_canvas.create_window(0, 0, anchor="nw", window=self._inner)

        self._inner.bind("<Configure>", self._on_inner_configure)
        self._v_canvas.bind("<Configure>", self._on_canvas_configure)

        for w in (self, self._v_canvas, self._inner, self._zoom_overlay):
            w.bind("<MouseWheel>",       self._on_vscroll)
            w.bind("<Shift-MouseWheel>", self._on_resize_scroll)
            w.bind("<Button-4>",         self._on_vscroll)
            w.bind("<Button-5>",         self._on_vscroll)

    def _on_inner_configure(self, event):
        self._refresh_vscroll_region()

    def _on_canvas_configure(self, event):
        self._v_canvas.itemconfig(self._inner_id, width=event.width)
        self._refresh_vscroll_region()
        self._update_zoom_overlay()

    def _on_vscroll(self, event):
        if not self._v_scroll_needed():
            return None
        direction = 0
        if getattr(event, "num", None) == 4:
            direction = -1
        elif getattr(event, "num", None) == 5:
            direction = 1
        else:
            delta = getattr(event, "delta", 0)
            if delta:
                direction = -1 if delta > 0 else 1
        if direction:
            self._v_canvas.yview_scroll(direction * 3, "units")
            return "break"
        return None

    def _v_canvas_yview(self, *args):
        self._v_canvas.yview(*args)
        self._update_vscroll_visibility()
        self._update_zoom_overlay()

    def _on_vscroll_changed(self, first, last):
        self._v_scroll.set(first, last)
        self._update_vscroll_visibility()
        self._update_zoom_overlay()

    def _refresh_vscroll_region(self):
        bbox = self._v_canvas.bbox("all") or (0, 0, 1, 1)
        self._v_canvas.configure(scrollregion=bbox)
        self.after_idle(self._update_vscroll_visibility)
        self.after_idle(self._update_zoom_overlay)

    def _v_scroll_needed(self):
        bbox = self._v_canvas.bbox("all")
        if not bbox:
            return False
        content_h = max(0, bbox[3] - bbox[1])
        viewport_h = max(1, self._v_canvas.winfo_height())
        return content_h > viewport_h + 1

    def _update_vscroll_visibility(self):
        if not self.winfo_exists():
            return
        needs = self._v_scroll_needed()
        if needs and not self._v_visible:
            self._v_scroll.grid(row=0, column=1, sticky="ns")
            self._v_visible = True
        elif not needs and self._v_visible:
            self._v_scroll.grid_remove()
            self._v_visible = False
            self._v_canvas.yview_moveto(0)

    # ------------------------------------------------------------------ #
    #  SDÍLENÝ HORIZONTÁLNÍ SCROLL                                         #
    # ------------------------------------------------------------------ #

    def _hscroll_all(self, *args):
        """CTkScrollbar táhne → přesuň všechny thumb canvasy najednou."""
        if self._syncing:
            return
        self._syncing = True
        for c in self._thumb_canvases:
            if c.winfo_exists():
                c.xview(*args)
        self._syncing = False
        self._refresh_hscroll()

    def _on_thumb_xscroll(self, *args):
        """Jeden canvas se posunul → sync ostatní + update scrollbar."""
        self._h_scroll.set(*args)
        if self._syncing:
            return
        self._syncing = True
        try:
            pos = float(args[0])
        except (IndexError, ValueError):
            pos = 0.0
        for c in self._thumb_canvases:
            if c.winfo_exists():
                c.xview_moveto(pos)
        self._syncing = False

    def _refresh_hscroll(self):
        if self._thumb_canvases and self._thumb_canvases[0].winfo_exists():
            self._h_scroll.set(*self._thumb_canvases[0].xview())

    def _update_hscroll_visibility(self):
        """Scrollbar viditelný jen při zoomu a jen když obsah přesahuje."""
        if self.thumb_w <= self.THUMB_W_DEFAULT:
            if self._h_visible:
                self._h_scroll.grid_remove()
                self._h_visible = False
            return

        needs = any(
            c.winfo_exists() and c.xview() != (0.0, 1.0)
            for c in self._thumb_canvases
        )
        if needs and not self._h_visible:
            self._h_scroll.grid(row=1, column=0, sticky="ew")
            self._h_visible = True
        elif not needs and self._h_visible:
            self._h_scroll.grid_remove()
            self._h_visible = False

    def _zoom_percent_text(self):
        return f"Zoom: {int(round((self.thumb_w / self.THUMB_W_DEFAULT) * 100))}%"

    def _update_zoom_overlay(self):
        if not self.winfo_exists():
            return
        if hasattr(self, "_zoom_overlay") and self._zoom_overlay.winfo_exists():
            self._zoom_overlay.configure(text=self._zoom_percent_text())
            if self._zoom_overlay_visible:
                self._zoom_overlay.place(relx=1.0, x=-12, y=10, anchor="ne")
                self._zoom_overlay.lift()

    def _show_zoom_overlay_temporarily(self):
        if not hasattr(self, "_zoom_overlay") or not self._zoom_overlay.winfo_exists():
            return
        if self._zoom_overlay_hide_job is not None:
            try:
                self.after_cancel(self._zoom_overlay_hide_job)
            except Exception:
                pass
            self._zoom_overlay_hide_job = None
        self._zoom_overlay_visible = True
        self._update_zoom_overlay()
        self._zoom_overlay_hide_job = self.after(900, self._hide_zoom_overlay)

    def _hide_zoom_overlay(self):
        self._zoom_overlay_hide_job = None
        self._zoom_overlay_visible = False
        if hasattr(self, "_zoom_overlay") and self._zoom_overlay.winfo_exists():
            self._zoom_overlay.place_forget()

    # ------------------------------------------------------------------ #
    #  RESIZE (Shift+Scroll)                                               #
    # ------------------------------------------------------------------ #

    def _set_zoom_width(self, new_w, *, show_overlay=True):
        new_w = max(60, min(320, int(new_w)))
        new_h = new_w * 56 // 100
        if new_w == self.thumb_w:
            return
        self._user_zoomed = True   # uživatel explicitně zoomoval → auto-fit se přeskočí
        self.thumb_w = new_w
        self.thumb_h = new_h
        if show_overlay:
            self._show_zoom_overlay_temporarily()
        if self._current_video_paths:
            self.load_videos(self._current_video_paths, preserve_selection=True)
        self.after(120, self._update_hscroll_visibility)

    def _apply_zoom_step(self, direction):
        self._set_zoom_width(self.thumb_w + (12 if direction > 0 else -12))

    def zoom_in(self):
        self._apply_zoom_step(1)

    def zoom_out(self):
        self._apply_zoom_step(-1)

    def reset_zoom(self):
        self._set_zoom_width(self.THUMB_W_DEFAULT)

    def _on_resize_scroll(self, event):
        self._apply_zoom_step(1 if event.delta > 0 else -1)

    # ------------------------------------------------------------------ #
    #  LOAD / RENDER                                                       #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _norm_path(path: str | None) -> str:
        if not path:
            return ""
        return os.path.normcase(os.path.normpath(str(path)))

    def _is_path_selected(self, video_path: str) -> bool:
        key = self._norm_path(video_path)
        if not key:
            return False
        return any(self._norm_path(p) == key for p in self._selected_paths)

    def load_videos(self, video_paths, num_thumbs=8, preserve_selection=False):
        """Clear current content and load new video strips."""
        # Auto-fit: if the user has not zoomed manually, fit thumb width to panel.
        if not self._user_zoomed:
            avail_w = self._v_canvas.winfo_width()
            if avail_w <= 1:
                # Canvas has no real width yet; wait for first layout and retry.
                self.after(
                    30,
                    lambda: self.load_videos(
                        video_paths, num_thumbs, preserve_selection=preserve_selection
                    ),
                )
                return
            new_w = max(60, (avail_w - 20) // num_thumbs)
            self.thumb_w = new_w
            self.thumb_h = new_w * 56 // 100
            self._update_zoom_overlay()

        new_paths = list(video_paths)
        if preserve_selection:
            allowed = {self._norm_path(p) for p in new_paths}
            self._selected_paths = {
                p for p in self._selected_paths if self._norm_path(p) in allowed
            }
            if self._anchor_path and self._norm_path(self._anchor_path) not in allowed:
                self._anchor_path = None
        else:
            self._selected_paths.clear()
            self._anchor_path = None

        self._current_video_paths = new_paths
        self._strip_frames.clear()
        self._strip_entries.clear()
        self._thumb_canvases.clear()

        for w in self._inner.winfo_children():
            w.destroy()
        self.image_references.clear()
        self._v_canvas.yview_moveto(0)
        self._refresh_vscroll_region()
        self._update_zoom_overlay()

        self._current_load_id += 1
        load_id = self._current_load_id

        threading.Thread(
            target=self._render_strips_thread,
            args=(new_paths, num_thumbs, load_id),
            daemon=True
        ).start()

    def _render_strips_thread(self, video_paths, num_thumbs, load_id):
        for path in video_paths:
            if self._current_load_id != load_id:
                break
            if not os.path.exists(path):
                continue
            thumb_paths = self.timeline_manager.get_timeline_thumbnails(path, num_thumbs)
            if thumb_paths and self._current_load_id == load_id:
                self.after(0, self._add_strip_to_gui, path, thumb_paths, load_id)

    def _add_strip_to_gui(self, video_path, thumb_paths, load_id=None):
        if load_id is not None and load_id != self._current_load_id:
            return
        if not self.winfo_exists():
            return
        norm_key = self._norm_path(video_path)
        if not any(self._norm_path(p) == norm_key for p in self._current_video_paths):
            return

        is_sel = self._is_path_selected(video_path)
        path_ref = [video_path]
        entry_widgets = []

        strip_frame = tk.Frame(
            self._inner,
            bg=self.BG_STRIP,
            highlightbackground=self.SEL_COLOR if is_sel else self.BORDER_COLOR,
            highlightthickness=2,
        )
        strip_frame.pack(fill="x", padx=5, pady=(4, 0))
        self._strip_frames[video_path] = strip_frame

        # Horizontal canvas connected to shared scrollbar.
        thumb_canvas = tk.Canvas(
            strip_frame,
            height=self.thumb_h + 8,
            bg=self.BG_STRIP,
            xscrollcommand=self._on_thumb_xscroll,
            highlightthickness=0,
        )
        thumb_canvas.pack(fill="x", padx=4, pady=(4, 2))
        self._thumb_canvases.append(thumb_canvas)

        inner_row = tk.Frame(thumb_canvas, bg=self.BG_STRIP)
        thumb_canvas.create_window(0, 0, anchor="nw", window=inner_row)

        inner_row.bind(
            "<Configure>",
            lambda e, tc=thumb_canvas: tc.configure(scrollregion=tc.bbox("all"))
        )

        for item in thumb_paths:
            tp = item[0] if isinstance(item, tuple) else item
            if not tp or not os.path.exists(tp):
                continue
            try:
                with Image.open(tp) as img:
                    img.load()
                    img.thumbnail((self.thumb_w, self.thumb_h))
                    photo = ImageTk.PhotoImage(img)
                self.image_references.append(photo)
                lbl = tk.Label(inner_row, image=photo, bg=self.BG_STRIP, bd=0)
                lbl.pack(side="left", padx=2)
                self._bind_events(lbl, path_ref, entry_widgets)
            except Exception as e:
                logging.error(f"MultiTimelineViewer: error loading {tp}: {e}")

        name_lbl = None
        if self.show_timeline_texts:
            font_size = max(8, self.thumb_w // 10)
            name_lbl = tk.Label(
                strip_frame,
                text=os.path.basename(video_path),
                anchor="w",
                font=("Arial", font_size),
                fg="#666666",
                bg=self.BG_STRIP,
            )
            name_lbl.pack(fill="x", padx=6, pady=(0, 3))
            self._bind_events(name_lbl, path_ref, entry_widgets)

        # Sync scroll position with existing canvases.
        if len(self._thumb_canvases) > 1:
            ref = self._thumb_canvases[0]
            if ref.winfo_exists():
                thumb_canvas.after(
                    50, lambda tc=thumb_canvas, r=ref: tc.xview_moveto(r.xview()[0])
                )

        for w in (strip_frame, thumb_canvas, inner_row):
            self._bind_events(w, path_ref, entry_widgets)

        self._strip_entries[norm_key] = {
            "frame": strip_frame,
            "canvas": thumb_canvas,
            "path_ref": path_ref,
            "widgets": entry_widgets,
            "name_label": name_lbl,
        }

        self.after(120, self._update_vscroll_visibility)
        self.after(120, self._update_hscroll_visibility)

    # ------------------------------------------------------------------ #
    #  EVENT BINDING                                                       #
    # ------------------------------------------------------------------ #

    def _bind_events(self, widget, path_ref, entry_widgets=None):
        if isinstance(path_ref, str):
            path_ref = [path_ref]
        widget.file_path = path_ref[0]
        if entry_widgets is not None:
            entry_widgets.append(widget)
        widget.bind("<Button-1>",        lambda e, ref=path_ref: self._on_strip_click(e, ref[0]))
        widget.bind("<Double-Button-1>", lambda e, ref=path_ref: self._on_strip_double_click(ref[0]))
        widget.bind("<Button-3>",        lambda e, ref=path_ref: self._on_strip_right_click(e, ref[0]))
        widget.bind("<Shift-MouseWheel>", self._on_resize_scroll)
        widget.bind("<MouseWheel>",       self._on_vscroll)
        widget.bind("<Button-4>",         self._on_vscroll)
        widget.bind("<Button-5>",         self._on_vscroll)
        widget.bind("<Enter>", lambda e, ref=path_ref: self._on_hover_enter(e, ref[0]))
        widget.bind("<Leave>", lambda e: self._on_hover_leave())

    # ------------------------------------------------------------------ #
    #  TOOLTIP                                                             #
    # ------------------------------------------------------------------ #

    def _on_hover_enter(self, event, video_path):
        if self.controller and hasattr(self.controller, "show_hover_info"):
            self.controller.show_hover_info(event, video_path)
        else:
            self._show_simple_tooltip(event, os.path.basename(video_path))

    def _on_hover_leave(self):
        if self.controller and hasattr(self.controller, "hide_hover_info"):
            self.controller.hide_hover_info()
        else:
            self._hide_simple_tooltip()

    def _show_simple_tooltip(self, event, text):
        self._hide_simple_tooltip()
        self._tooltip = tk.Toplevel(self)
        self._tooltip.wm_overrideredirect(True)
        self._tooltip.geometry(f"+{event.x_root + 12}+{event.y_root + 12}")
        self._tooltip.configure(bg="#2b2b2b", highlightbackground="#777", highlightthickness=1)
        tk.Label(
            self._tooltip, text=text,
            bg="#2b2b2b", fg="#d0d0d0",
            font=("Segoe UI", 9), padx=8, pady=4
        ).pack()

    def _hide_simple_tooltip(self):
        if hasattr(self, "_tooltip") and self._tooltip:
            try:
                self._tooltip.destroy()
            except Exception:
                pass
            self._tooltip = None

    # ------------------------------------------------------------------ #
    #  SELECTION & PLAY                                                    #
    # ------------------------------------------------------------------ #

    def _update_all_borders(self):
        """Redraw selection borders on all strips according to _selected_paths."""
        selected_norm = {self._norm_path(p) for p in self._selected_paths}
        for path, frame in self._strip_frames.items():
            if frame.winfo_exists():
                color = self.SEL_COLOR if self._norm_path(path) in selected_norm else self.BORDER_COLOR
                frame.configure(highlightbackground=color)

    def _sync_to_controller(self):
        """Replace controller.selected_thumbnails with the active strip selection."""
        if not self.controller:
            return
        selected_norm = {self._norm_path(p) for p in self._selected_paths}
        ordered = [p for p in self._current_video_paths if self._norm_path(p) in selected_norm]

        vf_by_norm = {}
        for i, vf in enumerate(getattr(self.controller, "video_files", None) or ()):
            vp = vf.get("path") if isinstance(vf, dict) else None
            if vp:
                vf_by_norm.setdefault(self._norm_path(vp), (i, vp))

        thumb_labels = getattr(self.controller, "thumbnail_labels", None) or {}
        lookup_label = getattr(self.controller, "_thumbnail_label_info_for_path", None)

        new_sel = []
        for path in ordered:
            hit = vf_by_norm.get(self._norm_path(path))
            if hit is not None:
                idx, canonical_path = hit
                lbl = lookup_label(canonical_path, idx) if callable(lookup_label) else (
                    thumb_labels.get(canonical_path) or thumb_labels.get(path)
                )
                if lbl is None:
                    # Offscreen virtual-grid item still needs a valid 3-tuple for batch actions.
                    lbl = {"index": idx, "canvas": None, "label": None}
                new_sel.append((canonical_path, lbl, idx))
            elif os.path.exists(path):
                new_sel.append((path, {"index": None, "canvas": None, "label": None}, None))

        self.controller.selected_thumbnails = new_sel
        if new_sel:
            last_path = new_sel[-1][0]
            self.controller.selected_file_path = last_path
            self.controller.selected_thumbnail_index = new_sel[-1][2]
        else:
            last_path = None
            self.controller.selected_file_path = None
            self.controller.selected_thumbnail_index = None

        self.controller.update_thumbnail_selection()
        if getattr(self.controller, "_vg_active", False) and hasattr(
            self.controller, "_vg_reapply_selection"
        ):
            self.controller._vg_reapply_selection()

        if last_path:
            try:
                if hasattr(self.controller, "update_panel_info"):
                    self.controller.update_panel_info(last_path)
                if hasattr(self.controller, "notify_caption_selection"):
                    self.controller.notify_caption_selection(last_path)
            except Exception:
                pass

    def _on_strip_click(self, event, video_path):
        shift = bool(event.state & 0x0001)
        ctrl  = bool(event.state & 0x0004)
        norm_clicked = self._norm_path(video_path)
        norm_list = [self._norm_path(p) for p in self._current_video_paths]

        if shift and self._anchor_path and self._norm_path(self._anchor_path) in norm_list:
            i1 = norm_list.index(self._norm_path(self._anchor_path))
            i2 = norm_list.index(norm_clicked) if norm_clicked in norm_list else i1
            start, end = sorted([i1, i2])
            self._selected_paths = set(self._current_video_paths[start:end + 1])

        elif ctrl:
            existing = [p for p in self._selected_paths if self._norm_path(p) == norm_clicked]
            if existing:
                for p in existing:
                    self._selected_paths.discard(p)
            else:
                self._selected_paths.add(video_path)
                self._anchor_path = video_path

        else:
            self._selected_paths = {video_path}
            self._anchor_path = video_path

        self._update_all_borders()
        self._sync_to_controller()

    def _on_strip_double_click(self, video_path):
        self._selected_paths = {video_path}
        self._anchor_path = video_path
        self._update_all_borders()
        self._sync_to_controller()
        if not self.controller:
            return
        self.controller.open_video_player(video_path, os.path.basename(video_path))

    def _on_strip_right_click(self, event, video_path):
        """Show thumbnail browser context menu scoped strictly to strip selection."""
        self._on_hover_leave()
        if not video_path:
            return "break"
        if not os.path.exists(video_path):
            self.remove_videos([video_path])
            return "break"

        if not self._is_path_selected(video_path):
            self._selected_paths = {video_path}
            self._anchor_path = video_path
            self._update_all_borders()

        self._sync_to_controller()

        if not self.controller or not hasattr(self.controller, "show_thumbnail_context_menu"):
            return "break"

        target_path = video_path
        norm_clicked = self._norm_path(video_path)
        for item in getattr(self.controller, "selected_thumbnails", None) or ():
            p = item[0] if isinstance(item, (list, tuple)) and item else item
            if p and self._norm_path(p) == norm_clicked:
                target_path = p
                break

        self.controller.show_thumbnail_context_menu(event, target_path)
        return "break"

    def update_video_path(self, old_path: str, new_path: str) -> bool:
        """Update strip metadata and widget bindings after a file rename."""
        old_key = self._norm_path(old_path)
        if not old_key or old_key not in self._strip_entries:
            return False

        entry = self._strip_entries.pop(old_key)
        new_key = self._norm_path(new_path)

        self._current_video_paths = [
            new_path if self._norm_path(p) == old_key else p
            for p in self._current_video_paths
        ]
        self._selected_paths = {
            new_path if self._norm_path(p) == old_key else p
            for p in self._selected_paths
        }
        if self._anchor_path and self._norm_path(self._anchor_path) == old_key:
            self._anchor_path = new_path

        entry["path_ref"][0] = new_path
        for widget in entry["widgets"]:
            if widget and widget.winfo_exists():
                widget.file_path = new_path

        name_lbl = entry.get("name_label")
        if name_lbl is not None and name_lbl.winfo_exists():
            name_lbl.configure(text=os.path.basename(new_path))

        self._strip_entries[new_key] = entry
        for k in [k for k in self._strip_frames if self._norm_path(k) == old_key]:
            self._strip_frames.pop(k, None)
        self._strip_frames[new_path] = entry["frame"]
        return True

    def remove_videos(self, paths) -> int:
        """Remove deleted strips in place and restore single preview if empty."""
        dead = {self._norm_path(p) for p in (paths or ()) if p}
        if not dead:
            return 0

        self._current_video_paths = [
            p for p in self._current_video_paths if self._norm_path(p) not in dead
        ]
        self._selected_paths = {
            p for p in self._selected_paths if self._norm_path(p) not in dead
        }
        if self._anchor_path and self._norm_path(self._anchor_path) in dead:
            self._anchor_path = None

        removed = 0
        for key in list(self._strip_entries.keys()):
            if key not in dead:
                continue
            entry = self._strip_entries.pop(key)
            frame = entry.get("frame")
            if frame is not None and frame.winfo_exists():
                frame.destroy()
            removed += 1

        for k in [k for k in self._strip_frames if self._norm_path(k) in dead]:
            self._strip_frames.pop(k, None)

        self._thumb_canvases = [
            c for c in self._thumb_canvases if c is not None and c.winfo_exists()
        ]
        self._refresh_vscroll_region()
        self.after_idle(self._update_vscroll_visibility)
        self.after_idle(self._update_hscroll_visibility)

        if (
            not self._current_video_paths
            and self.controller
            and hasattr(self.controller, "_show_single_preview")
            and self.winfo_ismapped()
        ):
            self.controller._show_single_preview()

        return removed
