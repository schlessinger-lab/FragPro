"""The review interface: an anywidget driven by one coordinator thread.

Threads
    Every browser tab gets its own ``ReviewWidget``.  Each widget runs a
    *coordinator* thread that owns the SQLite session and is the only thread
    that changes the widget's state.  It handles the browser's messages one at
    a time and, in between, feeds rows to the model.  Each row is predicted on
    a short-lived *inference* thread so the interface stays responsive; that
    thread only computes and reports back through the coordinator's queue.

Several windows on one review
    The same review can be open in several tabs or FragPro processes.  Only the
    *leader*, which holds the session's lock file, predicts.  The others
    *follow*: they poll the database and show its progress.  The mode the user
    last asked for (``predict``, ``approve``, ``paused`` or ``idle``) is stored
    in the database, so pressing Pause in any window reaches the leader.
"""

import base64
import contextlib
import queue
import threading
import time
from collections import deque
from pathlib import Path
from typing import NamedTuple

import anywidget
import marimo as mo
import traitlets

from .engine import Predictor
from .review import ReviewSession, read_csv

ASSETS = Path(__file__).resolve().parent
REFRESH_SECONDS = 0.75  # least time between progress updates and database polls
QUEUE_TIMEOUT = 0.35  # how long the coordinator waits for a message each turn
ACTIVE_MODES = {"predict", "approve"}


class Flight(NamedTuple):
    """The row currently being predicted on the inference thread."""

    generation: int
    index: int
    stop: threading.Event


def predict_row(predictor, smiles, stop):
    """Predict one row and return the entry to save for it.

    A molecule the model cannot handle becomes an ``error`` entry instead of an
    exception, so one bad row does not hold up the rest of the file.
    """
    try:
        result = predictor.predict(smiles, stop)
    except (ValueError, RuntimeError) as exc:
        return dict(smiles=smiles, status="error", error=str(exc), approved=False)
    return dict(
        result,
        status="ready",
        selected=result["predictions"][0],
        selection_source="model",
        approved=False,
        notes="",
    )


