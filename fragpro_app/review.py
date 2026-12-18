"""Saved review sessions and CSV export.

Each review has its own folder inside the reviews directory::

    reviews/
        last_review.json      which session "Resume previous review" opens
        <session id>/
            input.csv         the CSV exactly as it was loaded
            review.sqlite3    predictions, choices, approvals, notes and page
            .worker.lock      held by the window that is currently predicting
            *.csv             exports

The session id is derived from the CSV text, the SMILES column and the model
fingerprint, so loading the same file with the same model continues the same
review.

The database has two tables.  ``info`` holds a single row: the session metadata
as JSON, the current page, the time of the last change and the mode the user
last asked for (see ``widget.py``).  ``entries`` holds one row per processed
CSV row: its status (``ready`` or ``error``), whether it is approved, and the
predictions and the selection as JSON.
"""

import csv
import hashlib
import io
import json
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from .chemistry import ROLES, candidate_from_pair, draw, fragment_smiles, parse_molecule

if os.name == "nt":
    import msvcrt
else:
    import fcntl

TABLES = (
    "CREATE TABLE IF NOT EXISTS info (id INTEGER PRIMARY KEY CHECK(id=1), "
    "meta TEXT NOT NULL, page INTEGER NOT NULL, updated TEXT NOT NULL, "
    "requested TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS entries (idx INTEGER PRIMARY KEY, "
    "status TEXT NOT NULL, approved INTEGER NOT NULL, payload TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS status_counts ON entries(status, approved)",
)

# Columns appended to the input columns on export, each prefixed "fragpro_".
EXPORT_COLUMNS = (
    "row_number",
    "input_smiles",
    "review_status",
    "selection_source",
    "rank",
    "logit",
    "warhead_linker_bond_index",
    "e3_linker_bond_index",
    "junction_endpoints",
    *ROLES,
    "warhead_smiles",
    "linker_smiles",
    "e3_ligand_smiles",
    "notes",
    "error",
    "model_sha256",
)


def atomic_write(path, text):
    """Write a text file so that a crash cannot leave it half written."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def read_csv(text):
    """Parse CSV text into ``(headers, rows, default SMILES column)``.

    Rows are dictionaries keyed by header.  The default column is the one named
    "smiles" (any capitalization) if there is one, otherwise the first column.
    Raises ValueError for anything that is not a regular table with a header.
    """
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff"), newline=""))
    try:
        headers = reader.fieldnames
        if not headers or any(not header.strip() for header in headers):
            raise ValueError("The CSV needs a nonempty header for every column.")
        if len(set(headers)) != len(headers):
            raise ValueError("The CSV contains duplicate column names.")
        rows = list(reader)
    except csv.Error as exc:
        raise ValueError(f"The CSV could not be read: {exc}") from exc
    if not rows:
        raise ValueError("The CSV does not contain any data rows.")
    # DictReader files surplus fields under None and fills short rows with None.
    if any(None in row or None in row.values() for row in rows):
        raise ValueError(
            "Some CSV rows have a different number of fields from the header."
        )
    default = next(
        (header for header in headers if header.strip().casefold() == "smiles"),
        headers[0],
    )
    return headers, rows, default


@lru_cache(maxsize=100)
def drawing(smiles, pair):
    """Draw a molecule with one decomposition highlighted (cached)."""
    mol = parse_molecule(smiles)
    return draw(mol, candidate_from_pair(mol, pair))


def stamp():
    """Current UTC time as an ISO 8601 string."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def pack(entry):
    """Split an entry into its ``(status, approved, payload)`` database columns."""
    payload = {
        key: value for key, value in entry.items() if key not in {"status", "approved"}
    }
    return (
        entry["status"],
        int(bool(entry.get("approved"))),
        json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
    )


def unpack(record):
    """Rebuild an entry from its database columns; None stays None."""
    if record is None:
        return None
    status, approved, payload = record
    return dict(json.loads(payload), status=status, approved=bool(approved))


