"""
SQLite-backed media catalog for Vibe Player.

Stores file paths, thumbnails, ratings, keywords, cache flags, and duration; supports
normalized search, path updates, and an in-memory row cache for hot paths.
"""

import os
import dataset
import unicodedata
import logging
from collections import Counter

from sqlalchemy.pool import NullPool

from vtp_constants import IMAGE_FORMATS, VIDEO_FORMATS

_ENTRY_CACHE_MAXSIZE = 8_000

# SQLite + dataset: each OS thread caches one SQLAlchemy Connection (see dataset.Database.executable).
# A bounded QueuePool caused checkout timeouts under ~32 thumbnail workers + DnD + preview threads.
# NullPool creates a fresh DBAPI connection per checkout (no pool starvation); WAL remains on via dataset.
_SQLITE_ENGINE_KWARGS = {
    "poolclass": NullPool,
    "connect_args": {"timeout": 60},
}


class Database:
    def __init__(self, db_name="catalog.db"):
            base_dir = os.path.dirname(os.path.abspath(__file__))
            full_path = os.path.join(base_dir, db_name)

            self.db = dataset.connect(
                f"sqlite:///{full_path}",
                engine_kwargs=_SQLITE_ENGINE_KWARGS,
            )
            self.table = self.db['files']

            # In-memory row cache: normalized_path → row dict (or None if not in DB).
            # Capped at _ENTRY_CACHE_MAXSIZE to prevent unbounded memory growth.
            self._entry_cache: dict[str, dict | None] = {}

            # 1. Create every column up front. Relying on dataset's lazy auto-sync means a
            # brand-new DB has no 'id'-bearing rows/columns until the first insert, and
            # index creation / is_cached queries below would hit a missing column.
            for col_name, col_type in (
                ('file_path', dataset.types.String),
                ('is_cached', dataset.types.Boolean),
                ('duration', dataset.types.Float),
                ('filename', self.db.types.text),
                ('width', dataset.types.Integer),
                ('height', dataset.types.Integer),
                ('keywords', self.db.types.text),
                ('rating', dataset.types.Integer),
                ('thumbnail_timestamp', dataset.types.Float),
            ):
                if col_name not in self.table.columns:
                    self.table.create_column(col_name, col_type)

            # 2. Indexes: exact/range lookups on file_path, plus a partial index so the
            # startup 'is_cached = 1' scan reads only cached rows instead of the full table.
            self.db.query("CREATE INDEX IF NOT EXISTS idx_file_path ON files (file_path)")
            self.db.query(
                "CREATE INDEX IF NOT EXISTS idx_files_is_cached_true "
                "ON files (file_path) WHERE is_cached = 1"
            )

            # 3. Load the fast folder-cached set from the partial index.
            try:
                self._cached_paths_set = {
                    row['file_path']
                    for row in self.db.query(
                        "SELECT file_path FROM files WHERE is_cached = 1 AND file_path IS NOT NULL"
                    )
                    if row['file_path']
                }
                logging.info(f"State cache loaded: {len(self._cached_paths_set)} items.")
            except Exception as e:
                logging.error(f"Error filling cache: {e}")
                self._cached_paths_set = set()

    # ------------------------------------------------------------------
    # Row-level entry cache helpers
    # ------------------------------------------------------------------

    def _get_cached_entry(self, file_path: str) -> dict | None:
        """Return DB row for file_path, using in-memory cache to avoid repeat queries.
        Automatically evicts the entire cache when it exceeds _ENTRY_CACHE_MAXSIZE."""
        norm = self.normalize_path(file_path)
        if norm not in self._entry_cache:
            if len(self._entry_cache) >= _ENTRY_CACHE_MAXSIZE:
                self._entry_cache.clear()
                logging.debug(f"Entry cache evicted (reached {_ENTRY_CACHE_MAXSIZE} entries).")
            self._entry_cache[norm] = self.table.find_one(file_path=norm)
        return self._entry_cache[norm]

    def get_entries_bulk(self, file_paths) -> dict[str, dict | None]:
        """Return cached DB rows for many paths with a small number of SQL queries."""
        normalized: list[str] = []
        seen: set[str] = set()
        for file_path in file_paths:
            if not file_path:
                continue
            try:
                norm = self.normalize_path(file_path)
            except Exception:
                continue
            if norm in seen:
                continue
            seen.add(norm)
            normalized.append(norm)

        result: dict[str, dict | None] = {}
        missing: list[str] = []
        for norm in normalized:
            if norm in self._entry_cache:
                result[norm] = self._entry_cache[norm]
            else:
                missing.append(norm)

        if not missing:
            return result

        if len(self._entry_cache) + len(missing) >= _ENTRY_CACHE_MAXSIZE:
            self._entry_cache.clear()
            result.clear()
            missing = normalized
            logging.debug(f"Entry cache evicted before bulk load (reached {_ENTRY_CACHE_MAXSIZE} entries).")

        chunk_size = 500
        found: set[str] = set()
        for start in range(0, len(missing), chunk_size):
            chunk = missing[start:start + chunk_size]
            params = {f"p{i}": path for i, path in enumerate(chunk)}
            placeholders = ", ".join(f":p{i}" for i in range(len(chunk)))
            query = f"SELECT * FROM files WHERE file_path IN ({placeholders})"
            try:
                rows = self.db.query(query, **params)
                for row in rows:
                    row_dict = dict(row)
                    row_path = row_dict.get("file_path")
                    if not row_path:
                        continue
                    found.add(row_path)
                    self._entry_cache[row_path] = row_dict
                    result[row_path] = row_dict
            except Exception as e:
                logging.error(f"Bulk entry load failed: {e}")
                for path in chunk:
                    result[path] = self._get_cached_entry(path)
                    found.add(path)

        for norm in missing:
            if norm in found:
                continue
            self._entry_cache[norm] = None
            result[norm] = None

        return result

    def _invalidate_cache(self, file_path: str) -> None:
        """Remove a single path from the row cache so next read hits DB fresh."""
        self._entry_cache.pop(self.normalize_path(file_path), None)

    def clear_entry_cache(self) -> None:
        """Flush the entire row cache — call this on folder Refresh."""
        self._entry_cache.clear()
            

    
    def add_entry(self, filename, file_path, width, height, rating=0, keywords="", is_cached=False, thumbnail_time=None):
        """
        Add a new file entry to the database with normalized file paths and filenames.
        """
        try:
            file_path_normalized = self.normalize_path(file_path)
            filename_normalized = filename.strip().lower()

            # Use row cache to avoid a DB round-trip for already-known files
            if self._get_cached_entry(file_path_normalized) is not None:
                return

            new_row = dict(
                filename=filename_normalized,
                file_path=file_path_normalized,
                width=width,
                height=height,
                keywords=keywords,
                rating=rating,
                is_cached=is_cached,
                thumbnail_timestamp=thumbnail_time,
            )
            row_id = self.table.insert(new_row)
            # The cached dict is later passed to table.update(record, ["id"]); without the
            # primary key that update matches nothing and keywords are silently lost.
            new_row["id"] = row_id
            # Warm the cache with the newly inserted row
            self._entry_cache[file_path_normalized] = new_row

        except Exception as e:
            logging.error(f"Error inserting entry for {file_path}: {e}")



    def set_thumbnail_timestamp(self, file_path, timestamp):
        norm = self.normalize_path(file_path)
        self.table.upsert(
            dict(file_path=norm, thumbnail_timestamp=timestamp),
            keys=["file_path"],
        )
        self._invalidate_cache(norm)


    def update_file_metadata(self, file_path, **kwargs):
        """Universally updates any metadata for a file in the database."""
        file_path_normalized = self.normalize_path(file_path)
        data = dict(file_path=file_path_normalized)
        data.update(kwargs)
        self.table.upsert(data, keys=['file_path'])
        self._invalidate_cache(file_path_normalized)

    def update_file_metadata_bulk(self, updates: list[dict]) -> int:
        """Persist width/height/duration for many files in a single SQLite transaction.

        Avoids N autocommit fsyncs during Dimensions sorting and background probing.
        """
        if not updates:
            return 0

        deduped: dict[str, dict] = {}
        for item in updates:
            if not isinstance(item, dict):
                continue
            raw_path = item.get("path") or item.get("file_path")
            if not raw_path or not isinstance(raw_path, str):
                continue
            try:
                norm = self.normalize_path(raw_path)
            except Exception:
                continue

            fields: dict = {}
            w = item.get("width")
            h = item.get("height")
            try:
                if w is not None and h is not None and int(w) > 0 and int(h) > 0:
                    fields["width"] = int(w)
                    fields["height"] = int(h)
            except (TypeError, ValueError):
                pass

            dur = item.get("duration")
            try:
                if dur is not None and float(dur) > 0:
                    fields["duration"] = float(dur)
            except (TypeError, ValueError):
                pass

            if not fields:
                continue

            entry = deduped.setdefault(norm, {"raw_path": raw_path})
            entry.update(fields)

        if not deduped:
            return 0

        norms = list(deduped.keys())
        existing: set[str] = set()
        chunk_size = 500
        try:
            self.db.begin()
            try:
                for start in range(0, len(norms), chunk_size):
                    chunk = norms[start:start + chunk_size]
                    params = {f"p{i}": p for i, p in enumerate(chunk)}
                    placeholders = ", ".join(f":p{i}" for i in range(len(chunk)))
                    rows = self.db.query(
                        f"SELECT file_path FROM files WHERE file_path IN ({placeholders})",
                        **params,
                    )
                    for row in rows:
                        rp = row.get("file_path")
                        if rp:
                            existing.add(rp)

                for norm, data in deduped.items():
                    if norm in existing:
                        set_parts = []
                        params = {"file_path": norm}
                        for col in ("width", "height", "duration"):
                            if col in data:
                                set_parts.append(f"{col} = :{col}")
                                params[col] = data[col]
                        if set_parts:
                            self.db.query(
                                f"UPDATE files SET {', '.join(set_parts)} WHERE file_path = :file_path",
                                **params,
                            )
                    else:
                        filename_norm = os.path.basename(data["raw_path"]).strip().lower()
                        self.db.query(
                            "INSERT INTO files "
                            "(filename, file_path, width, height, duration, keywords, rating, is_cached) "
                            "VALUES (:filename, :file_path, :width, :height, :duration, '', 0, 0)",
                            filename=filename_norm,
                            file_path=norm,
                            width=data.get("width", 0),
                            height=data.get("height", 0),
                            duration=data.get("duration"),
                        )

                self.db.commit()
            except Exception:
                self.db.rollback()
                raise
        except Exception as e:
            logging.error(f"Bulk metadata update failed: {e}")
            return 0

        for norm, data in deduped.items():
            cached = self._entry_cache.get(norm)
            if isinstance(cached, dict):
                for col in ("width", "height", "duration"):
                    if col in data:
                        cached[col] = data[col]
            else:
                self._entry_cache.pop(norm, None)

        return len(deduped)

    def get_single_thumbnail(self, video_path):
        if not video_path:
            return None
        try:
            entry = self._get_cached_entry(os.path.abspath(video_path))
            if entry and "thumbnail_timestamp" in entry:
                return {"timestamp": entry["thumbnail_timestamp"], "image_path": None}
        except Exception as e:
            logging.error(f"get_single_thumbnail failed: {e}")
        return None




    def get_all_keywords(self):
        with self.db as db:
            result = db.query("SELECT DISTINCT keywords FROM files")
            keywords = set()
            for row in result:
                if row['keywords']:
                    keywords.update(row['keywords'].split(','))
            return list(keywords)
    
    def get_keywords(self, file_path):
        result = self._get_cached_entry(file_path)
        return result['keywords'] if result else 'No keywords'

    
    def get_rating(self, file_path):
        try:
            record = self._get_cached_entry(file_path)
            return record.get('rating', 0) if record else None
        except Exception as e:
            logging.error(f"Failed to retrieve rating for {file_path}: {e}")
            return None

        
        
    def get_entry(self, file_path):
        return self._get_cached_entry(file_path)


    def update_rating(self, file_path, rating):
        try:
            file_path_normalized = self.normalize_path(file_path)
            self.table.update(dict(file_path=file_path_normalized, rating=rating), ['file_path'])
            # Update cache in-place instead of full invalidation
            cached = self._entry_cache.get(file_path_normalized)
            if cached is not None:
                cached['rating'] = rating
            logging.info(f"Rating {rating} saved for {file_path_normalized}")
        except Exception as e:
            logging.error(f"Failed to save rating for {file_path}: {e}")



    def normalize_path(self, path: str) -> str:
        """Normalize path for consistent dict and DB lookups.
        - abspath: resolves relative paths and symlinks
        - normcase: lowercases on Windows (handles case-insensitive FS)
        - NFC: canonical Unicode form (e.g. é vs e + combining accent)
        """
        return unicodedata.normalize('NFC', os.path.normcase(os.path.abspath(path.strip())))

    def _guess_media_dimensions(self, file_path: str) -> tuple[int, int]:
        """Best-effort width/height for DB rows created lazily during autotag."""
        ext = os.path.splitext(file_path)[1].lower()
        if ext in VIDEO_FORMATS:
            return 0, 0
        if ext in IMAGE_FORMATS:
            try:
                from image_loader import get_pil_image_size

                w, h = get_pil_image_size(file_path)
                return int(w), int(h)
            except Exception:
                return 0, 0
        return 0, 0

    def _folder_prefix_bounds(self, folder_path: str) -> tuple[str, str]:
        """Return ``(p_lo, p_hi)`` so ``p_lo <= file_path < p_hi`` matches every path under the folder.

        A half-open string range uses the ``file_path`` B-tree index, which a
        ``LIKE`` with a bound parameter cannot (SQLite's LIKE optimization needs a literal
        pattern and matching collation). ``p_hi`` bumps the trailing separator by one code point.
        """
        p_lo = self.normalize_path(folder_path)
        if not p_lo.endswith(os.sep):
            p_lo += os.sep
        p_hi = p_lo[:-1] + chr(ord(p_lo[-1]) + 1)
        return p_lo, p_hi

    def update_folder_path(self, old_path, new_path):
        try:
            # Normalize both paths
            old_path_normalized = self.normalize_path(old_path)
            new_path_normalized = self.normalize_path(new_path)

            # 1. Update the exact item (file or folder itself)
            query_exact = "UPDATE files SET file_path = :new_path WHERE file_path = :old_path"
            self.db.query(query_exact, new_path=new_path_normalized, old_path=old_path_normalized)

            # 2. Update all children (if old_path was a folder) using string replacement
            old_prefix, p_hi = self._folder_prefix_bounds(old_path)
            new_prefix = new_path_normalized + os.sep

            # Prevent database desync and UI starvation by keeping children paths updated.
            # Range predicate (not LIKE) so the file_path index is used and '%'/'_' in
            # folder names are not treated as wildcards.
            query_children = """
                UPDATE files 
                SET file_path = :new_prefix || SUBSTR(file_path, LENGTH(:old_prefix) + 1)
                WHERE file_path >= :p_lo AND file_path < :p_hi
            """
            self.db.query(query_children, new_prefix=new_prefix, old_prefix=old_prefix, p_lo=old_prefix, p_hi=p_hi)

            # Keep the fast folder-cached set in sync with the renamed rows.
            moved = {
                p for p in self._cached_paths_set
                if p == old_path_normalized or p.startswith(old_prefix)
            }
            if moved:
                self._cached_paths_set.difference_update(moved)
                for p in moved:
                    if p == old_path_normalized:
                        self._cached_paths_set.add(new_path_normalized)
                    else:
                        self._cached_paths_set.add(new_prefix + p[len(old_prefix):])

            # 3. Clear memory cache to prevent serving stale/None data to the UI
            self.clear_entry_cache()
            
            logging.info(f"SUCCESS: Updated path and children from {old_path_normalized} to {new_path_normalized}")

        except Exception as e:
            logging.error(f"ERROR updating folder path: {e}")



    def update_keywords(self, file_path, keywords):
        """
        Update the database with keywords for the given file path.
        """
        try:
            normalized_path = self.normalize_path(file_path)
            keyword_list = [kw.strip() for kw in keywords.split(",") if kw.strip()]

            if not keyword_list and keywords.strip() == "":
                record = self._get_live_record(normalized_path)
                if record:
                    # Write first, then touch the shared cached dict, so memory never
                    # claims a state the DB did not accept.
                    if self._update_record({**record, "keywords": ""}):
                        record["keywords"] = ""
                    else:
                        self._entry_cache.pop(normalized_path, None)
                return

            record = self._get_live_record(normalized_path)
            if record:
                existing_raw = record.get("keywords") or ""
                existing_keywords = [kw.strip() for kw in existing_raw.split(",")] if existing_raw else []
                updated_keywords = ", ".join(sorted(set(existing_keywords + keyword_list)))
                if self._update_record({**record, "keywords": updated_keywords}):
                    record["keywords"] = updated_keywords
                    logging.info(f"Updated keywords for {file_path}: {updated_keywords}")
                    return
                # UPDATE matched 0 rows: the cached dict outlived its DB row. Drop it and
                # fall through to the insert path instead of reporting a phantom success.
                logging.warning(f"Keyword UPDATE matched no row for {file_path}; re-inserting.")
                self._entry_cache.pop(normalized_path, None)

            # No live row (verified against the DB, not just the cache). Autotag and manual
            # tagging can run before the thumbnail pipeline inserted one, so create a
            # minimal row; re-reading it caches the dict *with* its 'id' for later updates.
            width, height = self._guess_media_dimensions(file_path)
            filename_normalized = os.path.basename(file_path).strip().lower()
            merged = ", ".join(sorted(set(keyword_list)))
            new_row = dict(
                filename=filename_normalized,
                file_path=normalized_path,
                width=width,
                height=height,
                keywords=merged,
                rating=0,
                is_cached=False,
            )
            self.table.upsert(new_row, keys=["file_path"])
            self._entry_cache[normalized_path] = self.table.find_one(file_path=normalized_path)
            logging.info(f"Inserted keywords for new DB entry {file_path}: {merged}")

        except Exception as e:
            logging.error(f"Error updating keywords for {file_path}: {e}")

    def _get_live_record(self, normalized_path: str) -> dict | None:
        """Return the cached row, re-checking the DB when the cache holds None.

        get_entries_bulk() caches None for files the grid saw before any row existed, and
        other writers (upserts) do not always invalidate it. Trusting that None made
        update_keywords() take the insert path and overwrite the real row's keywords,
        rating, width and is_cached.
        """
        record = self._get_cached_entry(normalized_path)
        if record is None:
            record = self.table.find_one(file_path=normalized_path)
            if record is not None:
                self._entry_cache[normalized_path] = record
        return record

    def _update_record(self, record: dict) -> int:
        """Persist a row dict by primary key when known, else by file_path.

        Returns the number of rows updated so callers can detect a silent no-op.
        """
        key = "id" if record.get("id") is not None else "file_path"
        return int(self.table.update(record, [key], return_count=True) or 0)

    @staticmethod
    def _split_keywords(raw):
        """Split a stored comma-separated keyword string into a clean token list."""
        if not raw:
            return []
        return [kw.strip() for kw in raw.split(",") if kw.strip()]

    def count_files_with_keyword(self, keyword):
        """Return how many files currently contain the exact keyword (case-insensitive token match)."""
        target = (keyword or "").strip().lower()
        if not target:
            return 0
        count = 0
        # Narrow with LIKE first, then confirm with exact token match to avoid substring false positives.
        rows = self.db.query(
            "SELECT keywords FROM files WHERE keywords LIKE :like",
            like=f"%{keyword.strip()}%",
        )
        for row in rows:
            tokens = [t.lower() for t in self._split_keywords(row.get("keywords"))]
            if target in tokens:
                count += 1
        return count

    def delete_keyword_global(self, keyword):
        """Remove the exact keyword from every file that has it. Returns list of affected file paths."""
        target = (keyword or "").strip().lower()
        if not target:
            return []
        affected = []
        rows = list(self.db.query(
            "SELECT id, file_path, keywords FROM files WHERE keywords LIKE :like",
            like=f"%{keyword.strip()}%",
        ))
        for row in rows:
            tokens = self._split_keywords(row.get("keywords"))
            kept = [t for t in tokens if t.lower() != target]
            if len(kept) == len(tokens):
                continue
            new_value = ", ".join(sorted(set(kept)))
            self.table.update({"id": row["id"], "keywords": new_value}, ["id"])
            if row.get("file_path"):
                self._invalidate_cache(row["file_path"])
                affected.append(row["file_path"])
        logging.info(f"Deleted keyword '{keyword}' from {len(affected)} file(s)")
        return affected

    def rename_keyword_global(self, old_keyword, new_keyword):
        """Rename the exact keyword to a new value across every file. Returns list of affected file paths."""
        old_target = (old_keyword or "").strip().lower()
        new_clean = (new_keyword or "").strip()
        if not old_target or not new_clean:
            return []
        affected = []
        rows = list(self.db.query(
            "SELECT id, file_path, keywords FROM files WHERE keywords LIKE :like",
            like=f"%{old_keyword.strip()}%",
        ))
        for row in rows:
            tokens = self._split_keywords(row.get("keywords"))
            if old_target not in [t.lower() for t in tokens]:
                continue
            replaced = [new_clean if t.lower() == old_target else t for t in tokens]
            new_value = ", ".join(sorted(set(replaced)))
            self.table.update({"id": row["id"], "keywords": new_value}, ["id"])
            if row.get("file_path"):
                self._invalidate_cache(row["file_path"])
                affected.append(row["file_path"])
        logging.info(f"Renamed keyword '{old_keyword}' -> '{new_keyword}' in {len(affected)} file(s)")
        return affected

    def remove_duplicates_from_db(db_path="catalog.db"):
        """
        Normalize file paths and remove duplicates from the database.
        """
        # Helper function to normalize paths
        def normalize_path(path):
            return os.path.normpath(path).lower()

        # Connect to the database
        db = dataset.connect(f"sqlite:///{db_path}", engine_kwargs=_SQLITE_ENGINE_KWARGS)
        table = db["files"]

        try:
            # Step 1: Normalize all paths in the database
            logging.info("Normalizing file paths...")
            all_entries = table.all()
            for entry in all_entries:
                old_path = entry["file_path"]
                normalized_path = normalize_path(old_path)

                # Update the path only if it has changed
                if old_path != normalized_path:
                    logging.info(f"Updating path: {old_path} -> {normalized_path}")
                    table.update({"id": entry["id"], "file_path": normalized_path}, ["id"])

            # Step 2: Identify and remove duplicates
            logging.info("Checking for duplicates...")
            duplicates_query = """
            SELECT filename, LOWER(file_path) as file_path, COUNT(*) as count
            FROM files
            GROUP BY filename, file_path
            HAVING count > 1
            """
            duplicates = db.query(duplicates_query)

            # Iterate over duplicates and remove excess entries
            for row in duplicates:
                # Fetch all rows with the same `filename` and `file_path`
                entries = list(table.find(filename=row["filename"], file_path=row["file_path"]))

                # Sort entries by ID and keep the first one, delete the rest
                entries_sorted = sorted(entries, key=lambda x: x["id"])
                for entry in entries_sorted[1:]:
                    logging.info(f"Deleting duplicate entry: ID {entry['id']}, Path {entry['file_path']}")
                    table.delete(id=entry["id"])

            logging.info("Normalization and duplicate removal complete. Only unique entries remain.")

        except Exception as e:
            logging.info(f"Error while removing duplicates or normalizing paths: {e}")

        finally:
            db.executable.close()



    def remove_entries_under_folder(self, folder_path: str):
        """Delete the folder row and every row beneath it in one transaction.

        Replaces an os.walk + per-file remove_entry loop (one commit per file, and blind to
        files already removed from disk). Caches are pruned to match.
        """
        try:
            root = self.normalize_path(folder_path)
            p_lo, p_hi = self._folder_prefix_bounds(folder_path)
            self.db.begin()
            try:
                self.db.query(
                    "DELETE FROM files WHERE file_path = :root "
                    "OR (file_path >= :p_lo AND file_path < :p_hi)",
                    root=root, p_lo=p_lo, p_hi=p_hi,
                )
                self.db.commit()
            except Exception:
                self.db.rollback()
                raise
            for key in [k for k in self._entry_cache if k == root or k.startswith(p_lo)]:
                self._entry_cache.pop(key, None)
            self._cached_paths_set.difference_update(
                {p for p in self._cached_paths_set if p == root or p.startswith(p_lo)}
            )
        except Exception as e:
            logging.error(f"Error removing entries under folder {folder_path}: {e}")

    def remove_entry(self, file_path):
        try:
            file_path = self.normalize_path(file_path)
            self.db.begin()
            self.table.delete(file_path=file_path)
            self.db.commit()
            self._invalidate_cache(file_path)
            self._cached_paths_set.discard(file_path)
        except Exception as e:
            logging.error(f"Error removing entry for {file_path}: {e}")
            self.db.rollback()

   
    
    def is_folder_cached(self, folder_path):
            """Quick check from memory set (for Treeview)."""
            if not folder_path:
                return False
            # We use the same normalization as when storing
            norm_path = self.normalize_path(folder_path)
            # print(f"DEBUG: Checking {norm_path} in cache...") # <-- Add this
            return norm_path in self._cached_paths_set

        



    def folder_has_cached_descendant(self, folder_path: str) -> bool:
        """
        True if folder_path or any path under it has is_cached in the fast tree set.
        Used after DnD moves to fix parent folder icons.
        """
        if not folder_path:
            return False
        norm = self.normalize_path(folder_path)
        prefix = norm + os.sep
        if norm in self._cached_paths_set:
            return True
        for p in self._cached_paths_set:
            if p.startswith(prefix):
                return True
        return False

    def update_cache_status(self, file_path, status):
        """Updates DB and memory set at once. Unified on 'file_path'."""
        norm_path = self.normalize_path(file_path)
        self.table.upsert(dict(file_path=norm_path, is_cached=status), ['file_path'])
        # Update row cache in-place
        if norm_path in self._entry_cache:
            cached = self._entry_cache[norm_path]
            if cached is not None:
                cached['is_cached'] = status
            else:
                # The upsert may have just created the row; a cached None would hide it.
                del self._entry_cache[norm_path]
        # Update the fast folder-cached set
        if status:
            self._cached_paths_set.add(norm_path)
        else:
            self._cached_paths_set.discard(norm_path)



    def update_cache_statusOld(self, folder_path, is_cached):
        """
        Legacy version of update_cache_status. Uses folder_path and is_cached directly.
        Kept for backward compatibility.
        """
        norm_path = os.path.normcase(os.path.normpath(folder_path))
        existing_entry = self.table.find_one(file_path=norm_path)
        if existing_entry:
            self.table.update(dict(id=existing_entry['id'], is_cached=is_cached), ['id'])
        else:
            self.table.insert(dict(file_path=norm_path, is_cached=is_cached))
        
        
    def get_cache_status(self, file_path):
      """Alias for quick check in loops."""
      return self.is_folder_cached(file_path)
        
     
    def get_all_entries(self):
        # Get all entries from the dataset table
        return list(self.table.all())

    def get_folder_descendant_media_stats(
        self,
        folder_path: str,
        video_extensions: tuple[str, ...],
        image_extensions: tuple[str, ...],
        *,
        max_keywords: int = 12,
    ) -> dict:
        """
        Aggregate catalog rows for all files under folder_path (recursive), using DB only.

        Returns:
            video_count, image_count, ratings (sorted unique ints > 0),
            keywords (comma-separated top by frequency), extra_keyword_count (tags not shown).
        """
        p_lo, p_hi = self._folder_prefix_bounds(folder_path)
        video_ext = {e.lower() for e in video_extensions}
        image_ext = {e.lower() for e in image_extensions}

        video_count = 0
        image_count = 0
        ratings_positive = set()
        kw_counter: Counter[str] = Counter()

        try:
            q = (
                "SELECT file_path, rating, keywords FROM files "
                "WHERE file_path >= :p_lo AND file_path < :p_hi"
            )
            rows = self.db.query(q, p_lo=p_lo, p_hi=p_hi)
            for row in rows:
                fp = row.get("file_path") or ""
                _, ext = os.path.splitext(fp.lower())
                if ext in video_ext:
                    video_count += 1
                elif ext in image_ext:
                    image_count += 1

                r = row.get("rating")
                try:
                    ri = int(r) if r is not None else 0
                except (TypeError, ValueError):
                    ri = 0
                if ri > 0:
                    ratings_positive.add(ri)

                raw_kw = row.get("keywords") or ""
                if isinstance(raw_kw, str) and raw_kw.strip():
                    for part in raw_kw.split(","):
                        t = part.strip().lower()
                        if t:
                            kw_counter[t] += 1
        except Exception as e:
            logging.error(f"get_folder_descendant_media_stats failed for {folder_path!r}: {e}")
            return {
                "video_count": 0,
                "image_count": 0,
                "ratings": [],
                "keywords": "",
                "extra_keyword_count": 0,
            }

        top_pairs = kw_counter.most_common(max_keywords)
        keywords_out = ", ".join(w for w, _ in top_pairs)
        shown = {w for w, _ in top_pairs}
        extra_keyword_count = max(0, len(kw_counter) - len(shown))

        return {
            "video_count": video_count,
            "image_count": image_count,
            "ratings": sorted(ratings_positive),
            "keywords": keywords_out,
            "extra_keyword_count": extra_keyword_count,
        }

    def get_global_catalog_stats(self) -> dict:
        """Aggregate catalog-wide media stats from the 'files' table in a single SQL pass.

        Counts are cheap (one table scan). File sizes are intentionally not summed here:
        size is not stored in the DB and would require per-file disk I/O over the whole
        catalog, which is too slow to run on startup.

        Keywords are split on commas only (matching get_all_keywords / get_folder_descendant_media_stats).

        Returns:
            total_files, video_count, image_count, unique_keyword_count.
        """
        video_ext = {e.lower() for e in VIDEO_FORMATS}
        image_ext = {e.lower() for e in IMAGE_FORMATS}

        total_files = 0
        video_count = 0
        image_count = 0
        unique_keywords: set[str] = set()

        try:
            rows = self.db.query(
                "SELECT file_path, keywords FROM files WHERE file_path IS NOT NULL"
            )
            for row in rows:
                fp = row.get("file_path") or ""
                if not fp:
                    continue
                total_files += 1
                _, ext = os.path.splitext(fp.lower())
                if ext in video_ext:
                    video_count += 1
                elif ext in image_ext:
                    image_count += 1

                raw_kw = row.get("keywords") or ""
                if isinstance(raw_kw, str) and raw_kw.strip():
                    for part in raw_kw.split(","):
                        t = part.strip().lower()
                        if t:
                            unique_keywords.add(t)
        except Exception as e:
            logging.error(f"get_global_catalog_stats failed: {e}")
            return {
                "total_files": 0,
                "video_count": 0,
                "image_count": 0,
                "unique_keyword_count": 0,
            }

        return {
            "total_files": total_files,
            "video_count": video_count,
            "image_count": image_count,
            "unique_keyword_count": len(unique_keywords),
        }

    def get_disk_usage_by_drive(self) -> dict:
        """Sum on-disk file sizes per drive for all catalog files.

        Reads sizes from disk via os.path.getsize() because size is not stored in the DB,
        so this is slow over a large catalog — call it lazily (e.g. from a button), never on startup.
        Missing or unreadable files are skipped.

        Returns:
            dict mapping a drive root (e.g. 'C:\\') to total bytes.
        """
        usage: dict[str, int] = {}
        # Materialize all paths first so the DB cursor is not held open during the
        # slow per-file getsize loop (avoids partial results / cross-thread cursor issues).
        try:
            paths = [
                row.get("file_path") or ""
                for row in self.db.query(
                    "SELECT file_path FROM files WHERE file_path IS NOT NULL"
                )
            ]
        except Exception as e:
            logging.error(f"get_disk_usage_by_drive query failed: {e}")
            return usage

        for fp in paths:
            if not fp:
                continue
            try:
                size = os.path.getsize(fp)
            except OSError:
                continue
            drive = os.path.splitdrive(fp)[0]
            drive = (drive.upper() + os.sep) if drive else "?"
            usage[drive] = usage.get(drive, 0) + size
        return usage

    def get_valid_columns(self):
        # Query the database to get valid columns
        valid_columns = self.db.query("PRAGMA table_info(files)")
        return [col['name'] for col in valid_columns]

    def _parse_file_size_query_bytes(self, value):
        """Parse file-size search values. Bare numbers are treated as MB."""
        text = str(value or "").strip().lower().replace(",", ".")
        if not text:
            raise ValueError("empty file size")

        units = (
            ("bytes", 1),
            ("byte", 1),
            ("gb", 1024 ** 3),
            ("g", 1024 ** 3),
            ("mb", 1024 ** 2),
            ("m", 1024 ** 2),
            ("kb", 1024),
            ("k", 1024),
            ("b", 1),
        )
        multiplier = 1024 ** 2
        for suffix, factor in units:
            if text.endswith(suffix):
                multiplier = factor
                text = text[: -len(suffix)].strip()
                break

        return float(text) * multiplier

    @staticmethod
    def _compare_numeric(left, operator, right):
        if operator == "<":
            return left < right
        if operator == "<=":
            return left <= right
        if operator == ">":
            return left > right
        if operator == ">=":
            return left >= right
        if operator == "=":
            return left == right
        if operator == "!=":
            return left != right
        return False

    @staticmethod
    def _escape_like_literal(text: str) -> str:
        """Escape ``\\``, ``%`` and ``_`` so they are literal in SQL LIKE."""
        return (
            str(text)
            .replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )

    @staticmethod
    def _media_extension_set():
        return {ext.lower() for ext in IMAGE_FORMATS + VIDEO_FORMATS}

    def _looks_like_filename_with_extension(self, term: str) -> bool:
        """True when *term* looks like a media filename (basename + known extension)."""
        base = os.path.basename(str(term or "").strip())
        if not base or base in (".", ".."):
            return False
        _, ext = os.path.splitext(base)
        return bool(ext) and ext.lower() in self._media_extension_set()

    def _normalize_search_path_prefix(self, path_prefix):
        """
        Normalize a folder scope for ``file_path LIKE`` prefix matching.

        Returns a trailing-separator path so ``...\\foo`` does not match ``...\\foobar``.
        """
        if not path_prefix:
            return None
        try:
            norm = self.normalize_path(path_prefix)
        except Exception:
            return None
        if not norm:
            return None
        if not norm.endswith(os.sep):
            norm = norm + os.sep
        return norm

    def _path_prefix_sql(self, path_prefix, params: dict):
        """
        Build an index-friendly ``AND file_path >= :path_lo AND file_path < :path_hi`` range
        when a scope is set (LIKE with a bound parameter cannot use the file_path index).
        Escaping is unnecessary: a range has no wildcards.

        Returns (sql_fragment, updated_params). Fragment is '' when scope is unused.
        """
        prefix = self._normalize_search_path_prefix(path_prefix)
        if not prefix:
            return "", params
        params = dict(params)
        p_lo, p_hi = self._folder_prefix_bounds(prefix)
        params["path_lo"] = p_lo
        params["path_hi"] = p_hi
        return " AND file_path >= :path_lo AND file_path < :path_hi", params

    def _text_search_columns(self, search_param: str, valid_columns: list) -> list:
        """Columns used for text search. ``all_fields`` is limited to text-ish fields."""
        text_cols = [
            c
            for c in ("filename", "file_path", "keywords", "media_title")
            if c in valid_columns
        ]
        if search_param == "all_fields":
            return text_cols or list(valid_columns)
        if search_param == "file_size":
            return []
        if search_param in valid_columns:
            return [search_param]
        return []

    def _path_basename_like_patterns(self, name_pattern: str) -> list:
        """
        LIKE patterns that match *name_pattern* as the path basename.

        ``name_pattern`` may already contain ``%`` from glob conversion and must
        already have literal ``%`` / ``_`` / ``\\`` escaped.
        """
        win = self._escape_like_literal("\\")
        nix = self._escape_like_literal("/")
        return [
            f"%{win}{name_pattern}",
            f"%{nix}{name_pattern}",
            name_pattern,
        ]

    def _compile_text_search_term(self, raw_term: str, search_param: str) -> dict:
        """
        Compile one whitespace-separated search token.

        Rules:
        - Contains ``*``: glob → escape LIKE specials, then ``*`` → ``%``.
        - Looks like ``name.ext`` (known media extension), no ``*``: exact basename.
        - Otherwise: substring ``%term%``.

        Filename-oriented modes also match ``file_path`` basenames because many
        catalog rows have ``filename`` NULL and only populate ``file_path``.
        """
        term = (raw_term or "").strip()
        has_glob = "*" in term
        exact_name = (not has_glob) and self._looks_like_filename_with_extension(term)
        filename_oriented = search_param in ("all_fields", "filename") or has_glob or exact_name

        if has_glob or exact_name:
            match_term = term.lower()
            if has_glob:
                return {
                    "mode": "glob",
                    "pattern": self._escape_like_literal(match_term).replace("*", "%"),
                    "filename_oriented": True,
                    "use_escape": True,
                }
            return {
                "mode": "exact",
                "pattern": match_term,
                "filename_oriented": True,
                "use_escape": False,
            }

        # Bare media stem (no extension): still basename-oriented so Name search
        # hits file_path when filename is NULL (e.g. DJI_…_0542_D).
        stem_oriented = (
            filename_oriented
            and ("_" in term or len(term) >= 8)
            and "." not in os.path.basename(term)
        )
        return {
            "mode": "substring",
            "pattern": f"%{self._escape_like_literal(term)}%",
            "filename_oriented": filename_oriented,
            "stem_oriented": stem_oriented,
            "stem": term.lower() if stem_oriented else None,
            "use_escape": True,
        }

    def _append_term_clause(self, query_parts, params, index, compiled, operator, search_columns):
        """Append one AND/OR clause for a compiled text term; mutate params."""
        term_key = f"term_{index}"
        mode = compiled["mode"]
        pattern = compiled["pattern"]
        use_escape = compiled.get("use_escape", False)
        escape_sql = " ESCAPE '\\'" if use_escape else ""
        negate = operator == "!="
        pieces = []

        if mode == "exact":
            params[term_key] = pattern
            esc_name = self._escape_like_literal(pattern)
            if negate:
                pieces.append(f"(filename IS NULL OR filename != :{term_key})")
            else:
                pieces.append(f"filename = :{term_key}")
            # Basename via file_path (covers NULL filename rows).
            for j, path_pat in enumerate(self._path_basename_like_patterns(esc_name)):
                pk = f"{term_key}_p{j}"
                params[pk] = path_pat
                if negate:
                    pieces.append(f"(file_path IS NULL OR file_path NOT LIKE :{pk} ESCAPE '\\')")
                else:
                    pieces.append(f"file_path LIKE :{pk} ESCAPE '\\'")

        elif mode == "glob":
            params[term_key] = pattern
            if negate:
                pieces.append(f"(filename IS NULL OR filename NOT LIKE :{term_key}{escape_sql})")
            else:
                pieces.append(f"filename LIKE :{term_key}{escape_sql}")
            for j, path_pat in enumerate(self._path_basename_like_patterns(pattern)):
                pk = f"{term_key}_p{j}"
                params[pk] = path_pat
                if negate:
                    pieces.append(f"(file_path IS NULL OR file_path NOT LIKE :{pk}{escape_sql})")
                else:
                    pieces.append(f"file_path LIKE :{pk}{escape_sql}")

        else:  # substring
            params[term_key] = pattern
            cols = list(search_columns)
            # Name / all_fields must consult file_path — filename is often unset.
            if compiled.get("filename_oriented"):
                if "file_path" not in cols:
                    cols.append("file_path")
                if "filename" not in cols:
                    cols.insert(0, "filename")
            for col in cols:
                if negate:
                    pieces.append(f"({col} IS NULL OR {col} NOT LIKE :{term_key}{escape_sql})")
                else:
                    pieces.append(f"{col} LIKE :{term_key}{escape_sql}")

            # Bare stem "DJI_…_0542_D" → also match "DJI_…_0542_D.jpg" as basename.
            stem = compiled.get("stem")
            if stem and not negate:
                stem_pat = self._escape_like_literal(stem) + ".%"
                for j, path_pat in enumerate(self._path_basename_like_patterns(stem_pat)):
                    pk = f"{term_key}_s{j}"
                    params[pk] = path_pat
                    pieces.append(f"file_path LIKE :{pk} ESCAPE '\\'")
                params[f"{term_key}_sf"] = stem_pat
                pieces.append(f"filename LIKE :{term_key}_sf ESCAPE '\\'")

        if not pieces:
            return
        joiner = " AND " if negate else " OR "
        query_parts.append(f"({joiner.join(pieces)})")

    def _row_in_path_prefix(self, file_path, path_prefix) -> bool:
        prefix = self._normalize_search_path_prefix(path_prefix)
        if not prefix:
            return True
        if not file_path:
            return False
        try:
            return self.normalize_path(file_path).startswith(prefix)
        except Exception:
            return str(file_path).lower().startswith(prefix.lower())

    def _search_by_file_size(self, keyword, operator, path_prefix=None):
        try:
            target_bytes = self._parse_file_size_query_bytes(keyword)
        except ValueError:
            logging.info("[Error] Invalid file size value: %s", keyword)
            return []

        rows = list(self.db.query("SELECT * FROM files WHERE file_path IS NOT NULL"))
        matched = []
        for row in rows:
            file_path = row.get("file_path")
            if not file_path:
                continue
            if not self._row_in_path_prefix(file_path, path_prefix):
                continue
            try:
                size_bytes = float(os.path.getsize(file_path))
            except OSError:
                continue
            if self._compare_numeric(size_bytes, operator, target_bytes):
                matched.append(row)
        logging.debug(
            "file_size search matched %d/%d rows operator=%s target_bytes=%s prefix=%s",
            len(matched),
            len(rows),
            operator,
            target_bytes,
            path_prefix,
        )
        return matched

    @staticmethod
    def _parse_dimensions_query(keyword):
        """
        Parse a dimensions search value.

        Returns:
            ('max', pixels) for a single number — compare against the larger side
            ('wh', width, height) for ``WxH`` / ``W*H`` / ``W x H``
        """
        text = str(keyword or "").strip().lower().replace(",", ".")
        if not text:
            raise ValueError("empty dimensions")

        for sep in ("x", "*"):
            if sep in text:
                left, right = text.split(sep, 1)
                return ("wh", float(left.strip()), float(right.strip()))

        return ("max", float(text))

    def _search_by_dimensions(self, keyword, operator, path_prefix=None):
        """
        Compare stored width/height.

        Single number (e.g. ``5000``): uses ``MAX(width, height)`` so either side
        matching is enough for ``>=`` / ``>`` (images larger than N px on any side).

        ``WxH`` (e.g. ``3000x5000``): compares width and height independently.
        """
        try:
            parsed = self._parse_dimensions_query(keyword)
        except ValueError:
            logging.info("[Error] Invalid dimensions value: %s", keyword)
            return []

        if parsed[0] == "max":
            value = parsed[1]
            params = {"value": value}
            scope_sql, params = self._path_prefix_sql(path_prefix, params)
            query = (
                f"SELECT * FROM files WHERE MAX(COALESCE(width, 0), COALESCE(height, 0)) "
                f"{operator} :value AND MAX(COALESCE(width, 0), COALESCE(height, 0)) > 0"
                f"{scope_sql}"
            )
        else:
            _, w, h = parsed
            params = {"w": w, "h": h}
            scope_sql, params = self._path_prefix_sql(path_prefix, params)
            query = (
                f"SELECT * FROM files WHERE width {operator} :w AND height {operator} :h "
                f"AND width > 0 AND height > 0{scope_sql}"
            )

        logging.debug("dimensions search query: %s params=%s", query, params)
        return self.db.query(query, **params)
    
    def search_entries(self, search_param, keyword, and_or=None, operator=None, path_prefix=None):
        try:
            search_param = {
                "name": "filename",
                "path": "file_path",
            }.get(search_param, search_param)
            logging.debug(
                "search_entries: param=%s keyword=%s operator=%s and_or=%s path_prefix=%s",
                search_param,
                keyword,
                operator,
                and_or,
                path_prefix,
            )

            # Handle numeric comparisons
            if operator in ('<=', '>=', '<', '>', '=', '!=') and search_param == 'file_size':
                return self._search_by_file_size(keyword, operator, path_prefix=path_prefix)

            if operator in ('<=', '>=', '<', '>', '=', '!=') and search_param == 'dimensions':
                return self._search_by_dimensions(keyword, operator, path_prefix=path_prefix)

            if operator in ('<=', '>=', '<', '>', '=', '!=') and search_param in ['rating', 'width', 'height', 'duration']:
                try:
                    value = float(keyword)  # Ensure the keyword is numeric
                except ValueError:
                    logging.info(f"[Error] Invalid numeric value for {search_param}: {keyword}")
                    return []

                # Build and execute numeric comparison query
                params = {'value': value}
                scope_sql, params = self._path_prefix_sql(path_prefix, params)
                query = (
                    f"SELECT * FROM files WHERE {search_param} {operator} :value "
                    f"AND {search_param} > 0{scope_sql}"
                )
                logging.debug("search_entries query: %s params=%s", query, params)
                return self.db.query(query, **params)

            # Handle text searches (AND/OR logic)
            keywords = [kw.strip() for kw in keyword.split() if kw.strip()]
            valid_columns = self.get_valid_columns()
            search_columns = self._text_search_columns(search_param, valid_columns)
            if not search_columns:
                logging.info(f"[Error] Invalid search field: {search_param}")
                return []

            query_parts = []
            params = {}
            for i, kw in enumerate(keywords):
                compiled = self._compile_text_search_term(kw, search_param)
                self._append_term_clause(
                    query_parts, params, i, compiled, operator, search_columns
                )

            if not query_parts:
                return []

            joiner = " AND " if and_or == 'AND' or operator in ("=", "!=") else " OR "
            scope_sql, params = self._path_prefix_sql(path_prefix, params)
            query = f"SELECT * FROM files WHERE {joiner.join(query_parts)}{scope_sql}"
            logging.debug("search_entries query: %s params=%s", query, params)
            return self.db.query(query, **params)

        except Exception as e:
            logging.info(f"[Error] search_entries failed: {e}")
            return []

 