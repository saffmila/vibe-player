"""
spandrel_post_process_ui.py — Shared post-process controls for Upscale + Preview.

Both windows build sliders from ``POST_PROCESS_SLIDERS`` so labels, ranges, and
values stay in one place.
"""

from __future__ import annotations

import tkinter as tk
from typing import Any, Callable

import customtkinter as ctk

from spandrel_post_process import (
    POST_PROCESS_SLIDERS,
    format_slider_value,
    normalize_post_process,
)


class PostProcessPanel:
    """Checkbox + metadata-driven sliders. ``on_change`` gets a normalized dict."""

    def __init__(
        self,
        parent,
        *,
        initial: dict[str, Any] | None = None,
        on_change: Callable[[dict[str, Any]], None] | None = None,
        compact: bool = False,
    ) -> None:
        self.on_change = on_change
        self._syncing = False
        self._compact = bool(compact)
        pp = normalize_post_process(initial)

        self.frame = ctk.CTkFrame(parent, fg_color="transparent")
        self._enabled_var = ctk.BooleanVar(value=bool(pp.get("enabled")))
        self._vars: dict[str, tk.DoubleVar] = {}
        self._sliders: dict[str, ctk.CTkSlider] = {}
        self._readouts: dict[str, ctk.CTkLabel] = {}
        self._labels: dict[str, ctk.CTkLabel] = {}

        font_size = 11 if compact else 12
        cb_w = 16 if compact else 16
        label_w = 52 if compact else 64
        value_w = 40 if compact else 44
        slider_w = 120 if compact else 140

        head = ctk.CTkFrame(self.frame, fg_color="transparent")
        head.pack(fill="x")
        self.checkbox = ctk.CTkCheckBox(
            head,
            text="Post-process",
            variable=self._enabled_var,
            command=self._on_toggle,
            width=118 if compact else 130,
            checkbox_width=cb_w,
            checkbox_height=cb_w,
            font=ctk.CTkFont(size=font_size),
        )
        self.checkbox.pack(side="left")

        grid = ctk.CTkFrame(self.frame, fg_color="transparent")
        grid.pack(fill="x", pady=(4, 0))
        columns = 2
        for idx, spec in enumerate(POST_PROCESS_SLIDERS):
            key = str(spec["key"])
            row = idx // columns
            col = idx % columns
            cell = ctk.CTkFrame(grid, fg_color="transparent")
            cell.grid(row=row, column=col, sticky="ew", padx=(0, 10), pady=2)
            grid.grid_columnconfigure(col, weight=1)

            init_val = pp.get(key)
            if init_val is None:
                init_val = spec["default"]
            var = tk.DoubleVar(value=float(init_val))
            self._vars[key] = var
            lab = ctk.CTkLabel(
                cell,
                text=str(spec["label"]),
                width=label_w,
                anchor="w",
                font=ctk.CTkFont(size=font_size),
                text_color="#c0c0c0",
            )
            lab.pack(side="left")
            self._labels[key] = lab
            slider = ctk.CTkSlider(
                cell,
                from_=float(spec["from_"]),
                to=float(spec["to"]),
                number_of_steps=int(spec["steps"]),
                variable=var,
                width=slider_w,
                command=lambda _v, k=key: self._on_slide(k),
            )
            slider.pack(side="left", fill="x", expand=True, padx=(4, 4))
            self._sliders[key] = slider
            readout = ctk.CTkLabel(
                cell,
                text=format_slider_value(key, var.get()),
                width=value_w,
                anchor="w",
                font=ctk.CTkFont(size=11),
                text_color="#8ab4c8" if pp.get("enabled") else "#666",
            )
            readout.pack(side="left")
            self._readouts[key] = readout

        self._refresh_readouts()

    def pack(self, **kwargs) -> None:
        self.frame.pack(**kwargs)

    def widgets(self) -> list:
        out: list = [self.checkbox]
        out.extend(self._sliders.values())
        return out

    def get_settings(self) -> dict[str, Any]:
        raw: dict[str, Any] = {"enabled": bool(self._enabled_var.get())}
        for key, var in self._vars.items():
            try:
                raw[key] = float(var.get())
            except Exception:
                raw[key] = None
        return normalize_post_process(raw)

    def set_settings(self, settings: dict[str, Any] | None) -> None:
        pp = normalize_post_process(settings)
        self._syncing = True
        try:
            self._enabled_var.set(bool(pp.get("enabled")))
            for spec in POST_PROCESS_SLIDERS:
                key = str(spec["key"])
                var = self._vars.get(key)
                if var is None:
                    continue
                next_val = pp.get(key)
                if next_val is None:
                    next_val = spec["default"]
                var.set(float(next_val))
            self._refresh_readouts()
        finally:
            self._syncing = False

    def set_interactive(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        for widget in self.widgets():
            try:
                widget.configure(state=state)
            except Exception:
                pass

    def _refresh_readouts(self) -> None:
        enabled = bool(self._enabled_var.get())
        color = "#8ab4c8" if enabled else "#666"
        label_color = "#c0c0c0" if enabled else "#777"
        for key, readout in self._readouts.items():
            var = self._vars.get(key)
            try:
                value = float(var.get()) if var is not None else 0.0
            except Exception:
                value = 0.0
            try:
                readout.configure(text=format_slider_value(key, value), text_color=color)
            except Exception:
                pass
            lab = self._labels.get(key)
            if lab is not None:
                try:
                    lab.configure(text_color=label_color)
                except Exception:
                    pass

    def _emit(self) -> None:
        if self._syncing:
            return
        cb = self.on_change
        if not callable(cb):
            return
        try:
            cb(self.get_settings())
        except Exception:
            pass

    def _on_toggle(self) -> None:
        self._refresh_readouts()
        self._emit()

    def _on_slide(self, _key: str) -> None:
        if not self._syncing and not bool(self._enabled_var.get()):
            self._enabled_var.set(True)
        self._refresh_readouts()
        self._emit()
