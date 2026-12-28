"""Legacy middle-button drag/drop for tree and thumbnails (parallel to tkinterdnd2)."""
from __future__ import annotations

import logging
import os
import re
import shutil
import tempfile
import threading
import time
import tkinter as tk

from clipboard_file_list import (
    clear_internal_clipboard_move_flag,
    clipboard_has_pastable_paths,
    get_clipboard_file_paths,
    set_clipboard_file_paths,
)
from gui_elements import (
    get_conflict_rename_path,
    open_conflict_dialog,
    open_file_op_progress_dialog,
)
from hotkeys import DEFAULT_HOTKEYS, format_accelerator_menu
from caption_editor_widget import (
    filter_covered_caption_txt_sources,
    transfer_caption_sidecar,
)
from vtp_constants import IMAGE_FORMATS, VIDEO_FORMATS


_WIN_RESERVED_BASENAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def sanitize_export_filename(name: str | None, *, fallback: str = "file_list.txt") -> str:
    """Return a Windows-safe ``<name>_files.txt`` filename or ``fallback``."""
    cleaned = str(name or "").strip()
    if not cleaned:
        return fallback
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned)
    cleaned = re.sub(r"_+", "_", cleaned).strip(" ._")
    if not cleaned:
        return fallback

    low = cleaned.lower()
    if low.endswith("_files.txt"):
        base = cleaned[:-10].strip(" ._")
    elif low.endswith(".txt"):
        base = cleaned[:-4].strip(" ._")
    else:
        base = cleaned

    if not base or base.upper() in _WIN_RESERVED_BASENAMES:
        return fallback
    return f"{base}_files.txt"


def resolve_export_initial_dir(
    current_directory: str | None,
    exported_paths: list[str],
    *,
    last_export_dir: str | None = None,
    is_virtual_library: bool = False,
) -> str:
    """Choose a sensible starting folder for the native Save As dialog."""
    if (
        not is_virtual_library
        and isinstance(current_directory, str)
        and current_directory
        and not current_directory.startswith("virtual_library://")
        and os.path.isdir(current_directory)
    ):
        return os.path.normpath(current_directory)

    if last_export_dir and os.path.isdir(last_export_dir):
        return os.path.normpath(last_export_dir)

    for path in exported_paths or ():
        parent = os.path.dirname(path)
        if parent and os.path.isdir(parent):
            return os.path.normpath(parent)

    home = os.path.expanduser("~")
    docs = os.path.join(home, "Documents")
    return docs if os.path.isdir(docs) else home


def collect_export_file_paths(
    selected_thumbnails,
    video_files,
    *,
    fallback_paths=None,
    virtual_library_paths=None,
) -> tuple[list[str], str]:
    """Collect deduplicated file paths in deterministic view order.

    Uses ``video_files`` metadata to skip folders without extra ``os.stat()``
    calls on large views, falling back to ``os.path.isdir()`` only when needed.
    """
    view_meta: dict[str, tuple[int, bool, str]] = {}
    for idx, item in enumerate(video_files or ()):
        if not isinstance(item, dict):
            continue
        raw_p = item.get("path")
        if not raw_p:
            continue
        norm_p = os.path.normpath(str(raw_p))
        key = os.path.normcase(norm_p)
        if key not in view_meta:
            view_meta[key] = (idx, bool(item.get("is_folder")), norm_p)

    if virtual_library_paths is not None:
        result = []
        seen = set()
        for raw_p in virtual_library_paths:
            if not raw_p:
                continue
            norm_p = os.path.normpath(str(raw_p))
            key = os.path.normcase(norm_p)
            if key in seen:
                continue
            meta = view_meta.get(key)
            if meta is not None:
                if meta[1]:
                    continue
                norm_p = meta[2]
            elif os.path.isdir(norm_p):
                continue
            seen.add(key)
            result.append(norm_p)
        return result, "virtual_library"

    raw_selected = list(selected_thumbnails or ())
    if raw_selected:
        candidates = []
        for sel_pos, item in enumerate(raw_selected):
            raw_p = item[0] if isinstance(item, (list, tuple)) and item else item
            if not isinstance(raw_p, str) or not raw_p:
                continue
            norm_p = os.path.normpath(raw_p)
            key = os.path.normcase(norm_p)
            meta = view_meta.get(key)
            if meta is not None:
                if meta[1]:
                    continue
                sort_key = (0, meta[0], sel_pos)
                norm_p = meta[2]
            else:
                if os.path.isdir(norm_p):
                    continue
                sort_key = (1, sel_pos, sel_pos)
            candidates.append((sort_key, key, norm_p))

        candidates.sort(key=lambda entry: entry[0])
        result = []
        seen = set()
        for _sort_key, key, norm_p in candidates:
            if key in seen:
                continue
            seen.add(key)
            result.append(norm_p)
        return result, "selected"

    result = []
    seen = set()
    for item in video_files or ():
        if not isinstance(item, dict) or item.get("is_folder"):
            continue
        raw_p = item.get("path")
        if not raw_p:
            continue
        norm_p = os.path.normpath(str(raw_p))
        key = os.path.normcase(norm_p)
        if key in seen:
            continue
        seen.add(key)
        result.append(norm_p)

    if not result and fallback_paths:
        for raw_p in fallback_paths:
            if not raw_p:
                continue
            norm_p = os.path.normpath(str(raw_p))
            key = os.path.normcase(norm_p)
            if key in seen or os.path.isdir(norm_p):
                continue
            seen.add(key)
            result.append(norm_p)

    return result, "all_in_view"


def write_file_list_txt(dest_path: str, paths: list[str]) -> None:
    """Atomically write normalized paths as UTF-8 (no BOM) with ``\\n`` endings."""
    abs_dest = os.path.abspath(dest_path)
    dest_dir = os.path.dirname(abs_dest)
    payload = "\n".join(os.path.normpath(p) for p in paths) + "\n"
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=dest_dir,
            prefix=".vibe_export_",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            fh.write(payload)
        os.replace(tmp_path, abs_dest)
    except Exception:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


