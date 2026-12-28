"""
Prevent permanent UI freezes from Tk/PIL ``__del__`` destructors on worker threads.

Tkinter's ``Font.__del__``, ``Image.__del__``, ``Variable.__del__``, and Pillow's
``ImageTk.PhotoImage.__del__`` / ``BitmapImage.__del__`` call synchronously into
Tcl (``font delete``, ``image delete``, ``globalunsetvar``). When Python cyclic GC
runs any of those destructors during ``threading.Thread.start()`` bootstrap on a
new worker thread, the worker blocks waiting for the Tk main thread to pump Tcl
while the main thread blocks on ``Thread._started`` — a permanent AB-BA deadlock
(see ``[UI-HANG]`` dumps with stacks in ``font.py`` or ``PIL/ImageTk.py`` ``__del__``
+ ``threading.Thread.start``).

Fix:
1. Never call Tcl from those ``__del__`` methods off the main thread; queue the
   Tcl cleanup for a periodic drain on the UI thread.
2. Provide genuinely pre-warmed ``UiSpawn`` daemon workers (``spawn`` and
   ``spawn_daemon``) so UI click/playback paths never invoke ``Thread.start()``
   directly on the Tk main thread.
"""

from __future__ import annotations

import logging
import queue
import threading
import tkinter as tk_mod
import tkinter.font as tkfont
from typing import Any, Callable, Optional

_pending: queue.SimpleQueue[tuple[Any, ...]] = queue.SimpleQueue()
_installed = False
_pil_patched = False
_pump_root: Any = None
_pump_after_id: Optional[str] = None

_SPAWN_WORKER_COUNT = 4
_spawn_queue: queue.SimpleQueue[
    tuple[Callable[..., Any], tuple[Any, ...], dict[str, Any]]
] = queue.SimpleQueue()
_spawn_init_lock = threading.Lock()
_spawn_workers_started = False

_ORIG_FONT_DEL = tkfont.Font.__del__
_ORIG_IMAGE_DEL = tk_mod.Image.__del__
_ORIG_VAR_DEL = tk_mod.Variable.__del__


def _delete_tk_var(tk: Any, name: Any, cmds: Any) -> None:
    if name:
        try:
            if tk.getboolean(tk.call("info", "exists", name)):
                tk.globalunsetvar(name)
        except Exception:
            pass
    if cmds is not None:
        for cmd_name in cmds:
            try:
                tk.deletecommand(cmd_name)
            except Exception:
                pass


def _safe_font_del(self) -> None:
    if not getattr(self, "delete_font", False):
        return
    name = getattr(self, "name", None)
    tk = getattr(self, "_tk", None)
    # Clear flag first so a second GC pass cannot re-enter Tk.
    self.delete_font = False
    if not name or tk is None:
        return
    if threading.current_thread() is threading.main_thread():
        try:
            tk.call("font", "delete", name)
        except Exception:
            pass
        return
    try:
        _pending.put_nowait(("font", tk, name))
    except Exception:
        pass


def _safe_tk_image_del(self) -> None:
    name = getattr(self, "name", None)
    self.name = None
    tk = getattr(self, "tk", None)
    if not name or tk is None:
        return
    if threading.current_thread() is threading.main_thread():
        try:
            tk.call("image", "delete", name)
        except Exception:
            pass
        return
    try:
        _pending.put_nowait(("image", tk, name))
    except Exception:
        pass


def _safe_pil_image_del(self, attr_name: str) -> None:
    photo = getattr(self, attr_name, None)
    if photo is None:
        return
    name = getattr(photo, "name", None)
    # Clear name before returning so tkinter.Image.__del__ on photo does not repeat it.
    photo.name = None
    tk = getattr(photo, "tk", None)
    if not name or tk is None:
        return
    if threading.current_thread() is threading.main_thread():
        try:
            tk.call("image", "delete", name)
        except Exception:
            pass
        return
    try:
        _pending.put_nowait(("image", tk, name))
    except Exception:
        pass


def _safe_pil_photo_del(self) -> None:
    _safe_pil_image_del(self, "_PhotoImage__photo")


def _safe_pil_bitmap_del(self) -> None:
    _safe_pil_image_del(self, "_BitmapImage__photo")


def _safe_var_del(self) -> None:
    tk = getattr(self, "_tk", None)
    name = getattr(self, "_name", None)
    raw_cmds = getattr(self, "_tclCommands", None)
    cmds = tuple(raw_cmds) if raw_cmds is not None else None
    # Clear references first so a second GC pass cannot re-enter Tcl.
    self._tk = None
    self._tclCommands = None
    if tk is None:
        return
    if threading.current_thread() is threading.main_thread():
        _delete_tk_var(tk, name, cmds)
        return
    try:
        _pending.put_nowait(("var", tk, name, cmds))
    except Exception:
        pass


