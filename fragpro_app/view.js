// Browser side of the FragPro review widget.
//
// widget.py owns the state and this file draws it.  Each synced field below
// has a render function that redraws its part of the page whenever Python
// changes the field.  What the user does goes back to Python as
// {action: ...} messages.
//
//   setup      model folder, loaded CSV and its columns
//   overview   file name, page position and counts of the open review
//   rows       the rows of the current page
//   row_patch  one updated row
//   status     outcome of the last command: {busy, message, error}
//   progress   background run: {mode, message, following}
//   download   an exported CSV to save: {sequence, name, base64}

const SVG_NS = "http://www.w3.org/2000/svg";

// Same colors as ROLE_COLORS and JUNCTION_COLOR in chemistry.py.
const LEGEND = [
  ["Warhead", "#7B2C91"],
  ["Linker", "#A6ADB8"],
  ["E3 ligand", "#00A6C8"],
  ["Junctions", "#D9438D"],
];

// Create an element.  `text` and `class` set its content and class name, keys
// starting with "on" add event listeners, anything else becomes an attribute.
function node(tag, attrs = {}, children = []) {
  const element = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (key === "text") {
      element.textContent = value;
    } else if (key === "class") {
      element.className = value;
    } else if (key.startsWith("on")) {
      element.addEventListener(key.slice(2), value);
    } else if (value !== null && value !== undefined) {
      element.setAttribute(key, value);
    }
  }
  for (const child of children) {
    if (child) element.append(child);
  }
  return element;
}

function samePair(a, b) {
  return a.bond_pair.join() === b.bond_pair.join();
}

function pickingHint(cuts) {
  if (cuts.length === 0) {
    return "1. Click the warhead–linker bond.";
  }
  if (cuts.length === 1) {
    return "2. Click the linker–E3 ligand bond. Both cuts will save automatically.";
  }
  return "Saving the two selected bonds…";
}