class ReviewSession:
    """One review of one CSV file, stored in SQLite.

    SQLite connections are tied to the thread that opened them, so a session
    must be created and used on a single thread.
    """

    page_size = 10

    def __init__(
        self, predictor, root, text, name, column, *, saved_key=None, legacy_state=None
    ):
        """Open the review of a CSV, creating it on first use.

        ``text`` is the CSV content, ``name`` the file name to display and
        ``column`` the SMILES column.  ``saved_key`` and ``legacy_state`` are
        only passed by ``resume``.
        """
        self.predictor = predictor
        self.root = Path(root).expanduser().resolve()
        self.headers, self.rows, _ = read_csv(text)
        if column not in self.headers:
            raise ValueError("Select a SMILES column from this CSV.")
        self.column = column

        identity, self.key = self._identify(text)
        if saved_key is not None:
            if self.key != saved_key:
                raise ValueError(
                    "The saved CSV, SMILES column or model does not match this review. "
                    "Use the original input and model files."
                )
        elif not (self.root / self.key).is_dir():
            identity, self.key = self._find_saved_variant(text) or (identity, self.key)

        self.directory = self.root / self.key
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / "review.sqlite3"
        self.lock_file = None
        self.db = sqlite3.connect(self.path, timeout=20, isolation_level=None)
        try:
            self.db.execute("PRAGMA synchronous=FULL")
            with self.transaction():
                for statement in TABLES:
                    self.db.execute(statement)
                query = "SELECT meta, page FROM info WHERE id=1"
                saved = self.db.execute(query).fetchone()
                if saved is not None:
                    meta, self.page = json.loads(saved[0]), saved[1]
                    if meta["identity"] != identity:
                        raise ValueError(
                            "The saved review belongs to a different model or dataset."
                        )
                else:
                    if (self.directory / "review.json").exists():
                        meta, self.page = self._import_legacy(identity, legacy_state)
                    else:
                        meta = {
                            "identity": identity,
                            "model": predictor.identity,
                            "name": Path(name).name,
                            "column": column,
                        }
                        self.page = 0
                        atomic_write(self.directory / "input.csv", text)
                    self.db.execute(
                        "INSERT INTO info VALUES(1,?,?,?,?)",
                        (json.dumps(meta), self.page, stamp(), "idle"),
                    )
                self.name = meta["name"]
            # The pointer holds only the folder name, so the reviews folder
            # can be moved or copied as a whole.
            pointer = json.dumps({"session_id": self.key})
            atomic_write(self.root / "last_review.json", pointer)
        except BaseException:
            self.db.close()
            raise

    def _identify(self, text):
        """Return the identity record and session id for a CSV text."""
        identity = {
            "csv_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "smiles_column": self.column,
            "model_sha256": self.predictor.fingerprint,
            "format_version": 1,
        }
        canonical = json.dumps(identity, sort_keys=True)
        return identity, hashlib.sha256(canonical.encode()).hexdigest()[:20]

    def _find_saved_variant(self, text):
        """Find a review saved from the same CSV read in a different way.

        The session id hashes the text as it was read.  The same file can reach
        the app with or without a byte-order mark and with LF or CRLF line
        endings, and earlier versions did not read uploads and paths alike, so
        an existing review may sit under any of those four spellings.
        """
        saved_files = ("review.sqlite3", "review.json")
        plain = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
        for body in (plain, plain.replace("\n", "\r\n")):
            for mark in ("", "\ufeff"):
                identity, key = self._identify(mark + body)
                if any((self.root / key / name).is_file() for name in saved_files):
                    return identity, key
        return None

    def _import_legacy(self, identity, state=None):
        """Copy a ``review.json`` written by the older app into the database.

        Runs inside the constructor's transaction, so a file that cannot be
        imported leaves the database empty; ``review.json`` itself is never
        changed.  Returns the session metadata and the saved page.
        """
        if state is None:
            with (self.directory / "review.json").open(encoding="utf-8") as handle:
                state = json.load(handle)
        if state["identity"] != identity:
            raise ValueError(
                "The older review belongs to a different model or dataset."
            )
        for index, entry in state.pop("entries").items():
            in_range = 0 <= int(index) < len(self.rows)
            if not in_range or entry["status"] not in {"ready", "error"}:
                raise ValueError(
                    "Invalid row in older review; the original has been left untouched."
                )
            self.db.execute(
                "INSERT INTO entries VALUES(?,?,?,?)", (int(index), *pack(entry))
            )
        page = int(state.pop("page", 0))
        state.pop("updated", None)
        return state, page

    @classmethod
    def resume(cls, predictor, root):
        """Reopen the review that ``last_review.json`` points to."""
        root = Path(root).expanduser().resolve()
        pointer = json.loads((root / "last_review.json").read_text(encoding="utf-8"))
        key = pointer.get("session_id")
        if not key:
            # Older versions stored the folder's absolute path, which stopped
            # working once the reviews were moved to another computer.
            directory = str(pointer.get("directory", "")).replace("\\", "/")
            key = directory.rstrip("/").split("/")[-1]
        if len(key) != 20 or any(char not in "0123456789abcdef" for char in key):
            raise ValueError("Unknown session folder. Open the original CSV instead.")
        folder = root / key

        meta = None
        if (folder / "review.sqlite3").exists():
            db = sqlite3.connect(folder / "review.sqlite3")
            try:
                # The file can exist without tables if an import was rolled back.
                has_info = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='info'"
                ).fetchone()
                if has_info:
                    row = db.execute("SELECT meta FROM info WHERE id=1").fetchone()
                    meta = json.loads(row[0]) if row else None
            finally:
                db.close()
        if meta is None:
            with (folder / "review.json").open(encoding="utf-8") as handle:
                meta = json.load(handle)
        if meta["identity"]["model_sha256"] != predictor.fingerprint:
            raise ValueError(
                "Load the same model files that were used for this review."
            )

        # Decode the bytes directly: the session id depends on the exact text,
        # including its line endings.
        text = (folder / "input.csv").read_bytes().decode("utf-8")
        return cls(
            predictor,
            root,
            text,
            meta["name"],
            meta["column"],
            saved_key=key,
            legacy_state=meta,
        )

    @contextmanager
    def transaction(self):
        """Group several statements into one atomic write."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def _touch(self):
        self.db.execute("UPDATE info SET updated=?", (stamp(),))

    def try_lead(self):
        """Try to become the one window that predicts for this session.

        Takes an exclusive lock on ``.worker.lock`` and returns whether this
        session now holds it.  The lock also works across browser tabs and
        separate FragPro processes, and the operating system drops it if the
        process dies.
        """
        if self.lock_file is not None:
            return True
        handle = (self.directory / ".worker.lock").open("a+b")
        try:
            if os.name == "nt":
                # msvcrt locks bytes from the current position; keep one to lock.
                if handle.seek(0, os.SEEK_END) == 0:
                    handle.write(b"0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError):
            handle.close()
            return False
        except OSError as exc:
            handle.close()
            # Windows errors 33 (lock violation) and 36 (sharing buffer
            # exceeded) also mean that someone else holds the lock.
            if os.name == "nt" and getattr(exc, "winerror", None) in (33, 36):
                return False
            raise
        self.lock_file = handle
        return True

    def release(self):
        """Give up the lock taken by ``try_lead``."""
        if self.lock_file is not None:
            self.lock_file.close()
            self.lock_file = None

    def close(self):
        self.release()
        self.db.close()

    def requested(self):
        """The mode last asked for in any window: predict, approve, paused or idle."""
        return self.db.execute("SELECT requested FROM info").fetchone()[0]

    def request(self, mode):
        self.db.execute("UPDATE info SET requested=?", (mode,))

    def page_indices(self):
        """Row indices shown on the current page."""
        start = self.page * self.page_size
        return range(start, min(start + self.page_size, len(self.rows)))

    def set_page(self, page):
        last_page = (len(self.rows) - 1) // self.page_size
        self.page = max(0, min(last_page, page))
        self.db.execute("UPDATE info SET page=?,updated=?", (self.page, stamp()))

    def missing(self):
        """Rows without a saved result, current page first, then wrapping around."""
        done = {row[0] for row in self.db.execute("SELECT idx FROM entries")}
        start = self.page * self.page_size
        order = [*range(start, len(self.rows)), *range(start)]
        return [index for index in order if index not in done]

    def entry(self, index):
        """The saved entry of a row, or None if it has not been processed."""
        record = self.db.execute(
            "SELECT status,approved,payload FROM entries WHERE idx=?", (index,)
        ).fetchone()
        return unpack(record)

    def write_prediction(self, index, entry, approve):
        """Save the result of predicting a row, unless the row already has one.

        An existing entry may carry the user's choice (or may have been written
        by another window), so it is never replaced.
        """
        approved = approve and entry["status"] == "ready"
        with self.transaction():
            self.db.execute(
                "INSERT OR IGNORE INTO entries VALUES(?,?,?,?)",
                (index, *pack(dict(entry, approved=approved))),
            )
            self._touch()

    def select(self, index, rank=None, pair=None):
        """Choose a decomposition for a row; the row then needs approval again.

        Give ``rank`` to pick one of the model's ranked candidates, or ``pair``
        (two bond indices) for a choice made by hand.
        """
        with self.transaction():
            entry = self.entry(index)
            if not entry or entry["status"] != "ready":
                raise ValueError("This row has no saved prediction yet.")
            predictions = entry["predictions"]
            if rank is not None:
                candidate = next(
                    (c for c in predictions if c["rank"] == int(rank)), None
                )
                if candidate is None:
                    raise ValueError("This row has no prediction with that rank.")
                source = "model"
            else:
                candidate = next(
                    (c for c in predictions if c["bond_pair"] == list(pair)), None
                )
                if candidate is None:
                    candidate = self.predictor.manual(entry["smiles"], pair)
                source = "manual"
            entry.update(selected=candidate, selection_source=source, approved=False)
            self.db.execute(
                "UPDATE entries SET status=?,approved=?,payload=? WHERE idx=?",
                (*pack(entry), index),
            )
            self._touch()

    def note(self, index, text):
        """Replace the review notes of a processed row."""
        with self.transaction():
            entry = self.entry(index)
            if entry is None:
                raise ValueError("This row has no saved prediction yet.")
            entry["notes"] = text
            self.db.execute(
                "UPDATE entries SET payload=? WHERE idx=?", (pack(entry)[2], index)
            )
            self._touch()

    def approve(self, indices=None):
        """Approve the given rows, or every row when ``indices`` is None.

        Only rows with a valid prediction can be approved; others are skipped.
        """
        sql = "UPDATE entries SET approved=1 WHERE status='ready' AND approved=0"
        with self.transaction():
            if indices is None:
                self.db.execute(sql)
            else:
                self.db.executemany(
                    sql + " AND idx=?", ((int(index),) for index in indices)
                )
            self._touch()

    def counts(self):
        processed, approved, errors = self.db.execute(
            "SELECT COUNT(*), COALESCE(SUM(approved),0), COALESCE(SUM(status='error'),0) "
            "FROM entries"
        ).fetchone()
        return {
            "total": len(self.rows),
            "processed": processed,
            "approved": approved,
            "errors": errors,
        }

    def overview(self):
        """Summary shown above the rows: file, page position and counts."""
        page = self.page_indices()
        on_page = self.db.execute(
            "SELECT COUNT(*) FROM entries WHERE idx>=? AND idx<?",
            (page.start, page.stop),
        ).fetchone()[0]
        return {
            "name": self.name,
            "column": self.column,
            "page": self.page,
            "pages": (len(self.rows) + self.page_size - 1) // self.page_size,
            "page_ready": on_page == len(page),
            "counts": self.counts(),
            "save_path": str(self.path),
            "key": self.key,
        }

    def row_view(self, index):
        """Everything the browser needs to show one row, drawings included."""
        entry = self.entry(index)
        view = {"index": index, "row_number": index + 1}
        if entry is None:
            return {**view, "status": "pending"}
        view.update(entry)
        if entry["status"] == "ready":
            smiles, selected = entry["smiles"], entry["selected"]
            view["predictions"] = [
                dict(candidate, drawing=drawing(smiles, tuple(candidate["bond_pair"])))
                for candidate in entry["predictions"]
            ]
            # The browser reuses the drawing of the matching prediction, so
            # only a selection outside the ranked list is sent with its own.
            ranked_pairs = [c["bond_pair"] for c in entry["predictions"]]
            if selected["bond_pair"] in ranked_pairs:
                view["selected"] = dict(selected)
            else:
                view["selected"] = dict(
                    selected, drawing=drawing(smiles, tuple(selected["bond_pair"]))
                )
        return view

    def export(self, approved_only):
        """Write the review as CSV: the input columns plus ``fragpro_*`` columns.

        Returns ``(file name, CSV text, number of rows)``.  The file is also
        saved in the session folder.
        """
        fields = self.headers + ["fragpro_" + name for name in EXPORT_COLUMNS]
        if len(fields) != len(set(fields)):
            raise ValueError(
                "The input already contains FragPro export columns; use the original input CSV."
            )
        buffer = io.StringIO(newline="")
        writer = csv.DictWriter(buffer, fieldnames=fields)
        writer.writeheader()
        count = 0
        for index, source in enumerate(self.rows):
            entry = self.entry(index) or {}
            if approved_only and not entry.get("approved"):
                continue
            values = self._export_values(index, source, entry)
            added = {"fragpro_" + key: value for key, value in values.items()}
            writer.writerow({**source, **added})
            count += 1
        if approved_only:
            name = "approved_decompositions.csv"
        else:
            name = "all_rows_with_review_status.csv"
        content = buffer.getvalue()
        atomic_write(self.directory / name, content)
        return name, content, count

    def _export_values(self, index, source, entry):
        """The exported values of one row, keyed by unprefixed column name."""
        if entry.get("approved"):
            status = "approved"
        elif entry.get("status") == "ready":
            status = "awaiting_approval"
        else:
            status = entry.get("status", "pending")
        values = {
            "row_number": index + 1,
            "input_smiles": source[self.column].strip(),
            "review_status": status,
            "notes": entry.get("notes", ""),
            "error": entry.get("error", ""),
            "model_sha256": self.predictor.fingerprint,
        }
        if entry.get("status") == "ready":
            selected = entry["selected"]
            values.update(fragment_smiles(parse_molecule(entry["smiles"]), selected))
            values.update(
                selection_source=entry["selection_source"],
                rank=selected.get("rank"),
                logit=selected["logit"],
                warhead_linker_bond_index=selected["bond_pair"][0],
                e3_linker_bond_index=selected["bond_pair"][1],
            )
            for name in (*ROLES, "junction_endpoints"):
                values[name] = json.dumps(selected[name])
        return values