class VtpLegacyDragMixin:
    # Ask main UI thread for conflict action from worker threads.
    def _legacy_prompt_conflict_choice(self, dst_path: str) -> tuple[str, bool]:
        done = threading.Event()
        result: dict[str, tuple[str, bool]] = {"value": ("cancel", False)}

        def _ask():
            try:
                result["value"] = open_conflict_dialog(
                    self, os.path.basename(dst_path) or dst_path
                )
            except Exception:
                result["value"] = ("cancel", False)
            finally:
                done.set()

        self.after(0, _ask)
        done.wait()
        return result["value"]

    # Remove destination item before overwrite.
    def _legacy_delete_existing_target(self, dst_path: str) -> bool:
        try:
            if os.path.isdir(dst_path):
                shutil.rmtree(dst_path)
            else:
                os.remove(dst_path)
            return True
        except Exception as e:
            logging.info("Conflict replace failed for %s: %s", dst_path, e)
            return False

    def drag_motion_tree(self, event):
        """Handle dragging motion with improved target detection for tree and thumbnail frames."""
        # Update drag icon position
        if hasattr(self, 'drag_icon') and self.drag_icon:
            self.drag_icon.geometry("+{}+{}".format(event.x_root + 10, event.y_root + 10))

        # Detect the widget under the cursor
        widget = self.winfo_containing(event.x_root, event.y_root)
        widget_details = {
            "widget": widget,
            "type": type(widget),
            "widget_name": str(widget),
        }

        # Debug widget details
        logging.info(f"DEBUG: Widget under cursor details: {widget_details}")

        target_path = None

        if widget == self.tree:
            # Handle dragging over the folder tree
            target_item = self.tree.identify_row(event.y)
            target_column = self.tree.identify_column(event.x)  # Add column detection for accuracy
            logging.info(f"DEBUG: Tree target item: {target_item}, Column: {target_column}")

            if target_item:
                try:
                    # Use a safe approach to extract the path
                    item_values = self.tree.item(target_item, 'values')
                    if item_values and len(item_values) > 0:
                        target_path = item_values[0]
                        logging.info(f"DEBUG: Tree target item resolved to path: {target_path}")
                    else:
                        logging.info(f"WARNING: Tree item '{target_item}' has no 'values' or path is empty.")
                except Exception as e:
                    logging.info(f"ERROR: Failed to retrieve target path for item '{target_item}': {e}")
            else:
                logging.info("DEBUG: Dragging over tree, but no valid item identified.")
        elif hasattr(widget, "is_thumbnail_frame") and widget.is_thumbnail_frame:
            # Handle dragging over the thumbnail view
            target_path = widget.file_path
            if target_path:
                logging.info(f"DEBUG: Dragging over thumbnail frame. Target path: {target_path}")
            else:
                logging.info("WARNING: Dragging over thumbnail frame, but file_path is not set.")
        else:
            logging.info("DEBUG: Dragging over an unsupported widget or area.")

        # Final debug to confirm the resolved target path
        if target_path:
            logging.info(f"DEBUG: Resolved target path: {target_path}")
        else:
            logging.info("DEBUG: No valid target path could be resolved.")

        return target_path  # Return the resolved path for use by other functions


    def on_tree_scrollbar(self, *args):
        """Handle scrolling via the scrollbar."""
        self.tree.yview(*args)  # Pass the arguments to the original `yview` method
        self.refresh_tree_coordinates()
        # logging.info("DEBUG: Tree scrolled via scrollbar.")


    def on_tree_scroll_event(self, event):
        """Handle mouse wheel or other scroll events on the Treeview."""
        # logging.info("DEBUG: Tree scrolled via mouse event.")
        self.refresh_tree_coordinates()


    def refresh_tree_coordinates(self):
        """Refresh the tree's coordinate system using the left frame dimensions."""
        try:
            if not hasattr(self, "tree_style"):
                logging.info("WARNING: tree_style not initialized yet.")
                return

            row_height = self.tree_style.configure('Treeview').get('rowheight', 30)  # fallback default

            y_scroll_fraction_start, y_scroll_fraction_end = self.tree.yview()
            left_frame_height = self.left_frame.winfo_height()

            total_content_height = len(self.tree.get_children()) * row_height
            total_content_height += sum(
                len(self.tree.get_children(item)) * row_height for item in self.tree.get_children()
            )

        except Exception as e:
            logging.info(f"Error refreshing tree coordinates: {e}")


    def highlight_target(self, event):
        """Highlight the potential drop target during dragging."""
        if not hasattr(self, "_highlighted_thumbnail"):
            self._highlighted_thumbnail = None

        # Get the widget under the cursor
        widget = self.winfo_containing(event.x_root, event.y_root)
        logging.info(f"DEBUG: Widget under cursor: {widget}")

        if widget == self.tree:
            # Adjust y-coordinate based on tree's absolute position
            tree_y_start = getattr(self, 'tree_visible_start', self.tree.winfo_rooty())
            adjusted_y = event.y_root - tree_y_start

            logging.info(f"DEBUG: event.y_root={event.y_root}, tree_y_start={tree_y_start}, adjusted_y={adjusted_y}")

            # Identify the tree item under the adjusted y-coordinate
            item = self.tree.identify_row(adjusted_y)
            if item:
                item_text = self.tree.item(item)['text']
                logging.info(f"DEBUG: Tree item identified: {item}, Text: {item_text}")

                if self._legacy_should_preserve_tree_selection():
                    self._legacy_set_tree_hover(item)
                else:
                    self.tree.selection_set(item)
                    self.tree.focus(item)

                # Ensure the resolved target path matches the tree item
                resolved_path = self.get_full_path(item)
                logging.info(f"DEBUG: Resolved target path: {resolved_path}")

                # Highlight mismatch detection
                if not resolved_path.endswith(item_text):
                    logging.info(f"WARNING: Highlighted item and resolved path mismatch!\n"
                          f"Tree item: {item_text}, Resolved path: {resolved_path}")
                else:
                    logging.info(f"DEBUG: Highlighted item matches resolved path.")

            else:
                logging.info("DEBUG: No valid tree item found.")
                if self._legacy_should_preserve_tree_selection():
                    self._legacy_clear_tree_hover()
                else:
                    self.tree.selection_remove(self.tree.selection())

        elif hasattr(widget, "file_path") and widget.is_folder:
            # Thumbnail highlight logic remains unchanged
            if self._highlighted_thumbnail and self._highlighted_thumbnail != widget:
                if self._highlighted_thumbnail.winfo_exists():
                    border_items = self._highlighted_thumbnail.find_withtag("border")
                    if border_items:
                        self._highlighted_thumbnail.itemconfig(border_items[0], outline="black", width=1)
                    logging.info(f"DEBUG: Reset highlight for thumbnail: {self._highlighted_thumbnail.file_path}")
                self._highlighted_thumbnail = None

            border_items = widget.find_withtag("border")
            if border_items:
                widget.itemconfig(border_items[0], outline="blue", width=2)
                self._highlighted_thumbnail = widget
                logging.info(f"DEBUG: Highlighting folder: {widget.file_path}")
        else:
            if self._highlighted_thumbnail:
                border_items = self._highlighted_thumbnail.find_withtag("border")
                if border_items:
                    self._highlighted_thumbnail.itemconfig(border_items[0], outline="black", width=1)
                logging.info(f"DEBUG: Reset highlight for invalid target: {self._highlighted_thumbnail.file_path}")
                self._highlighted_thumbnail = None




    def _legacy_should_preserve_tree_selection(self):
        return (
            self.drag_data.get("source_type") == "tree"
            and len(self.drag_data.get("paths") or []) > 1
        )

    def _legacy_set_tree_hover(self, item):
        """Highlight a drop target without replacing the selected tree folders."""
        if self.drag_data.get("tree_hover_item") == item:
            return
        self._legacy_clear_tree_hover()
        try:
            tags = tuple(self.tree.item(item, "tags") or ())
            self.drag_data["tree_hover_item"] = item
            self.drag_data["tree_hover_tags"] = tags
            if "legacy_dnd_hover" not in tags:
                tags = tags + ("legacy_dnd_hover",)
            self.tree.item(item, tags=tags)
            self.tree.tag_configure(
                "legacy_dnd_hover",
                background="#2a5080",
                foreground="#ffffff"
            )
        except Exception as e:
            logging.info("Error highlighting tree drop target: %s", e)

    def _legacy_clear_tree_hover(self):
        item = self.drag_data.get("tree_hover_item")
        if not item:
            return
        original_tags = tuple(self.drag_data.get("tree_hover_tags") or ())
        try:
            self.tree.item(item, tags=original_tags)
        except Exception:
            pass
        self.drag_data["tree_hover_item"] = None
        self.drag_data["tree_hover_tags"] = ()

    def reset_highlight(self):
        """Reset visual highlights for drag-and-drop targets."""
        self._legacy_clear_tree_hover()
        if self._legacy_should_preserve_tree_selection():
            original_selection = [
                item for item in self.drag_data.get("tree_selection") or ()
                if self.tree.exists(item)
            ]
            if original_selection:
                self.tree.selection_set(*original_selection)
            original_focus = self.drag_data.get("tree_focus")
            if original_focus and self.tree.exists(original_focus):
                self.tree.focus(original_focus)
        else:
            # Reset tree selection
            self.tree.selection_remove(self.tree.selection())

        # Reset thumbnail highlights
        for canvas in getattr(self, "thumbnail_canvases", []):  # Assume you have a list of canvases
            border_items = canvas.find_withtag("border")
            if border_items:
                canvas.itemconfig(border_items[0], outline="black", width=1)  # Default border style



    def end_drag(self, event):
        """Complete the drag-and-drop operation."""
        # Destroy drag icon if it exists
        if hasattr(self, "drag_icon") and self.drag_icon.winfo_exists():
            self.drag_icon.destroy()
            del self.drag_icon

        # Reset all highlights in tree and thumbnail views
        self.reset_highlight()
        
         # Unbind Motion event to stop further highlighting
        self.unbind("<Motion>")

        # Ensure any other cleanup logic for dragging is executed
        logging.info("Drag operation finalized.")


    def drop_item(self, event, copy_mode=False):
        """Handle dropping items with delay after suspending the directory watcher."""
        logging.info("Drop event triggered.")

        # Resolve target path
        target_path = self.get_drop_target(event)
        if not target_path:
            logging.info("Error: Could not resolve target path.")
            return
        
             # Log resolved target for debugging
        logging.info(f"DEBUG: Final resolved drop target path: {target_path}")
        if target_path != self.drag_data.get("highlighted_item"):
            logging.info(f"WARNING: Highlighted item and drop target path mismatch!")
            
        # Validate the target path
        if not self.validate_drop_target(target_path):
            return

        # Suspend the watcher
        self.suspend_directory_watcher()

        # Run file operations in a separate thread
        def process_drop():
            moved_items = []  # Track moved items for refreshing views
            operation = "copy" if copy_mode else "move"
            source_type = self.drag_data.get("source_type")

            if source_type == "tree":
                tree_sources = self._legacy_drag_source_paths()
                if len(tree_sources) > 1:
                    logging.debug("DND: multi-tree drag (%d items)", len(tree_sources))
                    self.handle_multiple_tree_drag(target_path, copy_mode, moved_items)
                else:
                    logging.debug("DND: single-tree drag")
                    self.handle_single_drag(target_path, copy_mode, moved_items)
            elif self.selected_thumbnails:
                # Multiple items drag (Thumbnail-specific)
                logging.debug("DND: multi-item drag")
                self.handle_multiple_drag(target_path, copy_mode, moved_items)
            else:
                logging.debug("DND: single-item drag")
                self.handle_single_drag(target_path, copy_mode, moved_items)

            # Finalize drop on the main thread
            def finalize():
                self.finalize_drop(target_path, moved_items, copy_mode=copy_mode)
                self.resume_directory_watcher(restart=True)

            self.after(0, finalize)

        # Spawn the worker thread
        threading.Thread(target=process_drop, daemon=True).start()

        # Ensure the drag icon is cleaned up
        if hasattr(self, 'drag_icon') and self.drag_icon.winfo_exists():
            try:
                self.drag_icon.destroy()
                del self.drag_icon
            except Exception as e:
                logging.info(f"Error destroying drag icon: {e}")
    
    def get_drop_target(self, event):
        """Identify the widget under the cursor and resolve its target path."""
        widget = self.winfo_containing(event.x_root, event.y_root)
        logging.info(f"DEBUG: Widget under cursor details: {widget}")

        if widget == self.tree:
            tree_y_start = getattr(self, 'tree_visible_start', self.tree.winfo_rooty())
            adjusted_y = event.y_root - tree_y_start

            target_item = self.tree.identify_row(adjusted_y)
            if target_item:
                item_text = self.tree.item(target_item)['text']
                path = self.get_full_path(target_item)
                logging.info(f"DEBUG: Tree item: {item_text}, Resolved path: {path}")
                if path.endswith(item_text):
                    logging.info(f"DEBUG: Resolved target path matches tree item text: {item_text}")
                    return path
                else:
                    logging.info(f"WARNING: Mismatch between tree item and resolved path!")
                    return None
            else:
                logging.info("Error: No valid tree item found under cursor.")
                return None

        if hasattr(widget, "file_path") and widget.is_folder:
            path = widget.file_path
            logging.info(f"DEBUG: Thumbnail resolved target path: {path}")
            return path

        logging.info("Error: Unsupported drop target.")
        return None


    def validate_drop_target(self, target_path):
        """Validate that the drop target is a valid directory."""
        if not target_path:
            logging.info("Error: Drop target path is None.")
            return False
        if not os.path.exists(target_path):
            logging.info(f"Error: Drop target path does not exist: {target_path}")
            return False
        if not os.path.isdir(target_path):
            logging.info(f"Error: Drop target is not a directory: {target_path}")
            return False
        logging.info(f"Validated drop target path: {target_path}")
        return True

    def _legacy_drag_source_paths(self):
        """Return the source paths captured when the legacy drag started."""
        raw_paths = list(self.drag_data.get("paths") or [])
        if not raw_paths:
            stored_path = self.drag_data.get("path")
            if stored_path:
                if os.path.exists(stored_path):
                    raw_paths = [stored_path]
                else:
                    resolved = self.find_path_by_hash(stored_path)
                    if resolved:
                        raw_paths = [resolved]

        paths = []
        seen = set()
        for path in raw_paths:
            if not path:
                continue
            path = os.path.normpath(path)
            key = os.path.normcase(path)
            if key in seen or not os.path.exists(path):
                continue
            seen.add(key)
            paths.append(path)
        return paths

    def _legacy_drop_would_nest_folder_inside_itself(self, source_path, target_path):
        if not os.path.isdir(source_path):
            return False
        try:
            src_abs = os.path.normcase(os.path.abspath(source_path))
            target_abs = os.path.normcase(os.path.abspath(target_path))
            common = os.path.commonpath([src_abs, target_abs])
        except ValueError:
            return False
        return common == src_abs and target_abs != src_abs


    def handle_single_drag(self, target_path, copy_mode, moved_items):
        """Handle dragging a single folder from the tree view."""
        logging.info("**************HANDLE SINGLE DRAG!!!")

        sources = self._legacy_drag_source_paths()
        source_path = sources[0] if sources else None
        if not source_path:
            logging.info("Error: No source path provided for the drag operation.")
            return

        # Ensure source_path and target_path are not the same
        if target_path == source_path:
            logging.info("Error: Cannot drop onto the same path.")
            return
        if self._legacy_drop_would_nest_folder_inside_itself(source_path, target_path):
            logging.info("Error: Cannot drop a folder inside itself: %s -> %s", source_path, target_path)
            return

        try:
            # Construct the new path
            new_path = os.path.join(target_path, os.path.basename(source_path))
            if os.path.exists(new_path):
                action, _apply_all = self._legacy_prompt_conflict_choice(new_path)
                if action == "cancel" or action == "skip":
                    return
                if action == "rename":
                    new_path = get_conflict_rename_path(new_path)
                elif action == "replace" and not self._legacy_delete_existing_target(new_path):
                    return

            # Perform the move or copy
            self.perform_move_or_copy(source_path, new_path, copy_mode, moved_items)
            self.move_cache(source_path, new_path)

            # Update the database with the new path
            self.database.update_folder_path(source_path, new_path)
            sync_dir_cache = getattr(self, "_sync_directory_parent_cache_status", None)
            if callable(sync_dir_cache):
                sync_dir_cache(source_path, new_path, not copy_mode)

            # Refresh folder icons
            self.refresh_folder_icon(os.path.dirname(source_path))
            self.refresh_folder_icons_subtree(source_path)
            self.refresh_folder_icons_subtree(new_path)
        except Exception as e:
            logging.info(f"Error during move/copy: {e}")

    def handle_multiple_tree_drag(self, target_path, copy_mode, moved_items):
        """Handle dragging multiple selected folders from the tree view."""
        logging.info("**************HANDLE MULTIPLE TREE DRAG!!!")
        sources = self._legacy_drag_source_paths()
        if not sources:
            logging.info("Error: No source paths provided for the tree drag operation.")
            return

        replace_all = False
        rename_all = False
        skip_all = False
        target_norm = os.path.normcase(os.path.normpath(target_path))

        for source_path in sources:
            source_norm = os.path.normcase(os.path.normpath(source_path))
            if target_norm == source_norm:
                logging.info("Error: Cannot drop %s onto itself.", source_path)
                continue
            if self._legacy_drop_would_nest_folder_inside_itself(source_path, target_path):
                logging.info("Error: Cannot drop a folder inside itself: %s -> %s", source_path, target_path)
                continue

            try:
                new_path = os.path.join(target_path, os.path.basename(source_path))

                if os.path.exists(new_path):
                    if skip_all:
                        continue
                    conflict_action = "replace" if replace_all else "rename" if rename_all else None
                    if conflict_action is None:
                        action, apply_all = self._legacy_prompt_conflict_choice(new_path)
                        if action == "cancel":
                            break
                        if action == "skip":
                            if apply_all:
                                skip_all = True
                            continue
                        conflict_action = action
                        if action == "replace" and apply_all:
                            replace_all = True
                        elif action == "rename" and apply_all:
                            rename_all = True
                    if conflict_action == "rename":
                        new_path = get_conflict_rename_path(new_path)
                    elif conflict_action == "replace" and not self._legacy_delete_existing_target(new_path):
                        continue

                is_dir = os.path.isdir(source_path)
                self.perform_move_or_copy(source_path, new_path, copy_mode, moved_items)
                if not os.path.exists(new_path):
                    continue

                if is_dir:
                    self.move_cache(source_path, new_path)
                    if copy_mode:
                        sync_db = getattr(self, "_sync_db_after_copy_move", None)
                        if callable(sync_db):
                            sync_db(source_path, new_path, True, False)
                    else:
                        self.database.update_folder_path(source_path, new_path)
                    sync_dir_cache = getattr(self, "_sync_directory_parent_cache_status", None)
                    if callable(sync_dir_cache):
                        sync_dir_cache(source_path, new_path, not copy_mode)
                    self.refresh_folder_icons_subtree(source_path)
                    self.refresh_folder_icons_subtree(new_path)

            except Exception as e:
                logging.info(f"Error during move/copy of {source_path}: {e}")


    def handle_multiple_drag(self, target_path, copy_mode, moved_items):
        """Handle dragging multiple items from the thumbnail view."""
        logging.info("**************HANDLE MULTIPLE DRAG!!!")
        replace_all = False
        rename_all = False
        skip_all = False

        for file_path, _, _ in self.selected_thumbnails:
            if target_path == file_path:
                logging.info(f"Error: Cannot drop {file_path} onto itself.")
                continue

            try:
                new_path = os.path.join(target_path, os.path.basename(file_path))

                if os.path.exists(new_path):
                    if skip_all:
                        continue
                    conflict_action = "replace" if replace_all else "rename" if rename_all else None
                    if conflict_action is None:
                        action, apply_all = self._legacy_prompt_conflict_choice(new_path)
                        if action == "cancel":
                            break
                        if action == "skip":
                            if apply_all:
                                skip_all = True
                            continue
                        conflict_action = action
                        if action == "replace" and apply_all:
                            replace_all = True
                        elif action == "rename" and apply_all:
                            rename_all = True
                    if conflict_action == "rename":
                        new_path = get_conflict_rename_path(new_path)
                    elif conflict_action == "replace" and not self._legacy_delete_existing_target(new_path):
                        continue

                # No conflict; perform the move/copy
                is_dir = os.path.isdir(file_path)
                self.database.update_folder_path(file_path, new_path)
                self.perform_move_or_copy(file_path, new_path, copy_mode, moved_items)

                if is_dir:
                    self.move_cache(file_path, new_path)
                    sync_dir_cache = getattr(self, "_sync_directory_parent_cache_status", None)
                    if callable(sync_dir_cache):
                        sync_dir_cache(file_path, new_path, not copy_mode)
                    self.refresh_folder_icons_subtree(file_path)
                    self.refresh_folder_icons_subtree(new_path)
                elif os.path.exists(new_path):
                    marker = getattr(self, "_mark_media_destination_folder_cached", None)
                    if callable(marker):
                        marker(file_path, new_path, not copy_mode)
                    reset_source = getattr(self, "_reset_media_source_folder_if_empty", None)
                    if callable(reset_source):
                        reset_source(file_path, not copy_mode)

            except Exception as e:
                logging.info(f"Error during move/copy of {file_path}: {e}")



    def perform_move_or_copy(self, source_path, new_path, copy_mode, moved_items):
        """Perform the actual move or copy operation."""
        if not os.path.exists(source_path):
            logging.info(f"Error: Source path does not exist: {source_path}")
            return

        try:
            if os.path.exists(new_path):
                logging.info(f"Conflict detected: {new_path} already exists. Skipping.")
                return  # Skip the operation for conflicting files

            if copy_mode:
                if os.path.isfile(source_path):
                    shutil.copy(source_path, new_path)
                else:
                    shutil.copytree(source_path, new_path)
                logging.info(f"Copied {source_path} to {new_path}")
                # Record copies too so finalize_drop refreshes the view / rebuilds the
                # target folder's wide preview instead of bailing out (it used to only
                # track moves, so a copy onto a folder left a stale filmstrip).
                moved_items.append(source_path)
            else:
                shutil.move(source_path, new_path)
                logging.info(f"Moved {source_path} to {new_path}")
                for i, (path, label, index) in enumerate(self.selected_thumbnails):
                    if path == source_path:
                        self.selected_thumbnails[i] = (new_path, label, index)
                moved_items.append(source_path)

            # Caption sidecars (.txt) — follow image/video when enabled
            if (
                bool(getattr(self, "copy_move_with_captions", True))
                and os.path.isfile(new_path)
                and (
                    source_path.lower().endswith(IMAGE_FORMATS)
                    or source_path.lower().endswith(VIDEO_FORMATS)
                )
            ):
                try:
                    transfer_caption_sidecar(
                        source_path, new_path, is_move=(not copy_mode)
                    )
                except Exception:
                    logging.debug(
                        "[Caption] sidecar transfer failed for %s",
                        source_path,
                        exc_info=True,
                    )
        except PermissionError as e:
            logging.info(f"Permission error for {source_path}: {e}")
        except Exception as e:
            logging.info(f"Error performing move/copy from {source_path} to {new_path}: {e}")



    def move_cache(self, source_path, new_path):
        """Move the cache directory for the corresponding folder."""
        def calculate_cache_path(file_path):
            relative_path = os.path.abspath(file_path).replace(":", "")
            return os.path.join(self.thumbnail_cache_path, relative_path)

        cache_path = calculate_cache_path(source_path)
        new_cache_path = calculate_cache_path(new_path)

        if os.path.exists(cache_path):
            try:
                shutil.move(cache_path, new_cache_path)
                logging.info(f"Moved cache from {cache_path} to {new_cache_path}")
            except Exception as e:
                logging.info(f"Error moving cache directory: {e}")
        else:
            logging.info(f"DEBUG: Cache directory not found: {cache_path}")

    def finalize_drop(self, target_path, moved_items, copy_mode=False):
        """Perform final updates after dropping items."""
        logging.info(f"Finalizing drop to target path: {target_path}")

        # Debug: List transferred items
        if moved_items:
            logging.info(f"Transferred items: {moved_items}")
        else:
            logging.info("No items transferred. Skipping cleanup.")
            return  # Exit early if nothing was moved or copied

        # Cleanup stale references in selected thumbnails
        logging.info(f"Selected thumbnails before cleanup: {len(self.selected_thumbnails)}")
        self.selected_thumbnails = [
            (thumb_path, thumb_name, thumb_label)
            for thumb_path, thumb_name, thumb_label in self.selected_thumbnails
            if os.path.exists(thumb_path)
        ]
        logging.info(f"Selected thumbnails after cleanup: {len(self.selected_thumbnails)}")

        refresh_path = self.current_directory
        if refresh_path and not os.path.exists(refresh_path):
            refresh_path = self._legacy_remap_moved_current_directory(
                refresh_path,
                target_path,
                moved_items
            )
            self.current_directory = refresh_path

        # Move relocates the source tree node; a copy must leave the source in place.
        if not copy_mode:
            for moved_item in moved_items:
                self.update_tree_view(moved_item, target_path)
                self.refresh_folder_icon(os.path.dirname(moved_item))
        self.refresh_folder_icon(target_path)

        # The target folder gained media, so its (and ancestors') wide filmstrip must
        # rebuild — otherwise the cached strip stays as if nothing was added.
        if hasattr(self, "_invalidate_folder_preview_caches"):
            try:
                self._invalidate_folder_preview_caches(target_path)
            except Exception:
                logging.debug(
                    "[Drop] folder preview invalidate failed for %s", target_path, exc_info=True
                )

        # Refresh views
        if refresh_path and os.path.isdir(refresh_path):
            self.display_thumbnails(refresh_path, force_refresh=True, preserve_scroll=True)
            logging.info(f"Thumbnails refreshed for current directory: {refresh_path}")
        else:
            logging.info("Skipping thumbnail refresh; directory no longer exists: %s", refresh_path)

        # Restart the directory watcher for the current directory only if it exists
        if refresh_path and os.path.exists(refresh_path):
            try:
                logging.info(f"Restarting directory watcher for {refresh_path}")
                self.start_directory_watcher(refresh_path)
            except Exception as e:
                logging.info(f"Error restarting directory watcher: {e}")
        else:
            logging.info(f"WARNING: Cannot restart watcher, current directory does not exist: {refresh_path}")

        # Update the status bar
        folder_count, file_count, total_size = self.status_bar.count_folders_and_files(refresh_path)
        selected_count, selected_size = self.status_bar.count_selected_files_and_size(self.selected_thumbnails)
        self.status_bar.update_status(folder_count, file_count, total_size, selected_count, selected_size)

    def _legacy_remap_moved_current_directory(self, current_path, target_path, moved_items):
        """Map an opened moved folder from its old location to the new drop destination."""
        current_abs = os.path.abspath(current_path)
        for moved_item in moved_items:
            try:
                moved_abs = os.path.abspath(moved_item)
                common = os.path.commonpath([current_abs, moved_abs])
            except ValueError:
                continue
            if common != moved_abs:
                continue

            suffix = os.path.relpath(current_abs, moved_abs)
            new_root = os.path.join(target_path, os.path.basename(moved_item))
            new_path = new_root if suffix == "." else os.path.join(new_root, suffix)
            if os.path.isdir(new_path):
                return new_path

        if target_path and os.path.isdir(target_path):
            return target_path
        return current_path

    def paths_for_clipboard_from_thumb_context(self, primary_path: str) -> list:
        """Use multi-selection when the right-clicked item is part of it; otherwise the single path."""
        primary = os.path.normpath(primary_path)
        raw = list(getattr(self, "selected_thumbnails", []) or [])
        paths = []
        for item in raw:
            p = item[0] if isinstance(item, tuple) and item else item
            if p:
                paths.append(os.path.normpath(p))
        primary_key = os.path.normcase(primary)
        if len(paths) > 1 and any(os.path.normcase(p) == primary_key for p in paths):
            return paths
        return [primary]

    def paths_for_tree_context(self, primary_path: str | None = None) -> list:
        """Use multi-selection when the right-clicked tree item is selected."""
        primary = os.path.normpath(primary_path) if primary_path else None
        selected_paths = []
        seen = set()
        try:
            selected_items = list(self.tree.selection() or ())
        except Exception:
            selected_items = []

        for item_id in selected_items:
            try:
                path = self.get_file_path_from_item_id(item_id)
            except Exception:
                path = None
            if not path:
                continue
            path = os.path.normpath(path)
            key = os.path.normcase(path)
            if key in seen or not os.path.exists(path):
                continue
            seen.add(key)
            selected_paths.append(path)

        if primary:
            primary_key = os.path.normcase(primary)
            selected_keys = {os.path.normcase(p) for p in selected_paths}
            if len(selected_paths) > 1 and primary_key in selected_keys:
                return selected_paths
            if os.path.exists(primary):
                return [primary]
            return []

        return selected_paths

    def paths_for_file_action_context(self, primary_path: str, event=None) -> list:
        """Resolve Copy/Cut/Delete targets for either thumbnail or tree context menus."""
        if not primary_path:
            return []

        widget = getattr(event, "widget", None) if event is not None else None
        prefer_thumbnail_selection = bool(
            widget is not None
            and widget is not getattr(self, "tree", None)
            and getattr(widget, "file_path", None)
        )

        def _existing_unique(paths):
            unique = []
            seen = set()
            for path in paths:
                if not path:
                    continue
                path = os.path.normpath(path)
                key = os.path.normcase(path)
                if key in seen or not os.path.exists(path):
                    continue
                seen.add(key)
                unique.append(path)
            return unique

        thumb_paths = _existing_unique(
            self.paths_for_clipboard_from_thumb_context(primary_path)
        )
        tree_paths = _existing_unique(self.paths_for_tree_context(primary_path))

        if prefer_thumbnail_selection and len(thumb_paths) > 1:
            return thumb_paths
        if len(tree_paths) > 1:
            return tree_paths
        if len(thumb_paths) > 1:
            return thumb_paths
        if tree_paths:
            return tree_paths
        return thumb_paths

    def _clipboard_status_flash(self, message: str, clear_after_ms: int = 4000) -> None:
        """Brief sky-blue status line (same strip as autotag / scan messages)."""
        try:
            self.status_bar.set_action_message(message)
            self.after(clear_after_ms, self.status_bar.clear_action_message)
        except Exception:
            pass

    def copy_thumb_paths_to_clipboard(self, primary_path: str, *, cut: bool = False) -> None:
        paths = self.paths_for_clipboard_from_thumb_context(primary_path)
        paths = [p for p in paths if os.path.exists(p)]
        if not paths:
            return
        if set_clipboard_file_paths(paths, cut=cut):
            verb = "Cut" if cut else "Copied"
            logging.info("[clipboard] %s %d path(s) from thumbnail view", verb, len(paths))
            n = len(paths)
            if n == 1:
                self._clipboard_status_flash(
                    f"{verb} to clipboard: {os.path.basename(paths[0])}"
                )
            else:
                self._clipboard_status_flash(f"{verb} to clipboard ({n} items).")

    def copy_full_file_path_as_text(self, primary_path: str, *, from_tree: bool = False) -> None:
        """Copy absolute path(s) as plain text (scripts, ComfyUI, chat, etc.)."""
        if from_tree:
            paths = self.paths_for_file_action_context(primary_path)
        else:
            paths = self.paths_for_clipboard_from_thumb_context(primary_path)
        paths = [os.path.normpath(p) for p in paths if p]
        if not paths:
            return
        text = "\n".join(paths) if len(paths) > 1 else paths[0]
        try:
            self.clipboard_clear()
            self.clipboard_append(text)
            self.update_idletasks()
            logging.info("[clipboard] Copied full path text (%d)", len(paths))
            if len(paths) == 1:
                self._clipboard_status_flash(f"Copied path: {paths[0]}")
            else:
                self._clipboard_status_flash(f"Copied {len(paths)} paths as text.")
        except Exception as e:
            logging.warning("[clipboard] Copy full path as text failed: %s", e)

    def copy_tree_folder_path_to_clipboard(self, folder_path: str, *, cut: bool = False) -> None:
        paths = self.paths_for_file_action_context(folder_path)
        if not paths:
            return
        if set_clipboard_file_paths(paths, cut=cut):
            verb = "Cut" if cut else "Copied"
            logging.info("[clipboard] %s %d path(s) from tree context", verb, len(paths))
            if len(paths) == 1:
                self._clipboard_status_flash(
                    f"{verb} to clipboard: {os.path.basename(paths[0])}"
                )
            else:
                self._clipboard_status_flash(f"{verb} to clipboard ({len(paths)} items).")

    def add_clipboard_paste_cascade(self, menu: tk.Menu, dest_dir: str | None) -> None:
        """Append a Paste submenu (Copy here / Move here) to a context menu."""
        paste_sub = tk.Menu(menu, tearoff=0)
        can_paste = bool(
            clipboard_has_pastable_paths() and dest_dir and os.path.isdir(dest_dir)
        )
        hk = getattr(self, "hotkeys_map", None) or DEFAULT_HOTKEYS
        acc_paste = format_accelerator_menu(hk.get("files_clipboard_paste_copy", ""))
        acc_move = format_accelerator_menu(hk.get("files_clipboard_paste_move", ""))
        paste_here: dict = {
            "label": "Copy here",
            "command": lambda d=dest_dir: self.paste_clipboard_into_folder(d, True),
            "state": tk.NORMAL if can_paste else tk.DISABLED,
        }
        if acc_paste:
            paste_here["accelerator"] = acc_paste
        paste_sub.add_command(**paste_here)
        move_here: dict = {
            "label": "Move here",
            "command": lambda d=dest_dir: self.paste_clipboard_into_folder(d, False),
            "state": tk.NORMAL if can_paste else tk.DISABLED,
        }
        if acc_move:
            move_here["accelerator"] = acc_move
        paste_sub.add_command(**move_here)
        menu.add_cascade(
            label="Paste",
            menu=paste_sub,
            state=tk.NORMAL if can_paste else tk.DISABLED,
        )

    def _paste_move_would_nest_folder_inside_itself(self, source_path: str, dest_dir: str) -> bool:
        if not os.path.isdir(source_path):
            return False
        try:
            src_abs = os.path.normcase(os.path.abspath(source_path))
            dst_abs = os.path.normcase(os.path.abspath(dest_dir))
            common = os.path.commonpath([src_abs, dst_abs])
        except ValueError:
            return False
        return common == src_abs and dst_abs != src_abs

    def _finalize_paste_operations(
        self, dest_dir: str, moved_sources: list, copy_mode: bool = True
    ) -> None:
        """Refresh tree, grid, and watcher after clipboard paste (copy or move)."""
        for src in moved_sources:
            self.update_tree_view(src, dest_dir)
            self.refresh_folder_icon(os.path.dirname(src))
        self.refresh_folder_icon(dest_dir)
        target_node = self.find_node_by_path(dest_dir)
        if target_node:
            self.process_directory(target_node, dest_dir)
        if getattr(self, "selected_thumbnails", None):
            self.selected_thumbnails = [
                (thumb_path, thumb_name, thumb_label)
                for thumb_path, thumb_name, thumb_label in self.selected_thumbnails
                if os.path.exists(thumb_path)
            ]
        # The destination folder (and its ancestors) gained media, so their wide
        # filmstrips/preview icons must rebuild to include the pasted files.
        if hasattr(self, "_invalidate_folder_preview_caches"):
            try:
                self._invalidate_folder_preview_caches(dest_dir)
            except Exception:
                logging.debug(
                    "[Paste] folder preview invalidate failed for %s", dest_dir, exc_info=True
                )
        if self.current_directory:
            self.display_thumbnails(self.current_directory, force_refresh=True, preserve_scroll=True)
        if self.current_directory and os.path.exists(self.current_directory):
            try:
                self.start_directory_watcher(self.current_directory)
            except Exception as e:
                logging.info(f"Error restarting directory watcher after paste: {e}")
        folder_count, file_count, total_size = self.status_bar.count_folders_and_files(self.current_directory)
        selected_count, selected_size = self.status_bar.count_selected_files_and_size(self.selected_thumbnails)
        self.status_bar.update_status(folder_count, file_count, total_size, selected_count, selected_size)
        if copy_mode:
            self._clipboard_status_flash("Pasted into folder (copy).")
        else:
            self._clipboard_status_flash("Pasted into folder (move).")

    def paste_clipboard_into_folder(self, dest_dir: str, copy_mode: bool = True) -> None:
        """Paste paths from the system (or in-app) file clipboard into dest_dir.

        Runs the actual work on the Tk main thread (via ``after``), not a worker
        ``threading.Thread``. Paste uses ``_legacy_prompt_conflict_choice`` → modal
        ``wait_window()``; scheduling that from a background thread while blocking
        on ``Event.wait()`` deadlocks the UI on Windows.
        """
        clear_internal_clipboard_move_flag()
        sources = get_clipboard_file_paths()
        if not sources:
            logging.info("[clipboard] Paste: no paths on clipboard")
            return
        dest_dir = os.path.normpath(dest_dir)
        if not dest_dir or not os.path.isdir(dest_dir):
            logging.info("[clipboard] Paste: invalid destination %s", dest_dir)
            return

        with_captions = bool(getattr(self, "copy_move_with_captions", True))
        sources = filter_covered_caption_txt_sources(
            list(sources), with_captions=with_captions
        )
        if not sources:
            logging.info("[clipboard] Paste: nothing left after caption filter")
            return

        def process_paste_main():
            self.suspend_directory_watcher()

            moved_sources: list = []
            replace_all = False
            rename_all = False
            skip_all = False
            action_label = "Copying" if copy_mode else "Moving"
            progress = None
            show_progress = len(sources) >= 2 or any(os.path.isdir(p) for p in sources if p)
            if show_progress:
                try:
                    progress = open_file_op_progress_dialog(
                        self,
                        title="Paste" if copy_mode else "Move",
                        total=len(sources),
                        action_label=action_label,
                    )
                    self._dnd_progress_dialog = progress
                except Exception:
                    logging.debug("[clipboard] progress dialog open failed", exc_info=True)
                    progress = None

            try:
                for idx, file_path in enumerate(sources, start=1):
                    if progress is not None and progress.cancelled:
                        logging.info("[clipboard] Paste canceled by user")
                        break
                    if progress is not None:
                        progress.set_progress(
                            idx,
                            len(sources),
                            detail=os.path.basename(file_path) or file_path,
                        )
                        try:
                            self.update_idletasks()
                        except Exception:
                            pass

                    if not os.path.exists(file_path):
                        continue
                    if os.path.normcase(dest_dir) == os.path.normcase(file_path):
                        continue
                    if not copy_mode and self._paste_move_would_nest_folder_inside_itself(file_path, dest_dir):
                        logging.info("[clipboard] Skip move into self: %s -> %s", file_path, dest_dir)
                        continue

                    new_path = os.path.join(dest_dir, os.path.basename(file_path))

                    try:
                        if os.path.exists(new_path):
                            if skip_all:
                                continue
                            conflict_action = "replace" if replace_all else "rename" if rename_all else None
                            if conflict_action is None:
                                # Paste runs on the UI thread — call the modal dialog
                                # directly (never Event.wait + after, that deadlocks).
                                parent = self
                                if progress is not None:
                                    try:
                                        if progress.winfo_exists():
                                            parent = progress
                                            progress.grab_release()
                                    except Exception:
                                        pass
                                try:
                                    action, apply_all = open_conflict_dialog(
                                        parent,
                                        os.path.basename(new_path) or new_path,
                                    )
                                finally:
                                    if progress is not None:
                                        try:
                                            if progress.winfo_exists():
                                                progress.grab_set()
                                                progress.lift()
                                        except Exception:
                                            pass
                                if action == "cancel":
                                    break
                                if action == "skip":
                                    if apply_all:
                                        skip_all = True
                                    continue
                                conflict_action = action
                                if action == "replace" and apply_all:
                                    replace_all = True
                                elif action == "rename" and apply_all:
                                    rename_all = True
                            if conflict_action == "rename":
                                new_path = get_conflict_rename_path(new_path)
                            elif conflict_action == "replace" and not self._legacy_delete_existing_target(new_path):
                                continue

                        is_dir = os.path.isdir(file_path)
                        if not copy_mode:
                            self.database.update_folder_path(file_path, new_path)
                        self.perform_move_or_copy(file_path, new_path, copy_mode, moved_sources)
                        if is_dir:
                            self.move_cache(file_path, new_path)
                            sync_dir_cache = getattr(self, "_sync_directory_parent_cache_status", None)
                            if callable(sync_dir_cache):
                                sync_dir_cache(file_path, new_path, not copy_mode)
                            self.refresh_folder_icons_subtree(file_path)
                            self.refresh_folder_icons_subtree(new_path)
                        elif os.path.exists(new_path):
                            marker = getattr(self, "_mark_media_destination_folder_cached", None)
                            if callable(marker):
                                marker(file_path, new_path, not copy_mode)
                            reset_source = getattr(self, "_reset_media_source_folder_if_empty", None)
                            if callable(reset_source):
                                reset_source(file_path, not copy_mode)
                    except Exception as e:
                        logging.info("Paste error for %s: %s", file_path, e)

                self._finalize_paste_operations(
                    dest_dir, [] if copy_mode else moved_sources, copy_mode
                )
            finally:
                self._dnd_progress_dialog = None
                if progress is not None:
                    try:
                        progress.close()
                    except Exception:
                        pass
                self.resume_directory_watcher(restart=True)

        self.after(1, process_paste_main)

    def in_thumbnail_area(self, event):
        """Check if the drop is in the thumbnail view."""
        x, y = event.x_root, event.y_root
        canvas_bbox = self.canvas.bbox(self.scrollable_frame)
        return canvas_bbox and canvas_bbox[0] <= x <= canvas_bbox[2] and canvas_bbox[1] <= y <= canvas_bbox[3]

    def start_drag(self, event, source_type):
        """Start dragging an item from tree or thumbnails."""
        self.drag_data["source_type"] = source_type
        self.drag_data["paths"] = []
        self.drag_data["tree_hover_item"] = None
        self.drag_data["tree_hover_tags"] = ()
        if source_type == "tree":
            try:
                self.drag_data["tree_selection"] = tuple(self.tree.selection() or ())
                self.drag_data["tree_focus"] = self.tree.focus()
            except Exception:
                self.drag_data["tree_selection"] = ()
                self.drag_data["tree_focus"] = None
            # Handle dragging a folder from the tree
            item = self.tree.identify_row(event.y)
            if item:
                values = self.tree.item(item, 'values')
                if values:
                    path = values[0]  # Absolute path
                    path_hash = values[1] if len(values) > 1 else None  # Path hash
                    self.drag_data["item_id"] = item
                    self.drag_data["path"] = path_hash  # Use hash for dragging
                    try:
                        drag_paths = self.paths_for_tree_context(path)
                    except Exception:
                        drag_paths = [path]
                    self.drag_data["paths"] = [
                        p for p in drag_paths
                        if p and os.path.exists(p)
                    ]
                    logging.info(
                        "Dragging folder(s): count=%d hash=%s",
                        len(self.drag_data["paths"]) or 1,
                        path_hash
                    )
                else:
                    logging.info("Warning: Tree item has no 'values'.")
        elif source_type == "thumbnail":
            # Handle dragging a file from the thumbnails
            canvas = event.widget
            if hasattr(canvas, "file_path"):
                file_path = canvas.file_path
                self.drag_data["item_id"] = None  # Thumbnails don't have tree nodes
                self.drag_data["path"] = file_path
                self.drag_data["paths"] = [file_path]
                logging.info(f"Dragging file: {file_path}")
            else:
                logging.info("Error: No file_path associated with this thumbnail.")
                return  # Abort dragging if no file_path is found
        # Bind motion events to highlight potential drop targets
        self.bind("<Motion>", self.highlight_target)
        # Create drag icon for visual feedback
        self.create_drag_icon(event)
        if source_type == "tree":
            return "break"



    def find_path_by_hash(self, path_hash):
        """Resolve a path hash back to its original path."""
        for item in self.tree.get_children(''):  # Iterate through top-level nodes
            resolved_path = self._find_path_by_hash_recursive(item, path_hash)
            if resolved_path:
                return resolved_path
        logging.info(f"Error: Path not found for hash: {path_hash}")
        return None

    def _find_path_by_hash_recursive(self, parent_item, path_hash):
        """Recursive helper to locate the path hash."""
        # Check current item's values
        values = self.tree.item(parent_item, 'values')
        if values and len(values) > 1 and values[1] == path_hash:  # Check the hash in values
            return values[0]  # Return the full path

        # Recursively check children
        for child_item in self.tree.get_children(parent_item):
            resolved_path = self._find_path_by_hash_recursive(child_item, path_hash)
            if resolved_path:
                return resolved_path

        return None  # Path not found in this subtree


    def create_drag_icon(self, event):
        """Create a visual drag icon for both tree and thumbnail items."""
        # Get the source path from drag data
        source_path = self.drag_data.get("path")
        if not source_path:
            logging.info("DEBUG: No source path available for drag icon.")
            return

        # Create a drag icon (Toplevel window)
        self.drag_icon = tk.Toplevel(self)
        self.drag_icon.overrideredirect(True)
        self.drag_icon.geometry("+{}+{}".format(event.x_root + 10, event.y_root + 10))
        self.drag_icon.attributes("-topmost", True)

        # Add visual content to the drag icon
        if self.drag_data.get("source_type") == "tree":
            # For tree items, display the folder name
            item = self.drag_data.get("item_id")
            label_text = self.tree.item(item)['text'] if item else "Unknown"
        elif self.drag_data.get("source_type") == "thumbnail":
            # For thumbnails, display the file or folder name
            label_text = os.path.basename(source_path)
        else:
            label_text = "Dragging..."

        label = tk.Label(self.drag_icon, text=label_text,
                         bg="lightgray", fg="black", padx=5, pady=2)
        label.pack()

    def export_file_list(self, virtual_library_name: str | None = None) -> None:
        """Export selected (or all in-view / Virtual Library) file paths to a .txt file."""
        from tkinter import filedialog, messagebox

        if virtual_library_name:
            from virtual_folders import load_virtual_folders

            vl_data = load_virtual_folders()
            vl_paths = vl_data.get("virtual_folders", {}).get(virtual_library_name, [])
            paths, scope = collect_export_file_paths(
                None,
                getattr(self, "video_files", None),
                virtual_library_paths=vl_paths,
            )
        else:
            fallback_paths = None
            mv = getattr(self, "multi_viewer", None)
            if mv is not None:
                try:
                    if mv.winfo_exists():
                        fallback_paths = getattr(mv, "_current_video_paths", None)
                except Exception:
                    fallback_paths = None
            paths, scope = collect_export_file_paths(
                getattr(self, "selected_thumbnails", None),
                getattr(self, "video_files", None),
                fallback_paths=fallback_paths,
            )

        if not paths:
            self._clipboard_status_flash("No files to export.")
            return

        cd = getattr(self, "current_directory", None)
        if virtual_library_name:
            raw_name = virtual_library_name
            is_vl = True
        elif isinstance(cd, str) and cd.startswith("virtual_library://"):
            raw_name = cd.split("://", 1)[1].strip()
            is_vl = True
        elif isinstance(cd, str) and cd and os.path.isdir(cd):
            norm_cd = os.path.normpath(cd)
            raw_name = os.path.basename(norm_cd) or norm_cd.rstrip(":\\/")
            is_vl = False
        else:
            raw_name = None
            is_vl = True

        default_name = sanitize_export_filename(raw_name)
        initial_dir = resolve_export_initial_dir(
            cd,
            paths,
            last_export_dir=getattr(self, "_last_file_list_export_dir", None),
            is_virtual_library=is_vl,
        )

        save_path = filedialog.asksaveasfilename(
            parent=self,
            title="Export File List",
            initialdir=initial_dir,
            initialfile=default_name,
            defaultextension=".txt",
            filetypes=[("Text files", "*.txt"), ("All files", "*.*")],
        )
        if not save_path:
            return

        try:
            write_file_list_txt(save_path, paths)
        except Exception as exc:
            logging.exception("[Export] Failed to write file list to %s", save_path)
            messagebox.showerror(
                "Export File List",
                f"Could not save file list:\n{exc}",
                parent=self,
            )
            return

        self._last_file_list_export_dir = os.path.dirname(os.path.abspath(save_path))
        n = len(paths)
        noun = "path" if n == 1 else "paths"
        dest_name = os.path.basename(save_path)
        if scope == "selected":
            msg = f"Exported {n} selected {noun} to {dest_name}"
        elif scope == "virtual_library":
            msg = f"Exported {n} {noun} from '{virtual_library_name}' to {dest_name}"
        else:
            msg = f"Exported {n} {noun} (all in view) to {dest_name}"
        self._clipboard_status_flash(msg)