export default {
  render({ model, el }) {
    el.classList.add("fragpro");

    // Rows whose junction bonds are being picked by hand:
    // row index -> {cuts: [bond ids picked so far]}.
    const manual = new Map();
    // Rows as they were last drawn, so that unchanged rows are left alone.
    const drawn = new Map();
    let localBusy = false; // a command was sent and Python has not answered yet
    let bulk = false; // "approve all" is running; the page is locked meanwhile
    let lastDownload = 0;
    let lastPage = null;

    const alertBox = node("div", {
      class: "fp-alert",
      role: "alert",
      hidden: "",
    });
    const statusLine = node("div", {
      class: "fp-status",
      role: "status",
      "aria-live": "polite",
    });
    const progressLine = node("div", {
      class: "fp-help",
      role: "status",
      "aria-live": "polite",
    });
    // Pausing does not go through send(), so it works while the page is locked.
    const pauseButton = node("button", {
      class: "fp-stop",
      text: "Pause processing",
      onclick: () => model.send({ action: "stop" }),
    });
    const resumeButton = node("button", {
      class: "fp-button",
      text: "Resume predictions",
      onclick: () => send({ action: "continue" }),
    });
    const progressBar = node(
      "div",
      { class: "fp-statusbar", "data-progressbar": "" },
      [progressLine, pauseButton, resumeButton],
    );
    const header = node("header", { class: "fp-header" }, [
      node("div", {}, [
        node("div", { class: "fp-kicker", text: "PROTAC DECOMPOSITION" }),
        node("h1", { text: "FragPro" }),
        node("p", { text: "Predict. Compare. Choose your boundaries." }),
      ]),
      node("span", { class: "fp-local", text: "Runs on your computer" }),
    ]);
    const setupHost = node("section", { class: "fp-setup" });
    const summary = node("div", { class: "fp-summary" });
    const toolbar = node("div", { class: "fp-toolbar" });
    const rowsHost = node("div", { class: "fp-rows" });
    const bottom = node("div", { class: "fp-toolbar fp-bottom" });
    const root = node("div", { class: "fp-app" }, [
      header,
      setupHost,
      alertBox,
      node("div", { class: "fp-statusbar" }, [statusLine]),
      progressBar,
      summary,
      toolbar,
      rowsHost,
      bottom,
    ]);
    el.append(root);

    // ---- Commands and control state -------------------------------------

    function showError(text) {
      alertBox.textContent = text;
      alertBox.hidden = false;
    }

    // Send a command to Python.  Only one runs at a time: the page stays busy
    // until the answer arrives as a status update.
    function send(command) {
      if (localBusy || bulk) return;
      alertBox.hidden = true;
      localBusy = true;
      updateControls();
      statusLine.textContent = "Saving / processing…";
      model.send(command);
    }

    // A button that sends a command.
    function button(label, action, className = "") {
      const element = node("button", {
        text: label,
        class: "fp-button " + className,
        "data-command": "",
        onclick: action,
      });
      element.disabled = localBusy;
      return element;
    }

    // Keep a button disabled for as long as `unavailable` holds, whether or
    // not the page is busy.
    function disableIf(element, unavailable) {
      element.dataset.unavailable = String(unavailable);
      element.disabled = unavailable || localBusy;
      return element;
    }

    // Enable or disable every control according to the current state.
    function updateControls() {
      const locked = localBusy || bulk;
      root.classList.toggle("fp-busy", locked);
      for (const element of root.querySelectorAll("[data-command]")) {
        element.disabled = locked || element.dataset.unavailable === "true";
      }
      const state = model.get("progress") || {};
      pauseButton.hidden =
        !["predict", "approve"].includes(state.mode) && !state.following;
      resumeButton.hidden = state.mode !== "paused";
      resumeButton.disabled = localBusy;
      for (const element of root.querySelectorAll("textarea, input, select")) {
        element.disabled = locked;
      }
      progressBar.hidden = !state.mode;
    }

    function renderProgress() {
      const state = model.get("progress") || {};
      bulk = state.mode === "approve";
      progressLine.textContent = state.message || "";
      updateControls();
    }

    function renderStatus() {
      const state = model.get("status") || {};
      localBusy = !!state.busy;
      statusLine.textContent = state.message || "";
      statusLine.classList.toggle("fp-error", !!state.error);
      updateControls();
    }

    // ---- Setup panel: model, CSV, SMILES column -------------------------

    function renderSetup() {
      const setup = model.get("setup") || {};
      setupHost.replaceChildren(modelSection(setup), csvSection());
      if (setup.columns) setupHost.append(...columnSection(setup));
      if (setup.resume_available) {
        const resume = button(
          "Resume previous review",
          () => {
            manual.clear();
            send({ action: "resume" });
          },
          "fp-link",
        );
        setupHost.append(disableIf(resume, !setup.model_loaded));
      }
      updateControls();
    }

    function modelSection(setup) {
      const section = node("details", { class: "fp-model" });
      if (!setup.model_loaded) section.open = true;
      const path = node("input", {
        type: "text",
        value: setup.model_dir || "",
        "aria-label": "Model folder",
      });
      section.append(
        node("summary", {
          text: setup.model_loaded
            ? "Model ready · ONNX encoder + classifier"
            : "1. Load your model",
        }),
        node("div", { class: "fp-fieldrow" }, [
          path,
          button(
            setup.model_loaded ? "Reload model" : "Load model",
            () => send({ action: "load_model", path: path.value }),
            "fp-primary",
          ),
        ]),
        node("p", {
          class: "fp-help",
          text:
            setup.reference_message ||
            "Select the folder containing encoder.onnx, classifier.onnx and feature_schema.json.",
        }),
      );
      return section;
    }

    function csvSection() {
      const file = node("input", {
        type: "file",
        accept: ".csv,text/csv",
        "aria-label": "Upload CSV",
      });
      file.addEventListener("change", async () => {
        if (localBusy || !file.files.length) return;
        const chosen = file.files[0];
        try {
          send({ action: "csv", name: chosen.name, text: await chosen.text() });
        } catch (error) {
          showError(error.message);
        }
      });

      const path = node("input", {
        type: "text",
        placeholder: "/path/to/your/protacs.csv",
        "aria-label": "CSV file path",
      });
      const loadPath = () => send({ action: "csv", path: path.value });
      path.addEventListener("keydown", (event) => {
        if (event.key === "Enter") loadPath();
      });

      return node("div", { class: "fp-inputs" }, [
        node("label", { class: "fp-upload" }, [
          node("strong", { text: "Upload a CSV" }),
          file,
        ]),
        node("span", { class: "fp-or", text: "or" }),
        node("div", { class: "fp-path" }, [
          node("label", { text: "CSV path on this computer" }),
          node("div", { class: "fp-fieldrow" }, [
            path,
            button("Load CSV", loadPath),
          ]),
        ]),
      ]);
    }

    function columnSection(setup) {
      const select = node("select", { "aria-label": "SMILES column" });
      for (const column of setup.columns) {
        select.append(node("option", { value: column, text: column }));
      }
      select.value = setup.default_column;

      const start = button(
        setup.model_loaded ? "Start / resume this CSV" : "Load model first",
        () => {
          manual.clear();
          send({ action: "start", column: select.value });
        },
        "fp-primary",
      );
      start.title = setup.model_loaded
        ? "Start reviewing this CSV"
        : "Click Load model in the section above.";
      disableIf(start, !setup.model_loaded);

      const section = [
        node("div", { class: "fp-columnrow" }, [
          node("span", {
            text: `${setup.csv_name} · ${setup.csv_rows.toLocaleString()} rows`,
          }),
          node("label", {}, [node("span", { text: "SMILES column" }), select]),
          start,
        ]),
      ];
      if (!setup.model_loaded) {
        section.push(
          node("p", {
            class: "fp-help",
            text: "Your CSV is ready. Click Load model above to enable Start / resume; predictions have not started.",
          }),
        );
      }
      return section;
    }

    // ---- Summary, page navigation and export ----------------------------

    // True while a row has its first junction bond picked but not the second.
    function pickInProgress() {
      return [...manual.values()].some((edit) => edit.cuts.length === 1);
    }

    function nextPage() {
      if (pickInProgress()) {
        showError(
          "Finish selecting the two junction bonds, or cancel manual selection, before approving this page.",
        );
        return;
      }
      manual.clear();
      send({ action: "next" });
    }

    function approveAll() {
      if (pickInProgress()) {
        showError("Complete or cancel the unfinished manual selection first.");
        return;
      }
      send({ action: "approve_all" });
    }

    // Page controls.  The copy above the rows also carries the bulk actions.
    function navigation(overview, withBulkActions) {
      const previous = button("← Previous 10", () => {
        manual.clear();
        send({ action: "previous" });
      });
      const next = button(
        overview.page + 1 < overview.pages
          ? "Approve page & next 10 →"
          : "Approve last page ✓",
        nextPage,
        "fp-primary",
      );
      next.title = overview.page_ready
        ? "Approve the valid rows on this page."
        : "Available when this page finishes predicting.";
      const controls = node("div", { class: "fp-nav" }, [
        disableIf(previous, overview.page === 0),
        node("span", {
          class: "fp-page",
          text: `Page ${overview.page + 1} of ${overview.pages}`,
        }),
        disableIf(next, !overview.page_ready),
      ]);
      const wrap = node("div", { class: "fp-navwrap" }, [controls]);
      if (!withBulkActions) return wrap;

      const all = button("Approve all selections", approveAll);
      all.title =
        "All rows in this CSV. Keeps your choices and uses rank 1 for rows not yet reviewed.";
      const download = button(
        "Download approved CSV",
        () => send({ action: "export", approved_only: true }),
        "fp-download",
      );
      const exportAll = button(
        "Export all rows + status",
        () => send({ action: "export", approved_only: false }),
        "fp-link",
      );
      wrap.append(
        node("div", { class: "fp-export" }, [
          all,
          disableIf(download, !overview.counts.approved),
          exportAll,
        ]),
      );
      return wrap;
    }

    function renderOverview() {
      const overview = model.get("overview") || {};
      summary.replaceChildren();
      toolbar.replaceChildren();
      bottom.replaceChildren();
      if (!overview.counts) return;

      const counts = overview.counts;
      let tally =
        `${counts.approved.toLocaleString()} approved / ${counts.total.toLocaleString()} rows` +
        ` · ${counts.processed.toLocaleString()} processed`;
      if (counts.errors) {
        tally += ` · ${counts.errors.toLocaleString()} need attention`;
      }
      summary.append(
        node("div", {}, [
          node("h2", { text: overview.name }),
          node("span", {
            class: "fp-help",
            text: `SMILES: ${overview.column} · ${counts.total.toLocaleString()} input rows`,
          }),
        ]),
        node("div", { class: "fp-counts", text: tally }),
      );
      toolbar.append(
        navigation(overview, true),
        node("p", {
          class: "fp-help",
          text:
            "Predictions are saved in the background. " +
            "Approve all keeps your choices and uses rank 1 for unreviewed rows. " +
            "Invalid rows are excluded from the approved CSV. " +
            "Keep the computer awake and this tab and the launch window open; " +
            "processing pauses during sleep.",
        }),
      );
      bottom.append(
        navigation(overview, false),
        node("details", { class: "fp-save" }, [
          node("summary", { text: "Review is saved on this computer" }),
          node("code", { text: overview.save_path }),
        ]),
      );

      // Return to the top of the rows when another page is shown.
      const pageKey = `${overview.key}:${overview.page}`;
      if (lastPage !== null && pageKey !== lastPage) {
        summary.scrollIntoView({ behavior: "smooth", block: "start" });
      }
      lastPage = pageKey;
      updateControls();
    }

    // ---- Rows -----------------------------------------------------------

    function legend() {
      return node(
        "div",
        { class: "fp-key" },
        LEGEND.map(([name, color]) =>
          node("span", {}, [
            node("i", { style: `background:${color}` }),
            document.createTextNode(name),
          ]),
        ),
      );
    }

    // The large drawing of the selected decomposition.
    function mainDrawing(row, selected) {
      // A selection outside the ranked list arrives with its own drawing;
      // otherwise the drawing of the matching prediction is reused.
      const drawing =
        selected.drawing ||
        row.predictions.find((candidate) => samePair(candidate, selected))
          .drawing;
      const box = node("div", { class: "fp-drawing", "data-main": row.index });
      box.innerHTML = drawing.svg;
      const svg = box.querySelector("svg");
      svg.setAttribute("role", "img");
      svg.setAttribute(
        "aria-label",
        `Selected decomposition for row ${row.row_number}`,
      );
      svg.addEventListener("dragstart", (event) => event.preventDefault());
      const editing = manual.get(row.index);
      if (editing) addBondTargets(svg, drawing.segments, row, editing);
      return box;
    }

    // Lay an invisible, clickable line over every non-ring bond of a drawing.
    // The second bond picked completes the choice and is sent to Python.
    function addBondTargets(svg, segments, row, editing) {
      svg.setAttribute("role", "group");
      svg.setAttribute("aria-label", "Select junction bonds");
      const overlays = document.createElementNS(SVG_NS, "g");
      svg.append(overlays);
      for (const segment of segments.filter((s) => !s.ring)) {
        const line = document.createElementNS(SVG_NS, "line");
        // Stop short of the atoms so the targets of neighboring bonds do not
        // overlap.
        const dx = segment.x2 - segment.x1;
        const dy = segment.y2 - segment.y1;
        const attributes = {
          x1: segment.x1 + 0.17 * dx,
          y1: segment.y1 + 0.17 * dy,
          x2: segment.x2 - 0.17 * dx,
          y2: segment.y2 - 0.17 * dy,
          "stroke-width": 20,
          "stroke-linecap": "round",
          tabindex: 0,
          role: "button",
          "aria-label": `Select bond ${segment.id}`,
          "data-bond": segment.id,
          class: "fp-bond-hit",
        };
        for (const [name, value] of Object.entries(attributes)) {
          line.setAttribute(name, value);
        }
        if (editing.cuts.includes(segment.id)) {
          line.classList.add("fp-bond-picked");
        }

        const pick = () => {
          if (localBusy || bulk) return;
          if (editing.cuts.includes(segment.id)) {
            // Clicking a picked bond again starts over.
            editing.cuts = [];
            renderRow(row);
            return;
          }
          editing.cuts.push(segment.id);
          if (editing.cuts.length === 2) {
            send({
              action: "manual",
              index: row.index,
              pair: [...editing.cuts],
            });
          }
          renderRow(row);
        };
        line.addEventListener("click", (event) => {
          event.stopPropagation();
          pick();
        });
        line.addEventListener("keydown", (event) => {
          if (event.key === "Enter" || event.key === " ") {
            event.preventDefault();
            pick();
          }
        });

        const tip = document.createElementNS(SVG_NS, "title");
        tip.textContent = `Bond ${segment.id}: click to select`;
        line.append(tip);
        overlays.append(line);
      }
    }

    // Left half of a row: the selected decomposition and its actions.
    function selectionPanel(row) {
      const selected = row.selected;
      const editing = manual.get(row.index);
      const panel = node("div", { class: "fp-left" });

      let heading = `Selected prediction · rank ${selected.rank}`;
      if (editing) heading = "Choose your junctions";
      else if (row.selection_source === "manual") heading = "Manual selection";
      panel.append(node("strong", { text: heading }));
      if (editing) {
        panel.append(
          node("p", {
            class: "fp-manual-help",
            text:
              pickingHint(editing.cuts) +
              " Hover over a non-ring bond to highlight it.",
          }),
        );
      } else {
        panel.append(
          node("p", {
            class: "fp-help",
            text: `Warhead–linker bond ${selected.bond_pair[0]} · Linker–E3 bond ${selected.bond_pair[1]}`,
          }),
        );
      }
      panel.append(mainDrawing(row, selected), legend());

      const actions = node("div", { class: "fp-rowactions" });
      if (editing) {
        actions.append(
          button("Cancel manual selection", () => {
            manual.delete(row.index);
            renderRow(row);
          }),
          button("Clear chosen bonds", () => {
            manual.set(row.index, { cuts: [] });
            renderRow(row);
          }),
        );
      } else {
        actions.append(
          button(
            row.approved ? "Approved ✓" : "Approve selection",
            () => send({ action: "approve", index: row.index }),
            "fp-primary",
          ),
          button("Choose bonds manually", () => {
            manual.set(row.index, { cuts: [] });
            renderRow(row);
          }),
          button(
            "Swap outer roles",
            () =>
              send({
                action: "manual",
                index: row.index,
                pair: [...selected.bond_pair].reverse(),
              }),
            "fp-link",
          ),
        );
      }
      panel.append(actions);

      const notes = node("textarea", {
        placeholder: "Optional review notes",
        "aria-label": `Notes for row ${row.row_number}`,
        rows: 2,
      });
      notes.value = row.notes || "";
      // Notes skip send(): the change event usually fires because the user
      // clicked another control, and that click must still go through.
      notes.addEventListener("change", () => {
        model.send({ action: "notes", index: row.index, text: notes.value });
      });
      panel.append(notes);
      return panel;
    }

    // Right half of a row: the model's ranked candidates as clickable tiles.
    function recommendations(row) {
      const tiles = node("div", { class: "fp-alternatives" });
      for (const candidate of row.predictions) {
        const isSelected = samePair(candidate, row.selected);
        const tile = button(
          "",
          () => {
            manual.delete(row.index);
            send({ action: "select", index: row.index, rank: candidate.rank });
            // Show the choice straight away; the saved row follows as a patch.
            renderRow({
              ...row,
              selected: candidate,
              selection_source: "model",
              approved: false,
            });
          },
          "fp-candidate" + (isSelected ? " fp-selected" : ""),
        );
        tile.setAttribute(
          "aria-label",
          `Select rank ${candidate.rank} for row ${row.row_number}`,
        );
        tile.setAttribute("aria-pressed", String(isSelected));
        const image = node("div", { class: "fp-thumbnail" });
        image.innerHTML = candidate.drawing.svg;
        image.setAttribute("aria-hidden", "true");
        tile.append(
          node("span", {
            class: "fp-rank",
            text: `Rank ${candidate.rank}${isSelected ? " · selected" : ""}`,
          }),
          image,
        );
        tiles.append(tile);
      }
      return node("div", { class: "fp-right" }, [
        node("h4", { text: "Recommendations" }),
        node("p", {
          class: "fp-help",
          text: "Click a structure to enlarge it and save your choice.",
        }),
        tiles,
      ]);
    }

    function renderRow(row) {
      drawn.set(row.index, row);
      const card = node("article", { class: "fp-card", "data-row": row.index });
      const old = rowsHost.querySelector(`[data-row="${row.index}"]`);
      if (old) old.replaceWith(card);
      else rowsHost.append(card);

      const label = node("h3", { text: `Row ${row.row_number}` });
      if (row.status === "pending") {
        card.append(
          label,
          node("p", { class: "fp-help", text: "Waiting for prediction…" }),
        );
        return;
      }
      if (row.status === "error") {
        card.append(
          label,
          node("p", { class: "fp-error", text: row.error }),
          node("code", { text: row.smiles }),
        );
        return;
      }
      card.append(
        node("div", { class: "fp-cardhead" }, [
          label,
          node("span", {
            class: "fp-badge " + (row.approved ? "fp-approved" : ""),
            text: row.approved
              ? "Approved · saved"
              : "Awaiting approval · saved",
          }),
        ]),
        node("div", { class: "fp-pair" }, [
          selectionPanel(row),
          recommendations(row),
        ]),
        node("details", { class: "fp-details" }, [
          node("summary", { text: "Input SMILES & prediction details" }),
          node("code", { text: row.smiles }),
          node("p", {
            class: "fp-help",
            text:
              `${row.number_candidates.toLocaleString()} candidates scored. ` +
              `Selected logit: ${row.selected.logit.toFixed(4)}. ` +
              "Scores are not probabilities. " +
              "Atom/bond indices refer to this input SMILES (zero-based).",
          }),
        ]),
      );
      updateControls();
    }

    function renderRows() {
      const rows = model.get("rows") || [];
      const samePage =
        rows.length === drawn.size && rows.every((row) => drawn.has(row.index));
      if (!samePage) {
        rowsHost.replaceChildren();
        drawn.clear();
      }
      for (const row of rows) {
        if (
          !samePage ||
          JSON.stringify(drawn.get(row.index)) !== JSON.stringify(row)
        ) {
          renderRow(row);
        }
      }
    }

    function patchRow() {
      const patch = model.get("row_patch");
      if (!patch || !patch.row || !drawn.has(patch.row.index)) return;
      // A saved row is Python's answer to a completed two-bond pick.
      if (manual.get(patch.row.index)?.cuts.length === 2) {
        manual.delete(patch.row.index);
      }
      renderRow(patch.row);
    }

    // ---- Export ---------------------------------------------------------

    function saveDownload() {
      const file = model.get("download");
      if (!file?.sequence || file.sequence === lastDownload) return;
      lastDownload = file.sequence;
      const bytes = Uint8Array.from(atob(file.base64), (char) =>
        char.charCodeAt(0),
      );
      const url = URL.createObjectURL(
        new Blob([bytes], { type: "text/csv;charset=utf-8" }),
      );
      const link = node("a", { href: url, download: file.name });
      document.body.append(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 10000);
    }

    // ---- Wiring ---------------------------------------------------------

    const handlers = {
      setup: renderSetup,
      overview: renderOverview,
      rows: renderRows,
      row_patch: patchRow,
      status: renderStatus,
      progress: renderProgress,
      download: saveDownload,
    };
    for (const [name, handler] of Object.entries(handlers)) {
      model.on(`change:${name}`, handler);
    }
    renderSetup();
    renderOverview();
    renderRows();
    renderStatus();
    renderProgress();

    // The page can miss updates while the computer sleeps or the tab is in the
    // background, so ask Python to send everything again when it returns.
    let syncedAt = -Infinity;
    const sync = () => {
      if (document.hidden || Date.now() - syncedAt < 1200) return;
      syncedAt = Date.now();
      model.send({ action: "sync" });
    };
    window.addEventListener("focus", sync);
    window.addEventListener("pageshow", sync);
    document.addEventListener("visibilitychange", sync);
    sync();

    return () => {
      for (const [name, handler] of Object.entries(handlers)) {
        model.off(`change:${name}`, handler);
      }
      window.removeEventListener("focus", sync);
      window.removeEventListener("pageshow", sync);
      document.removeEventListener("visibilitychange", sync);
    };
  },
};
