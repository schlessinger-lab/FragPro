# FragPro

FragPro labels the atoms of a PROTAC as warhead, linker or E3 ligase ligand,
starting from the SMILES of the intact molecule. This repository contains the
trained model and a small review app built around it. You load a CSV of
PROTACs, look through the decompositions the model ranks highest for each row,
correct any of them by clicking the two junction bonds yourself, and export the
approved fragments.

The app runs in your browser but the work is done by a Python process on your
own computer. Molecules are not uploaded to a prediction service.

![Review screen: the selected decomposition next to the model's ranked alternatives](docs/screenshot.png)

## Getting started

You need [Miniconda](https://www.anaconda.com/docs/getting-started/miniconda/install)
(or Anaconda) and an internet connection for the first launch.

1. Download the repository with **Code → Download ZIP** and extract it. The
   commands below assume the extracted folder is called `FragPro_Review` and
   sits in your Downloads folder. GitHub names the folder after the repository
   and branch, so rename it or adjust the path.
2. Start the app:
   - **macOS**, in Terminal:
     `bash "$HOME/Downloads/FragPro_Review/Start_FragPro_Mac.command"`
   - **Windows**: double-click `Start_FragPro_Windows.bat`
   - **Linux**, in a terminal:
     `bash "$HOME/Downloads/FragPro_Review/Start_FragPro_Linux.sh"`

   The first launch creates a private Python 3.12 environment in `.runtime/`
   inside the folder and installs the packages listed in `requirements.txt`,
   which takes a few minutes. Later launches reuse it.

3. FragPro opens in your browser. Keep the terminal window open while you work
   and press Ctrl+C in it when you are done.

`START_HERE.html`, included in the download, is the full user guide. It also
covers long runs, what to do after the computer has been asleep, backing up
reviews and removing the app.

## Reviewing a file

1. Click **Load model**. The model shipped in `model/` is preselected.
2. Upload a CSV or enter its path. If exactly one column is named `SMILES`
   (any capitalization) the review starts by itself; otherwise choose the
   column and click **Start / resume this CSV**.
3. Rows are predicted in the background and shown ten to a page. For each
   row the selected decomposition is drawn large, with the six best-scoring
   candidates beside it. Click a candidate to select it, or use **Choose bonds
   manually** and click the warhead–linker bond followed by the linker–E3 bond.
4. Approve rows one at a time, a page at a time, or all at once. **Approve all
   selections** keeps the choices you made and takes the top-ranked candidate
   for every row you have not looked at.
5. **Download approved CSV** exports the approved rows.

Everything is saved as you go, so a review can be closed and resumed later.

## Input

A CSV file with a header row and one column of SMILES. Each SMILES has to be
the complete PROTAC as a single molecule, without salts or other components
and without attachment-point (`*`) atoms. Rows that cannot be processed are
reported with the reason and left out of the approved export; they do not
affect the other rows.

## Output

The export keeps the columns of the input file and adds the following.

| Column | Content |
| --- | --- |
| `fragpro_row_number` | Row number in the input file, starting at 1 |
| `fragpro_input_smiles` | The SMILES that was used |
| `fragpro_review_status` | `approved`, `awaiting_approval`, `error` or `pending` |
| `fragpro_selection_source` | `model` if a ranked candidate was chosen, `manual` if the bonds were chosen by hand |
| `fragpro_rank` | Rank of the selected decomposition among the model's top six (1 is best); empty if it is not one of them |
| `fragpro_logit` | Model score of the selected decomposition. Scores are logits, not probabilities |
| `fragpro_warhead_linker_bond_index` | Bond cut between warhead and linker |
| `fragpro_e3_linker_bond_index` | Bond cut between linker and E3 ligand |
| `fragpro_junction_endpoints` | The four atoms at the two cuts: warhead side, linker side, linker side, E3 side |
| `fragpro_warhead_atoms`, `fragpro_linker_atoms`, `fragpro_e3_ligand_atoms` | Atom indices of each part |
| `fragpro_warhead_smiles`, `fragpro_linker_smiles`, `fragpro_e3_ligand_smiles` | SMILES of each part. `[1*]` marks the warhead–linker junction and `[2*]` the linker–E3 junction |
| `fragpro_notes` | Your review notes |
| `fragpro_error` | Why a row could not be processed |
| `fragpro_model_sha256` | Fingerprint of the model files that produced the row |

Atom and bond indices are zero-based and refer to the input SMILES as RDKit
reads it. **Download approved CSV** contains the approved rows only; **Export
all rows + status** contains every row of the input.

## How it works

Cutting two non-ring bonds of a PROTAC leaves three pieces. The piece that
touches both cuts is the linker, and the order of the two bonds decides which
of the outer pieces is the warhead and which the E3 ligand. Every ordered pair
of non-ring bonds is therefore one candidate decomposition.

A graph neural network (`model/encoder.onnx`) computes an embedding for each
atom, once per molecule. For every candidate, the embeddings are pooled over
each of the three pieces and combined with the embeddings of the four junction
atoms, the features of the two cut bonds and the sizes of the pieces. A
classifier (`model/classifier.onnx`) turns that vector into a score, and the
candidates are ranked by it. Inference runs on the CPU with ONNX Runtime.

## Using the model from Python

The app's modules can be used without the interface. From the project folder,
with the packages from `requirements.txt` installed (the `.runtime` environment
has them after the first launch):

```python
from fragpro_app.chemistry import fragment_smiles, parse_molecule
from fragpro_app.engine import Predictor

predictor = Predictor("model")
result = predictor.predict(smiles)  # smiles: the intact PROTAC
best = result["predictions"][0]

best["warhead_atoms"], best["linker_atoms"], best["e3_ligand_atoms"]
fragment_smiles(parse_molecule(smiles), best)
```

`result["predictions"]` holds the six best candidates in rank order.

## Repository layout

```
START_HERE.html             user guide; open it in a browser
Start_FragPro_Mac.command   start scripts: create the private environment
Start_FragPro_Windows.bat     and run launch.py
Start_FragPro_Linux.sh
launch.py                   installs requirements.txt once, starts the app
app.py                      marimo entry point
requirements.txt            pinned Python packages
fragpro_app/
    chemistry.py            SMILES parsing, model features, candidates, drawings
    engine.py               ONNX inference and ranking
    review.py               saved review sessions (SQLite) and CSV export
    widget.py               the review widget, Python side
    view.js, view.css       the review widget, browser side
model/
    encoder.onnx            atom embeddings
    classifier.onnx         candidate scores
    feature_schema.json     atom-feature layout the model expects
```

Running the app adds two folders that are not part of the repository:
`.runtime/` (the Python environment) and `reviews/` (saved sessions, including
a copy of every CSV you loaded). Both are listed in `.gitignore`.