class ReviewWidget(anywidget.AnyWidget):
    """Predict, review and export the decompositions of one CSV.

    State shown by the browser (rendered by ``view.js``):

    ``setup``      model folder, loaded CSV and its columns, resume availability
    ``overview``   file name, page position and counts of the open review
    ``rows``       the rows of the current page, including drawings
    ``row_patch``  a single updated row
    ``status``     outcome of the last command: ``busy``, ``message``, ``error``
    ``progress``   what the background run is doing
    ``download``   an exported CSV, base64-encoded

    The browser sends commands as ``{"action": ...}`` messages; see
    ``_dispatch`` for the list.
    """

    _esm = (ASSETS / "view.js").read_text(encoding="utf-8")
    _css = (ASSETS / "view.css").read_text(encoding="utf-8")

    setup = traitlets.Dict().tag(sync=True)
    overview = traitlets.Dict().tag(sync=True)
    rows = traitlets.List().tag(sync=True)
    row_patch = traitlets.Dict().tag(sync=True)
    status = traitlets.Dict().tag(sync=True)
    progress = traitlets.Dict().tag(sync=True)
    download = traitlets.Dict().tag(sync=True)

    def __init__(self, model_dir, review_dir):
        super().__init__()
        self.review_dir = Path(review_dir)
        self.predictor = None
        self.session = None
        self.pending_csv = None  # (text, file name) of the CSV that was loaded last
        self.open_text = None  # CSV text of the open session
        self.requests = queue.Queue()  # browser commands and finished predictions
        self.pending = deque()  # rows still to predict, in order
        self.flight = None
        self.generation = 0  # raised to invalidate the row in flight
        self.sequence = 0  # makes repeated patches and downloads distinct
        self.mode = "idle"
        self.following = False
        self.last_publish = self.last_poll = 0.0

        self.setup = {
            "model_dir": str(model_dir),
            "model_loaded": False,
            "resume_available": (self.review_dir / "last_review.json").exists(),
        }
        self._set_status("Load the model to begin.")
        self.on_msg(self._receive)
        self.worker = mo.Thread(target=self._work, daemon=True)
        self.worker.start()

    def _receive(self, widget, content, buffers):
        """Queue a message from the browser for the coordinator thread."""
        self.requests.put(("command", content))

    # -- Coordinator thread ---------------------------------------------------

    def _work(self):
        try:
            while not self.worker.should_exit:
                try:
                    self._schedule()
                    try:
                        kind, content = self.requests.get(timeout=QUEUE_TIMEOUT)
                    except queue.Empty:
                        continue
                    if kind == "finished":
                        self._finish(*content)
                    elif content.get("action") == "sync":
                        self._resync()
                    else:
                        self._handle(content)
                except Exception as exc:
                    self._fail(exc)
        finally:
            self._detach()

    def _handle(self, command):
        """Run one command and report its outcome in ``status``."""
        self._set_status("Working…", busy=True)
        try:
            message = self._dispatch(command)
        except (ValueError, FileNotFoundError) as exc:
            # Something the user can put right: show it and carry on.
            self._set_status(str(exc), error=True)
        else:
            self._set_status(message or "Saved.")

    def _fail(self, exc):
        """Report an unexpected error and pause the open review.

        The coordinator keeps running, so the user can read the message and
        resume.
        """
        if self.session:
            self._cancel_flight()
            self.pending.clear()
            if self.session.lock_file:
                # The database may be what failed, so this is best effort.
                with contextlib.suppress(Exception):
                    self.session.request("paused")
                self.session.release()
            self.mode, self.following = "paused", False
            self.progress = {
                "mode": "paused",
                "message": "Processing paused. Previously committed rows are saved.",
            }
        self._set_status(f"{type(exc).__name__}: {exc}", error=True)

    def _resync(self):
        """Send the whole state again after the browser reconnects.

        Only values that changed are transmitted, and nothing may have changed
        here while the browser was asleep or disconnected.  Adding a counter to
        each value forces all of them through.
        """
        if self.session:
            self._show_page()
            self._publish(force=True)
        self.sequence += 1
        for name in ("status", "overview", "progress"):
            value = getattr(self, name)
            if value:
                setattr(self, name, {**value, "refresh": self.sequence})
        if self.session:
            self.rows = [dict(row, refresh=self.sequence) for row in self.rows]

    # -- Background prediction ------------------------------------------------

    def _schedule(self):
        """One turn of background work: follow the shared mode, then predict."""
        session = self.session
        if not session:
            return
        now = time.monotonic()
        polls_database = self.following or session.lock_file
        if polls_database and now - self.last_poll >= REFRESH_SECONDS:
            self.last_poll = now
            self._follow_requested_mode()
        if self.following or self.mode not in ACTIVE_MODES:
            return
        if self.flight:
            self._publish()
            return
        index = self._next_pending()
        if index is None:
            self._finish_run()
        else:
            self._start_flight(index)

    def _follow_requested_mode(self):
        """Act on the mode last requested from any window on this review."""
        session = self.session
        desired = session.requested()
        if self.following:
            counts_before = self.overview.get("counts")
            if session.try_lead():
                # The previous leader has gone: take over, or settle if the
                # run is over.
                if desired in ACTIVE_MODES:
                    self._begin(desired)
                else:
                    session.release()
                    self.mode, self.following = desired, False
                    self._show_page()
            else:
                self.mode = desired
                if counts_before != session.counts():
                    self._show_page()
            self._publish(force=True)
        elif desired != self.mode:
            if desired == "paused":
                self._pause()
            elif desired in ACTIVE_MODES:
                self._begin(desired)

    def _next_pending(self):
        """Take the next queued row that still has no saved result."""
        while self.pending:
            index = self.pending.popleft()
            if self.session.entry(index) is None:
                return index
        return None

    def _start_flight(self, index):
        """Predict one row on an inference thread."""
        session, predictor = self.session, self.predictor
        smiles = session.rows[index][session.column].strip()
        stop = threading.Event()
        generation = self.generation
        self.flight = Flight(generation, index, stop)

        def run():
            try:
                entry, error = predict_row(predictor, smiles, stop.is_set), None
            except Exception as exc:
                entry, error = None, exc
            self.requests.put(("finished", (generation, index, entry, error)))

        threading.Thread(target=run, name="FragPro inference", daemon=True).start()
        self._publish()

    def _finish(self, generation, index, entry, error):
        """Save the result reported by the inference thread."""
        self.flight = None
        if generation != self.generation or not self.session:
            return  # canceled while it was running
        if error is not None:
            raise error
        approve = self.session.requested() == "approve"
        self.session.write_prediction(index, entry, approve)
        self._patch(index)
        self._publish(force=index in self.session.page_indices())

    def _finish_run(self):
        """Every row has a result: go idle and hand back the lock."""
        was_approving = self.mode == "approve"
        self.mode = "idle"
        self.session.request("idle")
        self.session.release()
        self._publish(force=True)
        self._show_page()
        if was_approving:
            self._set_status(
                "All valid rows approved and saved. Download the approved CSV when ready."
            )

    def _cancel_flight(self):
        """Abandon the row being predicted.

        The inference thread is asked to stop.  If its result arrives anyway,
        ``_finish`` drops it because the generation has moved on, so a late
        result is never written after a pause or into another review.
        """
        if self.flight:
            self.flight.stop.set()
        self.generation += 1

    def _begin(self, mode, *, attach=False):
        """Start predicting (``predict``) or approving everything (``approve``).

        If another window already leads this review, follow it instead and,
        unless merely attaching to the review, pass the request on to it.
        """
        session = self.session
        if not session.try_lead():
            self.following = True
            if not attach:
                session.request(mode)
            self.mode = session.requested()
            self._publish(force=True)
            return
        self.following = False
        self.mode = mode
        session.request(mode)
        if mode == "approve":
            # Rows that already have a selection are approved in one step;
            # the remaining ones are approved as their predictions arrive.
            session.approve()
            self._show_page()
        self.pending = deque(session.missing())
        self._publish(force=True)

    def _pause(self):
        self._cancel_flight()
        self.pending.clear()
        self.session.request("paused")
        self.session.release()
        self.mode, self.following = "paused", False
        self._publish(force=True)

    def _detach(self):
        """Close the open review, if any."""
        self._cancel_flight()
        if self.session:
            self.session.close()
        self.session = self.open_text = None
        self.pending.clear()
        self.mode, self.following = "idle", False

    # -- Updating the browser -------------------------------------------------

    def _set_status(self, message, *, busy=False, error=False):
        self.status = {"busy": busy, "message": message, "error": error}

    def _clear_view(self):
        self.rows, self.overview, self.progress = [], {}, {}

    def _show_page(self):
        self.overview = self.session.overview()
        self.rows = [
            self.session.row_view(index) for index in self.session.page_indices()
        ]

    def _patch(self, index):
        """Send one changed row, if it is on the page being shown."""
        if index in self.session.page_indices():
            self.sequence += 1
            self.row_patch = {
                "sequence": self.sequence,
                "row": self.session.row_view(index),
            }

    def _publish(self, force=False):
        """Update the counts and the progress line.

        Called after every row, so updates are spaced out unless forced.
        """
        if not self.session:
            return
        now = time.monotonic()
        if not force and now - self.last_publish < REFRESH_SECONDS:
            return
        self.last_publish = now
        self.overview = self.session.overview()
        self.progress = {
            "mode": self.mode,
            "message": self._progress_message(),
            "following": self.following,
        }

    def _progress_message(self):
        if self.mode in ACTIVE_MODES:
            if self.following:
                return "Another FragPro window is working on this review. Showing saved progress."
            message = (
                "Approving all selections"
                if self.mode == "approve"
                else "Predicting in the background"
            )
            if self.flight and self.flight.generation == self.generation:
                message += f" · row {self.flight.index + 1:,}"
            return message
        if self.mode == "paused":
            return "Paused. Completed rows are saved."
        counts = self.overview["counts"]
        if counts["processed"] < counts["total"]:
            return "Saved."
        return "Predictions finished. Review or approve your selections."

    # -- Commands from the browser --------------------------------------------

    def _dispatch(self, command):
        """Carry out one command and return the message to show.

        Actions: ``load_model``, ``csv``, ``start``, ``resume``, ``stop``,
        ``continue``, ``approve_all``, ``select``, ``manual``, ``approve``,
        ``notes``, ``next``, ``previous`` and ``export``.  (``sync`` is handled
        in ``_work``.)  ValueError and FileNotFoundError are shown to the user
        as they are.
        """
        action = command.get("action")
        if action == "load_model":
            return self._load_model(command["path"])
        if action == "csv":
            return self._load_csv(command)
        if action in {"start", "resume"}:
            if self.predictor is None:
                raise ValueError("Load the model first.")
            if action == "start" and not self.pending_csv:
                raise ValueError("Upload a CSV or enter its path first.")
            return self._open(resume=action == "resume", column=command.get("column"))

        # Everything below needs an open review.
        if not self.session:
            raise ValueError("Start a review first.")
        if action == "stop":
            self._pause()
            return "Paused. Completed rows and choices are saved."
        if action == "approve_all":
            self._begin("approve")
            return "Approving saved selections and remaining valid rows."
        if action == "continue":
            self._begin("predict")
            return "Background predictions resumed."
        changes_approvals = action in {"select", "manual", "notes", "approve", "next"}
        if changes_approvals and self.session.requested() == "approve":
            raise ValueError("Pause bulk approval before editing a selection.")
        if action in {"select", "manual", "approve", "notes"}:
            return self._edit_row(action, command)
        if action in {"next", "previous"}:
            return self._turn_page(forward=action == "next")
        if action == "export":
            return self._export(bool(command.get("approved_only", True)))
        raise ValueError(f"Unknown action: {action}")

    def _load_model(self, path):
        predictor = Predictor(path)
        self._detach()
        self.predictor = predictor
        self._clear_view()
        self.setup = {
            **self.setup,
            "model_dir": str(predictor.directory),
            "model_loaded": True,
            "reference_message": "Model ready for local prediction.",
            "model_id": predictor.fingerprint[:16],
        }
        return self._auto() or "Model loaded."

    def _load_csv(self, command):
        """Read a CSV from an upload (``text``, ``name``) or from a ``path``."""
        if command.get("path"):
            # Paths pasted from a file manager often arrive wrapped in quotes.
            path = Path(command["path"].strip().strip('"').strip("'")).expanduser()
            text, name = path.read_bytes().decode("utf-8-sig"), path.name
        else:
            text, name = command["text"], command["name"]
        headers, rows, default = read_csv(text)
        self._detach()
        self._clear_view()
        self.pending_csv = (text, name)
        self.setup = {
            **self.setup,
            "csv_name": name,
            "csv_rows": len(rows),
            "columns": headers,
            "default_column": default,
        }
        if self.predictor:
            return self._auto() or "Select the SMILES column, then start review."
        return "CSV ready. Load the model to begin."

    def _auto(self):
        """Open the review without asking when the SMILES column is obvious.

        That is the case once a model and a CSV are loaded and exactly one
        column is named "smiles".  Returns the status message, or None if the
        user still has to choose.
        """
        if self.predictor is None or self.pending_csv is None:
            return None
        columns = [
            column
            for column in self.setup.get("columns", [])
            if column.strip().casefold() == "smiles"
        ]
        if len(columns) != 1:
            return None
        return self._open(column=columns[0])

    def _open(self, resume=False, column=None):
        """Open the loaded CSV with ``column``, or resume the previous review."""
        already_open = (
            not resume
            and self.session
            and self.pending_csv
            and self.open_text is self.pending_csv[0]
            and self.session.column == column
        )
        if already_open:
            if self.mode == "paused":
                self._begin("predict")
            return "This review is already open. Your saved choices are unchanged."

        self._detach()
        self._clear_view()
        if resume:
            self.session = ReviewSession.resume(self.predictor, self.review_dir)
        else:
            text, name = self.pending_csv
            self.session = ReviewSession(
                self.predictor, self.review_dir, text, name, column
            )
            self.open_text = text
        self.setup = {**self.setup, "resume_available": True}
        self._show_page()
        self._begin("predict", attach=True)
        return (
            "Review opened. You can review each row as soon as its predictions appear."
        )

    def _edit_row(self, action, command):
        session, index = self.session, int(command["index"])
        if action == "notes":
            session.note(index, command["text"])
            return "Notes saved."
        if action == "approve":
            session.approve([index])
        elif action == "select":
            session.select(index, rank=command["rank"])
        else:
            session.select(index, pair=command["pair"])
        self._patch(index)
        self._publish(force=True)
        return "Selection saved."

    def _turn_page(self, forward):
        """Go to the next or previous page; going forward approves the page."""
        session = self.session
        if forward:
            if not session.overview()["page_ready"]:
                return "Wait for the current page to finish predicting before approving it."
            session.approve(session.page_indices())
        session.set_page(session.page + (1 if forward else -1))
        if self.mode == "predict" and not self.following:
            # Predict the rows now on screen before the rest.
            self.pending = deque(session.missing())
        self._show_page()
        return "Page saved."

    def _export(self, approved_only):
        name, text, count = self.session.export(approved_only)
        self.sequence += 1
        self.download = {
            "sequence": self.sequence,
            "name": name,
            # The byte-order mark lets Excel recognize the file as UTF-8.
            "base64": base64.b64encode(text.encode("utf-8-sig")).decode(),
        }
        return f"Exported {count:,} rows. A copy is also saved in the review folder."