def drain_pending_font_deletes() -> None:
    """Execute Tcl deletes queued by off-thread ``__del__`` calls (UI thread only)."""
    if threading.current_thread() is not threading.main_thread():
        return
    while True:
        try:
            item = _pending.get_nowait()
        except queue.Empty:
            break
        kind = item[0]
        if kind == "font":
            _, tk, name = item
            try:
                tk.call("font", "delete", name)
            except Exception:
                pass
        elif kind == "image":
            _, tk, name = item
            try:
                tk.call("image", "delete", name)
            except Exception:
                pass
        elif kind == "var":
            _, tk, name, cmds = item
            _delete_tk_var(tk, name, cmds)


drain_pending_tk_deletes = drain_pending_font_deletes


def _pump() -> None:
    global _pump_root, _pump_after_id
    _pump_after_id = None
    drain_pending_font_deletes()
    root = _pump_root
    if root is None:
        return
    try:
        _pump_after_id = root.after(500, _pump)
    except Exception:
        _pump_root = None
        _pump_after_id = None


def _spawn_worker_loop() -> None:
    while True:
        fn, args, kwargs = _spawn_queue.get()
        try:
            fn(*args, **kwargs)
        except Exception:
            logging.debug("[TkFontGC] UiSpawn task failed", exc_info=True)


def _ensure_spawn_workers() -> None:
    """Eagerly start daemon workers so UI-thread ``spawn()`` never calls ``Thread.start()``."""
    global _spawn_workers_started
    if _spawn_workers_started:
        return
    with _spawn_init_lock:
        if _spawn_workers_started:
            return
        for idx in range(_SPAWN_WORKER_COUNT):
            threading.Thread(
                target=_spawn_worker_loop,
                name=f"UiSpawn_{idx}",
                daemon=True,
            ).start()
        _spawn_workers_started = True
        logging.info("[TkFontGC] UiSpawn pool ready (%d workers)", _SPAWN_WORKER_COUNT)


def spawn(fn: Callable[..., Any], *args, **kwargs) -> None:
    """Run short-lived ``fn`` on a pre-warmed worker so the UI thread avoids ``Thread.start``."""
    _ensure_spawn_workers()
    _spawn_queue.put((fn, args, kwargs))


def spawn_daemon(
    fn: Callable[..., Any],
    *args: Any,
    name: Optional[str] = None,
    **kwargs: Any,
) -> None:
    """
    Start a dedicated daemon thread without calling ``Thread.start()`` on the Tk main thread.

    Why: Long-running or potentially blocking work (e.g. libVLC ``player.stop()`` teardown,
    repeat monitor loop, slow-disk subtitle I/O) must run on its own daemon thread so it never
    starves the shared ``UiSpawn`` workers, while using ``UiSpawn`` as a trampoline keeps
    ``Thread.start()`` off the UI thread.
    """
    def _launch() -> None:
        threading.Thread(
            target=fn,
            args=args,
            kwargs=kwargs,
            name=name,
            daemon=True,
        ).start()

    if threading.current_thread() is threading.main_thread():
        spawn(_launch)
    else:
        _launch()


def _patch_pil_imagetk() -> None:
    global _pil_patched
    if _pil_patched:
        return
    try:
        from PIL import ImageTk as _pil_imagetk
    except Exception:
        return
    try:
        _pil_imagetk.PhotoImage.__del__ = _safe_pil_photo_del  # type: ignore[method-assign]
        _pil_imagetk.BitmapImage.__del__ = _safe_pil_bitmap_del  # type: ignore[method-assign]
        _pil_patched = True
    except Exception:
        logging.debug("[TkFontGC] PIL.ImageTk.__del__ patch failed", exc_info=True)


def install(root=None) -> None:
    """Patch Tk/PIL ``__del__`` destructors and start the UI drain pump + pre-warmed spawn pool."""
    global _installed, _pump_root, _pump_after_id
    if not _installed:
        tkfont.Font.__del__ = _safe_font_del  # type: ignore[method-assign]
        tk_mod.Image.__del__ = _safe_tk_image_del  # type: ignore[method-assign]
        tk_mod.Variable.__del__ = _safe_var_del  # type: ignore[method-assign]
        _patch_pil_imagetk()
        _installed = True
        logging.info(
            "[TkFontGC] Tk/PIL __del__ patched (Font, Image, Variable, ImageTk=%s)",
            _pil_patched,
        )
    elif not _pil_patched:
        _patch_pil_imagetk()

    _ensure_spawn_workers()

    if root is not None:
        if _pump_root is not None and _pump_after_id is not None:
            try:
                _pump_root.after_cancel(_pump_after_id)
            except Exception:
                pass
            _pump_after_id = None
        _pump_root = root
        try:
            _pump_after_id = root.after(500, _pump)
        except Exception:
            _pump_after_id = None
