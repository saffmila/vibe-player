"""
Right-side info panel for Vibe Player (metadata, tags, EXIF, video, database, preview).

Hosts tabbed metadata, optional embedded preview player, and multi-timeline controls.
"""

import customtkinter as ctk
import tkinter as tk
from video_operations import VideoPlayer, embed_vlc_window
from PIL import Image, ImageTk
from image_loader import load_pil_frames
import os
import queue
import threading
import time

import logging


def _format_resolution(width, height):
    try:
        width = int(width or 0)
        height = int(height or 0)
    except (TypeError, ValueError):
        return "?"
    if width <= 0 or height <= 0:
        return "?"
    return f"{width} x {height}"


def _format_duration(duration):
    try:
        duration = float(duration or 0)
    except (TypeError, ValueError):
        return "?"
    if duration <= 0:
        return "?"
    return f"{duration:.1f} s"


def _format_optional(value):
    return value if value not in (None, "") else "?"


def _format_bytes(num_bytes):
    try:
        num_bytes = float(num_bytes or 0)
    except (TypeError, ValueError):
        return "?"
    gb = num_bytes / (1024 ** 3)
    if gb >= 1024:
        return f"{gb / 1024:.2f} TB"
    return f"{gb:.1f} GB"


class InfoPanelFrame(ctk.CTkFrame):
    def __init__(self, parent):
        super().__init__(parent, height=150)
        logging.debug("InfoPanel initializing")
        # Preview: worker may only push file-check results; VLC + Tk stay on the main thread.
        self._preview_ticket = 0
        self._preview_ready_queue = queue.Queue(maxsize=64)
        self._preview_io_queue: queue.Queue = queue.Queue(maxsize=8)
        self._preview_io_worker_started = False
        self._preview_anim_after_id = None
        self._preview_anim_photos = []
        self._preview_anim_durations = []
        self._preview_anim_index = 0
        self._preview_ready_poll_after_id = None
        self._preview_stop_poll_after_id = None
        self._preview_force_pause_after_id = None
        
        self.pack_propagate(False)
        self.collapsed = False

        self.content_frame = ctk.CTkFrame(self, fg_color="transparent")
        self.content_frame.pack(fill="both", expand=True)

        self.tabs = ctk.CTkTabview(self.content_frame)
        self.tabs.pack(fill="both", expand=True, padx=5, pady=5)
        
        self.tab_preview = self.tabs.add("Preview")

        

        self.preview_player = None

        # Bottom bar: VIDEO/STRIPS toggle + Auto Play + zoom menu
        self._preview_bottom_bar = ctk.CTkFrame(self.tab_preview, fg_color="transparent", height=28)
        self._preview_bottom_bar.pack(side="bottom", fill="x", pady=(2, 4), padx=6)
        self._preview_bottom_bar.pack_propagate(False)

        # VIDEO / STRIPS mode toggle
        self.preview_mode_var = ctk.StringVar(value="Video")
        self.preview_mode_switch = ctk.CTkSegmentedButton(
            self._preview_bottom_bar,
            values=["Video", "Strips"],
            variable=self.preview_mode_var,
            width=120,
            height=22,
            font=ctk.CTkFont(size=11),
            fg_color=("gray75", "gray25"),
            selected_color=("gray55", "gray40"),
            selected_hover_color=("gray50", "gray45"),
            unselected_color=("gray75", "gray25"),
            text_color=("gray20", "gray80"),
        )
        self.preview_mode_switch.pack(side="left", padx=(4, 8))

        # Initialize Auto Play checkbox
        self.preview_auto_play_var = ctk.BooleanVar(value=True)
        self.auto_play_frame = ctk.CTkFrame(self._preview_bottom_bar, fg_color="transparent")
        self.auto_play_frame.pack(side="left", padx=(14, 0))
        self.auto_play_label = ctk.CTkLabel(
            self.auto_play_frame,
            text="Auto Play",
            font=("Arial", 11),
            text_color="gray",
        )
        self.auto_play_label.pack(side="left", padx=(0, 6))
        self.auto_play_checkbox = ctk.CTkCheckBox(
            self.auto_play_frame,
            text="",
            variable=self.preview_auto_play_var,
            checkbox_width=14,
            checkbox_height=14,
            border_width=2,
            width=14,
        )
        self.auto_play_checkbox.pack(side="left", padx=(0, 0))

        # Stored in Preferences as "Preview window strip limit"; no inline checkbox in preview.
        self.multiTimeline_limit_var = ctk.BooleanVar(value=True)
        self.preview_zoom_button = tk.Button(
            self._preview_bottom_bar,
            text="🔍",
            font=("Segoe UI", 13),
            fg="#5C5C5C",
            bg="#2b2b2b",
            activebackground="#333333",
            activeforeground="#b0b0b0",
            disabledforeground="#666666",
            relief="flat",
            borderwidth=0,
            highlightthickness=0,
            padx=0,
            pady=0,
            width=3,
            cursor="hand2",
            command=self.show_preview_zoom_menu,
        )
        self.preview_zoom_button.pack(side="right", padx=(0, 4))
        self.preview_zoom_button.bind("<Button-3>", self.show_preview_zoom_menu)
        self.preview_mode_var.trace_add("write", lambda *_: self._update_preview_zoom_button_state())
        self._update_preview_zoom_button_state()
        
        # General + Database merged into a single tab (catalog fields live below the basics).
        self.database_labels = []

        # Tabs: GENERAL
        self.tab_general = self.tabs.add("General")
        self.label_name = ctk.CTkLabel(self.tab_general, text="Name:")
        self.label_size = ctk.CTkLabel(self.tab_general, text="Size:")
        self.label_dim = ctk.CTkLabel(self.tab_general, text="Resolution:")
        self.label_date = ctk.CTkLabel(self.tab_general, text="Modified:")

        for w in [self.label_name, self.label_size, self.label_dim, self.label_date]:
            w.pack(anchor="w", padx=10, pady=2)

        # Catalog/DB section header + container for dynamically rebuilt rows.
        self.database_header = ctk.CTkLabel(
            self.tab_general, text="\u2500\u2500 Database \u2500\u2500",
            font=("Arial", 10, "bold"), text_color="gray60",
        )
        self.database_header.pack(anchor="w", padx=8, pady=(8, 1))
        self.database_section = ctk.CTkFrame(self.tab_general, fg_color="transparent")
        self.database_section.pack(fill="x")

        # Tabs: METADATA / Tags
        self.tab_tags = self.tabs.add("Tags")
        self.label_rating = ctk.CTkLabel(self.tab_tags, text="Rating:")
        self.label_keywords = ctk.CTkLabel(self.tab_tags, text="Keywords:")
        for w in [self.label_rating, self.label_keywords]:
            w.pack(anchor="w", padx=10, pady=2)

        # Tabs: EXIF
        self.tab_exif = self.tabs.add("EXIF")
        self.exif_labels = []

        # Tabs: VIDEO
        self.tab_video = self.tabs.add("Video")

        def _section(text):
            lbl = ctk.CTkLabel(self.tab_video, text=text,
                               font=("Arial", 10, "bold"), text_color="gray60")
            lbl.pack(anchor="w", padx=8, pady=(6, 1))
            return lbl

        def _row(text):
            lbl = ctk.CTkLabel(self.tab_video, text=text, anchor="w")
            lbl.pack(anchor="w", padx=16, pady=1)
            return lbl

        _section("── Video ──")
        self.label_codec       = _row("Codec: ?")
        self.label_video_resolution = _row("Resolution: ?")
        self.label_duration    = _row("Duration: ?")
        self.label_fps         = _row("FPS: ?")
        self.label_compression = _row("Compression: ?")
        self.label_bitrate     = _row("Bitrate: ?")

        _section("── Color ──")
        self.label_bit_depth          = _row("Bit Depth: ?")
        self.label_color_space        = _row("Color Space: ?")
        self.label_chroma_subsampling = _row("Chroma: ?")

        _section("── Audio ──")
        self.label_audio_codec       = _row("Audio Codec: ?")
        self.label_audio_channels    = _row("Channels: ?")
        self.label_audio_sample_rate = _row("Sample Rate: ?")
        self.label_audio_bitrate     = _row("Audio Bitrate: ?")

        _section("── Details ──")
        self.label_scan_type         = _row("Scan Type: ?")
        self.label_encoder_library   = _row("Encoder: ?")
        self.label_compression_ratio = _row("Comp. Ratio: ?")

        self._build_catalog_tab()
        # Start PreviewIO before first thumb click. Lazy Thread.start() on the UI
        # path deadlocks when another thread hits tkinter.font.Font.__del__ during
        # bootstrap (UI waits on _started; Font.__del__ waits on the Tk main thread).
        self._ensure_preview_io_worker()

    # ------------------------------------------------------------------ #
    #  GLOBAL CATALOG TAB                                                 #
    # ------------------------------------------------------------------ #

    CATALOG_VIDEO_COLOR = "#4caf50"
    CATALOG_IMAGE_COLOR = "#00bfff"
    CATALOG_OTHER_COLOR = "#5c5c5c"
    CATALOG_DONUT_SIZE  = 300
    # Catalog fonts (~30% smaller than the first oversized pass, to fit the panel).
    CATALOG_ICON_FONT       = 11
    CATALOG_TEXT_FONT       = 11
    CATALOG_SMALL_FONT      = 9
    CATALOG_DONUT_NUM_FONT  = 22
    CATALOG_DONUT_SUB_FONT  = 10

    # Icon + label key per stat row (icon column is fixed-width so all values left-align).
    CATALOG_STAT_ROWS = (
        ("\U0001F4C1", "Total Files", None),
        ("\U0001F3AC", "Videos", CATALOG_VIDEO_COLOR),
        ("\U0001F5BC\uFE0F", "Images", CATALOG_IMAGE_COLOR),
        ("\U0001F3F7\uFE0F", "Keywords", None),
    )

    def _build_catalog_tab(self):
        """Library-wide statistics: counts + a lightweight donut drawn on a tk.Canvas."""
        self.tab_catalog = self.tabs.add("Catalog")

        # Donut chart — plain tk.Canvas, no extra dependency (matplotlib avoided on purpose).
        size = self.CATALOG_DONUT_SIZE
        self.catalog_canvas = tk.Canvas(
            self.tab_catalog,
            width=size,
            height=size,
            bg="#2b2b2b",
            highlightthickness=0,
        )
        self.catalog_canvas.pack(pady=(16, 12))

        # Two side-by-side columns under the donut to keep the panel short:
        # left = counts, a thin divider, right = disk usage.
        columns = ctk.CTkFrame(self.tab_catalog, fg_color="transparent")
        columns.pack(fill="both", expand=True, padx=14, pady=(10, 0))
        columns.grid_columnconfigure(0, weight=1, uniform="catalog_cols")
        columns.grid_columnconfigure(1, weight=0)  # divider
        columns.grid_columnconfigure(2, weight=1, uniform="catalog_cols")

        icon_font = ctk.CTkFont(size=self.CATALOG_ICON_FONT)
        stat_font = ctk.CTkFont(size=self.CATALOG_TEXT_FONT)

        # --- Left column: counts (centered icon cell + left-aligned value column) ---
        stats_frame = ctk.CTkFrame(columns, fg_color="transparent")
        stats_frame.grid(row=0, column=0, sticky="nw")
        stats_frame.grid_columnconfigure(0, minsize=26)
        stats_frame.grid_columnconfigure(1, weight=1)
        self._catalog_value_labels = {}
        for i, (icon, key, color) in enumerate(self.CATALOG_STAT_ROWS):
            ctk.CTkLabel(
                stats_frame, text=icon, font=icon_font, anchor="center"
            ).grid(row=i, column=0, sticky="nsew", padx=(0, 6), pady=3)
            val = ctk.CTkLabel(
                stats_frame, text=f"{key}: \u2014", font=stat_font, anchor="w",
                **({"text_color": color} if color else {}),
            )
            val.grid(row=i, column=1, sticky="w", pady=3)
            self._catalog_value_labels[key] = val

        # --- Vertical divider between the two columns ---
        ctk.CTkFrame(columns, width=1, fg_color="gray30").grid(
            row=0, column=1, sticky="ns", padx=8
        )

        # --- Right column: disk usage (auto, computed during idle, cached to disk) ---
        disk_col = ctk.CTkFrame(columns, fg_color="transparent")
        disk_col.grid(row=0, column=2, sticky="nw")

        # Heading: no icon (it blended into the rows) + colon so it reads as a title.
        self.catalog_disk_header = ctk.CTkLabel(
            disk_col, text="Disk usage:",
            font=ctk.CTkFont(size=self.CATALOG_TEXT_FONT + 1, weight="bold"),
            text_color="gray80", anchor="w",
        )
        self.catalog_disk_header.pack(anchor="w", pady=(0, 4))

        # Drives sit directly under the heading.
        self.catalog_disk_frame = ctk.CTkFrame(disk_col, fg_color="transparent")
        self.catalog_disk_frame.pack(fill="x")
        self.catalog_disk_frame.grid_columnconfigure(0, minsize=26)
        self.catalog_disk_frame.grid_columnconfigure(1, weight=1)
        self._catalog_disk_labels = []

        # "As of" timestamp goes to the very bottom, separated under both columns.
        self.catalog_disk_status = ctk.CTkLabel(
            self.tab_catalog,
            text="Disk usage is calculated automatically when idle\u2026",
            font=ctk.CTkFont(size=self.CATALOG_SMALL_FONT),
            text_color="gray50", anchor="w",
        )
        self.catalog_disk_status.pack(anchor="w", padx=16, pady=(14, 0))

        self._draw_catalog_donut(0, 0, 0, 0)

    def update_catalog_stats(self, stats):
        """Populate the Catalog tab from a Database.get_global_catalog_stats() dict."""
        if not stats:
            return
        total = int(stats.get("total_files", 0) or 0)
        videos = int(stats.get("video_count", 0) or 0)
        images = int(stats.get("image_count", 0) or 0)
        keywords = int(stats.get("unique_keyword_count", 0) or 0)

        labels = getattr(self, "_catalog_value_labels", {})
        values = {
            "Total Files": total,
            "Videos": videos,
            "Images": images,
            "Keywords": keywords,
        }
        for key, value in values.items():
            if key in labels:
                labels[key].configure(text=f"{key}: {value:,}")

        other = max(0, total - videos - images)
        self._draw_catalog_donut(videos, images, other, total)

    def update_disk_usage(self, usage, computed_at=None):
        """Render per-drive disk usage (dict drive->bytes). computed_at is an epoch float."""
        frame = getattr(self, "catalog_disk_frame", None)
        if frame is None or not frame.winfo_exists():
            return

        for lbl in self._catalog_disk_labels:
            lbl.destroy()
        self._catalog_disk_labels.clear()

        status = getattr(self, "catalog_disk_status", None)
        if not usage:
            if status is not None:
                status.configure(text="No accessible files yet.")
            return

        if status is not None:
            if computed_at:
                when = time.strftime("%H:%M", time.localtime(computed_at))
                status.configure(text=f"As of {when}")
            else:
                status.configure(text="")

        icon_font = ctk.CTkFont(size=self.CATALOG_ICON_FONT)
        disk_font = ctk.CTkFont(size=self.CATALOG_TEXT_FONT)
        for i, drive in enumerate(sorted(usage)):
            ic = ctk.CTkLabel(frame, text="\U0001F4BD", font=icon_font, anchor="center")
            ic.grid(row=i, column=0, sticky="nsew", padx=(0, 6), pady=2)
            val = ctk.CTkLabel(
                frame, text=f"{drive}   {_format_bytes(usage[drive])}",
                font=disk_font, anchor="w",
            )
            val.grid(row=i, column=1, sticky="w", pady=2)
            self._catalog_disk_labels.extend([ic, val])

    def _draw_catalog_donut(self, videos, images, other, total):
        canvas = getattr(self, "catalog_canvas", None)
        if canvas is None or not canvas.winfo_exists():
            return
        canvas.delete("all")

        size = self.CATALOG_DONUT_SIZE
        pad = 28
        ring_width = 40
        bbox = (pad, pad, size - pad, size - pad)
        cx = cy = size / 2

        if total <= 0:
            canvas.create_oval(*bbox, outline="#3a3a3a", width=ring_width)
            canvas.create_text(cx, cy, text="0", fill="#888888",
                               font=("Segoe UI", self.CATALOG_DONUT_NUM_FONT, "bold"))
            return

        segments = [
            (videos, self.CATALOG_VIDEO_COLOR),
            (images, self.CATALOG_IMAGE_COLOR),
            (other, self.CATALOG_OTHER_COLOR),
        ]

        # A single segment covering the whole ring: tk.create_arc draws nothing at
        # extent ±360, so fall back to a full oval in that case.
        non_zero = [(v, c) for v, c in segments if v > 0]
        if len(non_zero) == 1:
            canvas.create_oval(*bbox, outline=non_zero[0][1], width=ring_width)
        else:
            start = 90.0
            for value, color in segments:
                if value <= 0:
                    continue
                extent = -360.0 * (value / total)  # negative = clockwise
                canvas.create_arc(*bbox, start=start, extent=extent,
                                  style="arc", outline=color, width=ring_width)
                start += extent

        canvas.create_text(cx, cy - 8, text=f"{total:,}",
                           fill="#e0e0e0", font=("Segoe UI", self.CATALOG_DONUT_NUM_FONT, "bold"))
        canvas.create_text(cx, cy + 27, text="files",
                           fill="#888888", font=("Segoe UI", self.CATALOG_DONUT_SUB_FONT))

    def _app_controller(self):
        container = getattr(self, "master", None)
        return getattr(container, "app", None) or self._preview_controller()

    def _preview_strips_viewer(self):
        controller = self._app_controller()
        viewer = getattr(controller, "multi_viewer", None) if controller else None
        if viewer is None:
            return None
        try:
            if not viewer.winfo_exists():
                return None
        except Exception:
            return None
        return viewer

    def _preview_zoom_action(self, action):
        if getattr(self.preview_mode_var, "get", lambda: "Video")() != "Strips":
            return
        viewer = self._preview_strips_viewer()
        if viewer is None:
            return
        fn = getattr(viewer, action, None)
        if callable(fn):
            fn()

    def _update_preview_zoom_button_state(self):
        in_strips = getattr(self.preview_mode_var, "get", lambda: "Video")() == "Strips"
        viewer_ready = self._preview_strips_viewer() is not None
        if in_strips and viewer_ready:
            self.preview_zoom_button.configure(
                state="normal",
                fg="#5C5C5C",
                bg="#2b2b2b",
                activebackground="#333333",
                activeforeground="#b0b0b0",
            )
        else:
            self.preview_zoom_button.configure(
                state="disabled",
                fg="#666666",
                bg="#2b2b2b",
                activebackground="#2b2b2b",
            )

    def show_preview_zoom_menu(self, event=None):
        self._update_preview_zoom_button_state()
        if self.preview_zoom_button is None or self.preview_zoom_button.cget("state") == "disabled":
            return
        menu = tk.Menu(
            self,
            tearoff=0,
            bg="#2b2b2b",
            fg="white",
            activebackground="#444",
            selectcolor="#d0d0d0",
        )
        in_strips = getattr(self.preview_mode_var, "get", lambda: "Video")() == "Strips"
        state = "normal" if in_strips and self._preview_strips_viewer() is not None else "disabled"
        menu.add_command(label="Zoom In", command=lambda: self._preview_zoom_action("zoom_in"), state=state)
        menu.add_command(label="Zoom Out", command=lambda: self._preview_zoom_action("zoom_out"), state=state)
        menu.add_separator()
        menu.add_command(label="Reset Zoom", command=lambda: self._preview_zoom_action("reset_zoom"), state=state)
        try:
            if event is not None:
                x, y = event.x_root, event.y_root
            else:
                x = self.preview_zoom_button.winfo_rootx()
                y = self.preview_zoom_button.winfo_rooty() + self.preview_zoom_button.winfo_height()
            menu.tk_popup(x, y)
        finally:
            menu.grab_release()

    def _ensure_preview_io_worker(self) -> None:
        """Single background worker for preview I/O (avoid Thread.start storm on thumb browse)."""
        if self._preview_io_worker_started:
            return

        def loop() -> None:
            while True:
                job = self._preview_io_queue.get()
                if job is None:
                    break
                try:
                    job()
                except Exception:
                    logging.debug("[Preview] IO worker job failed", exc_info=True)

        try:
            threading.Thread(target=loop, daemon=True, name="PreviewIO").start()
            self._preview_io_worker_started = True
        except Exception:
            logging.exception("[Preview] Failed to start PreviewIO worker")

    def _submit_preview_io(self, job) -> None:
        """Enqueue preview decode/exists work; drop stale queued jobs, keep the latest."""
        self._ensure_preview_io_worker()
        if not self._preview_io_worker_started:
            # Worker never came up — run sync so preview still works (rare).
            try:
                job()
            except Exception:
                logging.debug("[Preview] sync IO job failed", exc_info=True)
            return
        try:
            while True:
                self._preview_io_queue.get_nowait()
        except queue.Empty:
            pass
        try:
            self._preview_io_queue.put_nowait(job)
        except queue.Full:
            pass

    def show_image_preview(self, image_path):
        """Show an image preview (animated GIF/WebP when applicable).

        Decode/resize off the UI thread so large PNGs don't freeze. PhotoImage
        objects are built on the main thread; animation only swaps the Label image.
        """
        # Invalidate any pending video preview callbacks before detaching preview_player.
        self._cancel_preview_video_timers()
        self._stop_preview_image_animation()
        self._preview_ticket += 1
        self._pending_preview_path = None

        # Stop video preview asynchronously so Tk keeps pumping Win32 D3D11 messages.
        if self.preview_player is not None:
            try:
                if hasattr(self.preview_player, "stop_video_async"):
                    self.preview_player.stop_video_async(detach_hwnd=True)
                else:
                    self.preview_player.stop_video()
                self.preview_player.video_window.pack_forget()
            except Exception:
                pass

        if hasattr(self, "preview_canvas") and self.preview_canvas is not None:
            try:
                if self.preview_canvas.winfo_exists():
                    self.preview_canvas.destroy()
            except Exception as e:
                logging.warning(f"InfoPanel: Error destroying previous canvas: {e}")
        self.preview_canvas = None
        self.preview_image_tk = None

        if not image_path:
            return

        target_width = self.tab_preview.winfo_width() - 20
        target_height = self.tab_preview.winfo_height() - 20
        if target_width <= 1 or target_height <= 1:
            self.tab_preview.update_idletasks()
            target_width = self.tab_preview.winfo_width() - 20
            target_height = self.tab_preview.winfo_height() - 20
        if target_width <= 0:
            target_width = 400
        if target_height <= 0:
            target_height = 300

        self._pending_preview_path = image_path
        self._preview_ticket += 1
        ticket = self._preview_ticket
        path = image_path
        tw, th = target_width, target_height

        def worker():
            err = None
            pil_frames = None
            durations = None
            try:
                if ticket != getattr(self, "_preview_ticket", ticket):
                    return
                if not os.path.isfile(path):
                    err = "File not found."
                else:
                    frames, durations = load_pil_frames(path)
                    prepared = []
                    fit_box = None
                    for frame in frames:
                        try:
                            from PIL import ImageOps
                            frame = ImageOps.exif_transpose(frame) or frame
                        except Exception:
                            pass
                        if fit_box is None:
                            img_w, img_h = frame.size
                            img_ratio = (img_w / img_h) if img_h else 1.0
                            panel_ratio = (
                                tw / th if th else 1.0
                            )
                            if panel_ratio > img_ratio:
                                new_height = th
                                new_width = max(1, int(new_height * img_ratio))
                            else:
                                new_width = tw
                                new_height = max(1, int(new_width / img_ratio))
                            fit_box = (new_width, new_height)
                        # thumbnail() mutates — copy so animation frames stay independent
                        scaled = frame.copy()
                        scaled.thumbnail(fit_box, Image.LANCZOS)
                        prepared.append(scaled)
                    pil_frames = prepared
            except Exception as exc:
                logging.info("[Preview] Image load failed for %s: %s", path, exc)
                err = "Failed to load image."

            def apply():
                if ticket != getattr(self, "_preview_ticket", ticket):
                    return
                if getattr(self, "_pending_preview_path", None) != path:
                    return
                if err or not pil_frames:
                    try:
                        self.show_preview_placeholder(err or "Failed to load image.")
                    except Exception:
                        pass
                    return
                try:
                    self._stop_preview_image_animation()
                    if getattr(self, "preview_canvas", None) is not None:
                        try:
                            if self.preview_canvas.winfo_exists():
                                self.preview_canvas.destroy()
                        except Exception:
                            pass
                        self.preview_canvas = None
                    # PhotoImage must be created on the Tk main thread
                    photos = [ImageTk.PhotoImage(f) for f in pil_frames]
                    self._preview_anim_photos = photos
                    self._preview_anim_durations = list(durations or [0] * len(photos))
                    self._preview_anim_index = 0
                    self.preview_image_tk = photos[0]
                    self.preview_canvas = tk.Label(
                        self.tab_preview, image=self.preview_image_tk, bg="black"
                    )
                    self.preview_canvas.pack(padx=10, pady=10, anchor="center")
                    if len(photos) > 1:
                        self._schedule_preview_anim_frame()
                except Exception as apply_exc:
                    logging.info("[Preview] Failed to show image: %s", apply_exc)

            try:
                self.after(0, apply)
            except Exception:
                pass

        self._submit_preview_io(worker)

    def _stop_preview_image_animation(self):
        """Cancel GIF/WebP preview playback and drop frame PhotoImage refs."""
        job = getattr(self, "_preview_anim_after_id", None)
        if job is not None:
            try:
                self.after_cancel(job)
            except Exception:
                pass
            self._preview_anim_after_id = None
        self._preview_anim_photos = []
        self._preview_anim_durations = []
        self._preview_anim_index = 0
        self._preview_ready_poll_after_id = None
        self._preview_stop_poll_after_id = None
        self._preview_force_pause_after_id = None

    def _schedule_preview_anim_frame(self):
        photos = getattr(self, "_preview_anim_photos", None) or []
        if len(photos) <= 1:
            return
        durs = getattr(self, "_preview_anim_durations", None) or []
        idx = getattr(self, "_preview_anim_index", 0)
        delay = 100
        if durs:
            try:
                delay = int(durs[idx % len(durs)])
            except (TypeError, ValueError):
                delay = 100
        if delay <= 0:
            delay = 100
        delay = max(20, delay)
        self._preview_anim_after_id = self.after(delay, self._advance_preview_anim_frame)

    def _advance_preview_anim_frame(self):
        self._preview_anim_after_id = None
        photos = getattr(self, "_preview_anim_photos", None) or []
        if len(photos) <= 1:
            return
        canvas = getattr(self, "preview_canvas", None)
        if canvas is None:
            return
        try:
            if not canvas.winfo_exists():
                return
        except Exception:
            return
        self._preview_anim_index = (self._preview_anim_index + 1) % len(photos)
        photo = photos[self._preview_anim_index]
        self.preview_image_tk = photo
        try:
            canvas.configure(image=photo)
        except Exception:
            return
        self._schedule_preview_anim_frame()

    def _preview_controller(self):
        pp = getattr(self, "preview_player", None)
        return getattr(pp, "controller", None) if pp else None

    def _main_player_open(self) -> bool:
        ctrl = self._preview_controller()
        if ctrl is None:
            return False
        if getattr(ctrl, "_preview_blocked", False):
            return True
        return getattr(ctrl, "current_video_window", None) is not None

    def _cancel_preview_video_timers(self) -> None:
        """Cancel pending video-preview poll / pause callbacks."""
        for attr in (
            "_preview_ready_poll_after_id",
            "_preview_stop_poll_after_id",
            "_preview_force_pause_after_id",
        ):
            job = getattr(self, attr, None)
            setattr(self, attr, None)
            if job is None:
                continue
            try:
                self.after_cancel(job)
            except Exception:
                pp = getattr(self, "preview_player", None)
                vw = getattr(pp, "video_window", None) if pp else None
                if vw is not None:
                    try:
                        vw.after_cancel(job)
                    except Exception:
                        pass

    def cancel_pending_preview(self) -> None:
        """Invalidate queued/async preview work (e.g. before opening the main player)."""
        self._cancel_preview_video_timers()
        self._stop_preview_image_animation()
        self._pending_preview_path = None
        self._preview_ticket += 1
        try:
            while True:
                self._preview_io_queue.get_nowait()
        except queue.Empty:
            pass

    def _preview_process_ready_queue(self, retries: int = 0) -> None:
        """Tk main thread: consume file-check result from worker, then run VLC."""
        self._preview_ready_poll_after_id = None
        if self._main_player_open():
            return
        want_t = self._preview_ticket
        want_p = getattr(self, "_pending_preview_path", None)
        buf = []
        try:
            while True:
                buf.append(self._preview_ready_queue.get_nowait())
        except queue.Empty:
            pass
        match = None
        for item in buf:
            ticket, vp, ok = item
            if ticket == want_t and vp == want_p:
                match = (vp, ok)
        if match is None:
            if retries < 50:
                self._preview_ready_poll_after_id = self.after(
                    25, lambda r=retries + 1: self._preview_process_ready_queue(r)
                )
            return
        vp, ok = match
        if not ok:
            logging.warning("[Preview] Missing file, skip preview: %s", vp)
            self.show_preview_placeholder("File not found.")
            return
        self._preview_load_media_and_embed(vp, ticket=want_t)

    def _preview_load_media_and_embed(self, vp: str, *, ticket: int | None = None) -> None:
        """VLC media_new + embed + play — must run on Tk main thread only."""
        req_ticket = self._preview_ticket if ticket is None else ticket

        def _is_stale() -> bool:
            if self._main_player_open():
                return True
            if req_ticket != getattr(self, "_preview_ticket", req_ticket):
                return True
            return getattr(self, "_pending_preview_path", None) != vp

        if _is_stale():
            return

        def embed_and_play_in_gui():
            if _is_stale():
                logging.info("[GUI] Preview request obsolete (user clicked elsewhere).")
                return

            pp = getattr(self, "preview_player", None)
            if pp is None:
                return
            frame = pp.video_window
            if not frame.winfo_exists():
                logging.info("[GUI] Preview video_window does not exist.")
                return

            try:
                if getattr(self, "preview_canvas", None) is not None:
                    self.preview_canvas.destroy()
                    self.preview_canvas = None

                if not frame.winfo_ismapped():
                    frame.pack(expand=True, fill="both")

                # Cancel prior stop-poll / force-pause timers before starting a new transition.
                for attr in ("_preview_stop_poll_after_id", "_preview_force_pause_after_id"):
                    job = getattr(self, attr, None)
                    setattr(self, attr, None)
                    if job is not None:
                        try:
                            self.after_cancel(job)
                        except Exception:
                            pass

                def _attach_and_play():
                    if _is_stale() or not frame.winfo_exists():
                        return
                    if not pp._ensure_vlc_player():
                        self.show_preview_placeholder("Failed to load video.")
                        return

                    media = None
                    try:
                        media = pp._create_media(vp)
                        if hasattr(pp, "_apply_preview_media_options"):
                            pp._apply_preview_media_options(media)
                    except Exception as exc:
                        logging.info("[Preview] VLC media create failed: %s", exc)
                        media = None

                    if media is None:
                        self.show_preview_placeholder("Failed to load video.")
                        return

                    if _is_stale() or not frame.winfo_exists():
                        try:
                            media.release()
                        except Exception:
                            pass
                        return

                    pp.video_path = vp
                    try:
                        pp.player.set_media(media)
                    finally:
                        # set_media() retains its own reference and vlc.Media.__del__ is None,
                        # so our creation reference must be released explicitly or it leaks.
                        try:
                            media.release()
                        except Exception:
                            pass
                    pp._mark_media_loaded()
                    # update_idletasks() maps the frame without dispatching arbitrary events
                    # (a full update() re-enters Tk handlers while VLC is being attached).
                    frame.update_idletasks()
                    embed_vlc_window(pp.player, frame.winfo_id())
                    pp._ensure_preview_muted()
                    pp.player.play()
                    pp._schedule_preview_mute_retries()
                    pp.playing = True

                    if hasattr(self, "preview_auto_play_var") and not self.preview_auto_play_var.get():
                        def force_pause():
                            self._preview_force_pause_after_id = None
                            if _is_stale():
                                return
                            cur_pp = getattr(self, "preview_player", None)
                            if cur_pp and cur_pp.player and not cur_pp._is_vlc_stop_in_flight():
                                cur_pp._ensure_preview_muted()
                                cur_pp.player.pause()
                                cur_pp.playing = False

                        self._preview_force_pause_after_id = self.after(400, force_pause)

                    vl = getattr(pp, "video_label", None)
                    if vl is not None:
                        try:
                            if vl.winfo_exists():
                                vl.bind("<Button-1>", pp.toggle_play)
                        except Exception:
                            pass
                    frame.bind("<Button-1>", pp.toggle_play)

                # Stop previous media without blocking the Tk loop so Win32 D3D11 teardown
                # messages are pumped while libVLC finishes stopping.
                stop_state = pp._begin_async_stop(detach_hwnd=True)
                if stop_state is None or stop_state.done.is_set():
                    if getattr(pp, "_vlc_async_stop", None) is stop_state:
                        pp._vlc_async_stop = None
                    _attach_and_play()
                    return

                def _poll_stop_ready():
                    self._preview_stop_poll_after_id = None
                    if _is_stale() or not frame.winfo_exists():
                        return
                    if stop_state.done.is_set():
                        if getattr(pp, "_vlc_async_stop", None) is stop_state:
                            pp._vlc_async_stop = None
                        _attach_and_play()
                        return
                    if (time.monotonic() - stop_state.started_mono) >= 1.5:
                        logging.error(
                            "[Preview][VLC] async stop timed out after 1.5s — retiring wedged MediaPlayer"
                        )
                        if not pp._retire_wedged_player(recreate=True):
                            self.show_preview_placeholder("Error playing video.")
                            return
                        _attach_and_play()
                        return
                    self._preview_stop_poll_after_id = self.after(15, _poll_stop_ready)

                self._preview_stop_poll_after_id = self.after(15, _poll_stop_ready)

            except Exception as e:
                logging.info("[GUI] embed/play failed:%s ", e)
                self.show_preview_placeholder("Error playing video.")

        self.after(0, embed_and_play_in_gui)

    def start_video_preview(self, video_path):
        """
        Starts video preview in the info panel.
        A background thread only checks that the file exists (keeps UI responsive while browsing).
        VLC (media_new, embed window, play) and all Tk updates run on the main thread — never call
        them from the worker (Windows freezes / crashes when Tk/VLC are touched off-thread).
        """
        if self._main_player_open():
            return
        self._cancel_preview_video_timers()
        self._stop_preview_image_animation()
        self._pending_preview_path = video_path
        self._preview_ticket += 1
        ticket = self._preview_ticket
        vp = video_path

        def worker_file_check():
            try:
                if ticket != getattr(self, "_preview_ticket", ticket):
                    return
                ok = os.path.isfile(vp)
                self._preview_ready_queue.put_nowait((ticket, vp, ok))
            except queue.Full:
                pass

        self._submit_preview_io(worker_file_check)
        self._preview_ready_poll_after_id = self.after(
            0, lambda: self._preview_process_ready_queue(0)
        )




    def stop_video_preview(self, *, wait: bool = True):
        """Stop current video preview; ``wait=False`` stays non-blocking for UI switches."""
        self.cancel_pending_preview()
        pp = getattr(self, "preview_player", None)
        if pp is None:
            return
        try:
            if wait:
                if hasattr(pp, "release_held_media"):
                    pp.release_held_media()
                elif hasattr(pp, "stop_video"):
                    pp.stop_video()
            else:
                if hasattr(pp, "stop_video_async"):
                    pp.stop_video_async(detach_hwnd=True)
                elif hasattr(pp, "stop_video"):
                    pp.stop_video()
        except Exception as e:
            logging.debug("[InfoPanel] stop_video_preview: %s", e)

    def show_preview_placeholder(self, text="Loading preview..."):
        """Show placeholder in the preview panel (always uses preview_player.video_window)."""
        frame = getattr(self, "preview_player", None)
        if not frame or not hasattr(self.preview_player, "video_window"):
            logging.info("[WARN] InfoPanel has no preview_player.video_window — placeholder not shown.")
            return

        video_frame = self.preview_player.video_window
        for child in video_frame.winfo_children():
            child.destroy()
        label = tk.Label(video_frame, text=text, fg="gray", bg="black")
        label.pack(expand=True, fill="both")







    def update_info(self, metadata, rating=None, keywords=None):
        # === General ===
        self.label_name.configure(text=f"Name: {metadata.get('name', '?')}")
        size = metadata.get("file_size")
        self.label_size.configure(text=f"Size: {size / (1024 * 1024):.2f} MB" if size else "Size: ?")

        resolution = _format_resolution(metadata.get("width"), metadata.get("height"))
        self.label_dim.configure(text=f"Resolution: {resolution}")

        self.label_date.configure(text=f"Modified: {metadata.get('modified', '?')}")

        # === Tags ===
        self.label_rating.configure(text=f"Rating: {rating if rating is not None else 'Unknown'}")

        if isinstance(keywords, list):
            keywords_final = ", ".join(keywords)
        else:
            keywords_final = str(keywords) if keywords else "None"

        self.label_keywords.configure(text=f"Keywords: {keywords_final}")

        # === Video ===
        duration = metadata.get("duration")
        self.label_duration.configure(text=f"Duration: {_format_duration(duration)}")
        self.label_video_resolution.configure(text=f"Resolution: {resolution}")
        # Rich video metadata (codec/fps/bitrate) is populated separately via update_video_tab()
        # when the Video tab is active — avoid overwriting with '?' if already filled
        if metadata.get("codec"):
            self.label_codec.configure(text=f"Codec: {metadata.get('codec')}")
        if metadata.get("fps"):
            self.label_fps.configure(text=f"FPS: {metadata.get('fps')}")
        if metadata.get("compression"):
            self.label_compression.configure(text=f"Compression: {metadata.get('compression')}")
        if metadata.get("bitrate"):
            self.label_bitrate.configure(text=f"Bitrate: {metadata.get('bitrate')}")
        if metadata.get("audio_bitrate"):
            self.label_audio_bitrate.configure(text=f"Audio Bitrate: {metadata.get('audio_bitrate')}")

        # === EXIF ===
        for lbl in self.exif_labels:
            lbl.destroy()
        self.exif_labels.clear()
        exif = metadata.get("exif")
        if exif:
            for k, v in exif.items():
                lbl = ctk.CTkLabel(self.tab_exif, text=f"{k}: {v}", anchor="w")
                lbl.pack(anchor="w", padx=10, pady=1)
                self.exif_labels.append(lbl)
        else:
            lbl = ctk.CTkLabel(self.tab_exif, text="No EXIF data", anchor="w")
            lbl.pack(anchor="w", padx=10)
            self.exif_labels.append(lbl)

        # === DATABASE section (merged into the General tab) ===
        for lbl in self.database_labels:
            lbl.destroy()
        self.database_labels.clear()

        # Name/Resolution already shown in the General basics above — not repeated here.
        db_fields = [
            ("Path", metadata.get("file_path")),
            ("Duration", _format_duration(metadata.get("duration"))),
            ("Rating", rating),
            ("Keywords", keywords_final),
            ("Cached", "Yes" if metadata.get("is_cached") else "No"),
            ("Thumb Time", _format_optional(metadata.get("thumbnail_timestamp"))),
        ]

        for label, value in db_fields:
            lbl = ctk.CTkLabel(self.database_section, text=f"{label}: {value}", anchor="w")
            lbl.pack(anchor="w", padx=10, pady=1)
            self.database_labels.append(lbl)

    def update_video_tab(self, video_info):
        """Update only the Video tab with rich metadata.
        Called from background extraction when the Video tab is active."""
        def _v(key, fallback="?"):
            val = video_info.get(key)
            return val if val is not None else fallback

        # Video
        self.label_codec.configure(text=f"Codec: {_v('codec')}")
        self.label_video_resolution.configure(
            text=f"Resolution: {_format_resolution(video_info.get('width'), video_info.get('height'))}"
        )
        duration = video_info.get("duration")
        self.label_duration.configure(text=f"Duration: {_format_duration(duration)}")
        self.label_fps.configure(text=f"FPS: {_v('fps')}")
        self.label_compression.configure(text=f"Compression: {_v('compression')}")
        bitrate = video_info.get("bitrate")
        self.label_bitrate.configure(
            text=f"Bitrate: {bitrate // 1000} kbps" if bitrate else "Bitrate: ?"
        )

        # Color
        bit_depth = video_info.get("bit_depth")
        self.label_bit_depth.configure(
            text=f"Bit Depth: {bit_depth}-bit" if bit_depth else "Bit Depth: ?"
        )
        self.label_color_space.configure(text=f"Color Space: {_v('color_space')}")
        self.label_chroma_subsampling.configure(text=f"Chroma: {_v('chroma_subsampling')}")

        # Audio
        self.label_audio_codec.configure(text=f"Audio Codec: {_v('audio_codec')}")
        self.label_audio_channels.configure(text=f"Channels: {_v('audio_channels')}")
        self.label_audio_sample_rate.configure(text=f"Sample Rate: {_v('audio_sample_rate')}")
        audio_br = video_info.get("audio_bitrate")
        self.label_audio_bitrate.configure(
            text=f"Audio Bitrate: {audio_br // 1000} kbps" if audio_br else "Audio Bitrate: ?"
        )

        # Details
        self.label_scan_type.configure(text=f"Scan Type: {_v('scan_type')}")
        encoder = video_info.get("encoder_library")
        self.label_encoder_library.configure(
            text=f"Encoder: {encoder[:40] if encoder and len(encoder) > 40 else _v('encoder_library')}"
        )
        ratio = video_info.get("compression_ratio")
        self.label_compression_ratio.configure(
            text=f"Comp. Ratio: {ratio}:1" if ratio else "Comp. Ratio: ?"
        )

        logging.info("[INFO] Video tab updated: codec=%s fps=%s bitrate=%s bit_depth=%s",
                     video_info.get("codec"), video_info.get("fps"),
                     video_info.get("bitrate"), video_info.get("bit_depth"))

    def reset_video_tab(self):
        """Reset all Video tab fields to '?' when a new file is selected."""
        self.label_codec.configure(text="Codec: ?")
        self.label_video_resolution.configure(text="Resolution: ?")
        self.label_duration.configure(text="Duration: ?")
        self.label_fps.configure(text="FPS: ?")
        self.label_compression.configure(text="Compression: ?")
        self.label_bitrate.configure(text="Bitrate: ?")
        self.label_bit_depth.configure(text="Bit Depth: ?")
        self.label_color_space.configure(text="Color Space: ?")
        self.label_chroma_subsampling.configure(text="Chroma: ?")
        self.label_audio_codec.configure(text="Audio Codec: ?")
        self.label_audio_channels.configure(text="Channels: ?")
        self.label_audio_sample_rate.configure(text="Sample Rate: ?")
        self.label_audio_bitrate.configure(text="Audio Bitrate: ?")
        self.label_scan_type.configure(text="Scan Type: ?")
        self.label_encoder_library.configure(text="Encoder: ?")
        self.label_compression_ratio.configure(text="Comp. Ratio: ?")


