"""Molecules for FragPro: parsing, model features, decompositions and drawings.

A PROTAC is decomposed by cutting two acyclic bonds, which leaves three
connected pieces.  The piece that touches both cuts is the linker, the piece on
the first cut is the warhead and the piece on the second cut is the E3 ligand.
A pair of cut bonds together with the atoms of the three pieces is called a
*candidate* throughout the app.

Atom and bond numbers are always RDKit indices (zero-based) of the molecule as
parsed from the input SMILES.
"""

from itertools import combinations

import numpy as np
from rdkit import Chem
from rdkit.Chem import rdDepictor
from rdkit.Chem.Draw import rdMolDraw2D

ROLES = ("warhead_atoms", "linker_atoms", "e3_ligand_atoms")

# Name of the atom-feature layout the model was trained with.  It has to match
# "version" in the model folder's feature_schema.json.
SCHEMA_VERSION = "element-degree-hydrogen-charge-hybridization-aromatic-ring-v1"

HYBRIDIZATIONS = (
    Chem.HybridizationType.S,
    Chem.HybridizationType.SP,
    Chem.HybridizationType.SP2,
    Chem.HybridizationType.SP3,
    Chem.HybridizationType.SP3D,
    Chem.HybridizationType.SP3D2,
)
BOND_TYPES = (
    Chem.BondType.SINGLE,
    Chem.BondType.DOUBLE,
    Chem.BondType.TRIPLE,
    Chem.BondType.AROMATIC,
)
# Bond type one-hot plus "other", conjugated flag, ring flag.
BOND_FEATURE_COUNT = len(BOND_TYPES) + 3

DRAWING_SIZE = (1000, 460)


def _rgb(color):
    """Convert '#RRGGBB' to the 0-1 RGB tuple RDKit expects."""
    return tuple(int(color[i : i + 2], 16) / 255 for i in (1, 3, 5))


# The legend in view.js shows the same colors.
ROLE_COLORS = {
    "warhead_atoms": _rgb("#7B2C91"),
    "linker_atoms": _rgb("#A6ADB8"),
    "e3_ligand_atoms": _rgb("#00A6C8"),
}
JUNCTION_COLOR = _rgb("#D9438D")


def parse_molecule(smiles):
    """Parse the SMILES of one intact PROTAC.

    Raises ValueError for text RDKit cannot parse, for salts and mixtures, and
    for fragments that still carry dummy attachment atoms.
    """
    mol = Chem.MolFromSmiles(str(smiles).strip())
    if mol is None or not mol.GetNumAtoms():
        raise ValueError("The SMILES could not be parsed.")
    if len(Chem.GetMolFrags(mol)) != 1:
        raise ValueError(
            "Use a single connected molecule; salts/disconnected fragments are not supported."
        )
    if any(atom.GetAtomicNum() == 0 for atom in mol.GetAtoms()):
        raise ValueError("Supply the intact PROTAC, without dummy attachment atoms.")
    return mol


def one_hot(value, choices):
    """One-hot encode ``value`` over ``choices``; the last slot means "other"."""
    vector = [0] * (len(choices) + 1)
    vector[choices.index(value) if value in choices else -1] = 1
    return vector


def atom_features(atom, atomic_numbers):
    """Feature vector of one atom.

    Layout: element one-hot over the schema's atomic numbers, degree, hydrogen
    count, formal charge, hybridization one-hot, aromatic flag, ring flag.
    """
    return [
        *one_hot(atom.GetAtomicNum(), atomic_numbers),
        atom.GetDegree(),
        atom.GetTotalNumHs(includeNeighbors=True),
        atom.GetFormalCharge(),
        *one_hot(atom.GetHybridization(), HYBRIDIZATIONS),
        int(atom.GetIsAromatic()),
        int(atom.IsInRing()),
    ]


def bond_features(bond):
    """Feature vector of one bond: type one-hot, conjugated flag, ring flag."""
    return [
        *one_hot(bond.GetBondType(), BOND_TYPES),
        int(bond.GetIsConjugated()),
        int(bond.IsInRing()),
    ]


def encoder_inputs(mol, schema):
    """Build the encoder's input arrays for a molecule.

    Every bond becomes two directed edges, one per direction.  ``receivers`` is
    an atoms x edges matrix holding a 1 where an edge points at an atom; the
    encoder multiplies by it to sum the messages arriving at each atom.

    Returns the input dictionary and the bond feature table (one row per bond,
    in bond-index order), which is needed again to describe candidates.
    """
    atomic_numbers = [int(number) for number in schema["atomic_numbers"]]
    atoms = np.asarray(
        [atom_features(atom, atomic_numbers) for atom in mol.GetAtoms()],
        dtype=np.float32,
    )
    bond_table = np.asarray(
        [bond_features(bond) for bond in mol.GetBonds()], dtype=np.float32
    ).reshape(-1, BOND_FEATURE_COUNT)

    sources, targets = [], []
    for bond in mol.GetBonds():
        begin, end = bond.GetBeginAtomIdx(), bond.GetEndAtomIdx()
        sources += [begin, end]
        targets += [end, begin]
    receivers = np.zeros((mol.GetNumAtoms(), len(sources)), dtype=np.float32)
    receivers[targets, np.arange(len(sources))] = 1

    inputs = {
        "atom_features": atoms,
        "source_atoms": np.asarray(sources, dtype=np.int64),
        "bond_features": np.repeat(bond_table, 2, axis=0),
        "receivers": receivers,
    }
    return inputs, bond_table


def candidate_from_pair(mol, pair):
    """Describe the decomposition obtained by cutting two bonds.

    ``pair`` is (warhead-linker bond, linker-E3 bond).  The result lists the
    atoms of each piece, the four junction atoms in the order warhead side,
    linker side, linker side, E3 side, and the three piece sizes.

    Raises ValueError unless the pair is two different acyclic bonds.
    """
    pair = tuple(int(index) for index in pair)
    if len(pair) != 2 or pair[0] == pair[1]:
        raise ValueError("Choose two different junction bonds.")
    if any(index < 0 or index >= mol.GetNumBonds() for index in pair):
        raise ValueError("A selected bond is not in this molecule.")
    bonds = [mol.GetBondWithIdx(index) for index in pair]
    if any(bond.IsInRing() for bond in bonds):
        raise ValueError("Choose non-ring bonds to produce three connected fragments.")

    endpoints = [(bond.GetBeginAtomIdx(), bond.GetEndAtomIdx()) for bond in bonds]
    cut = Chem.RWMol(mol)
    for begin, end in endpoints:
        cut.RemoveBond(begin, end)
    fragments = Chem.GetMolFrags(cut, asMols=False)
    if len(fragments) != 3:
        raise ValueError("The two cuts must produce three connected fragments.")

    roles = {}
    for fragment in fragments:
        on_first_cut = bool(set(fragment).intersection(endpoints[0]))
        on_second_cut = bool(set(fragment).intersection(endpoints[1]))
        if on_first_cut and on_second_cut:
            role = "linker_atoms"
        elif on_first_cut:
            role = "warhead_atoms"
        else:
            role = "e3_ligand_atoms"
        roles[role] = list(fragment)

    # Order the atoms of each junction from the warhead towards the E3 ligand
    # (False sorts before True).
    first = sorted(endpoints[0], key=lambda atom: atom not in roles["warhead_atoms"])
    second = sorted(endpoints[1], key=lambda atom: atom not in roles["linker_atoms"])
    return {
        "bond_pair": list(pair),
        **roles,
        "junction_endpoints": first + second,
        "fragment_atom_counts": [len(roles[role]) for role in ROLES],
    }


def iter_candidates(mol):
    """Yield every candidate of a molecule.

    Each pair of acyclic bonds appears twice, once for each way of assigning
    the two outer pieces to warhead and E3 ligand.
    """
    acyclic = [bond.GetIdx() for bond in mol.GetBonds() if not bond.IsInRing()]
    for first, second in combinations(acyclic, 2):
        candidate = candidate_from_pair(mol, (first, second))
        yield candidate
        yield {
            "bond_pair": [second, first],
            "warhead_atoms": candidate["e3_ligand_atoms"],
            "linker_atoms": candidate["linker_atoms"],
            "e3_ligand_atoms": candidate["warhead_atoms"],
            "junction_endpoints": list(reversed(candidate["junction_endpoints"])),
            "fragment_atom_counts": list(reversed(candidate["fragment_atom_counts"])),
        }


def describe_candidate(embeddings, candidate, bond_table):
    """Assemble the classifier's input vector for one candidate.

    Concatenates, in this order: the sum and the mean of the atom embeddings of
    warhead, linker and E3 ligand; the embeddings of the four junction atoms;
    the features of the two cut bonds; the three piece sizes.
    """
    parts = []
    for role in ROLES:
        rows = embeddings[candidate[role]]
        parts += [rows.sum(axis=0), rows.mean(axis=0)]
    parts += [
        embeddings[candidate["junction_endpoints"]].reshape(-1),
        bond_table[candidate["bond_pair"]].reshape(-1),
        np.asarray(candidate["fragment_atom_counts"], dtype=np.float32),
    ]
    return np.concatenate(parts).astype(np.float32, copy=False)


def fragment_smiles(mol, candidate):
    """Return the SMILES of the three pieces of a candidate.

    Dummy atoms mark where the pieces were joined: ``[1*]`` at the
    warhead-linker junction and ``[2*]`` at the linker-E3 junction.
    """
    atom_count = mol.GetNumAtoms()
    cut = Chem.FragmentOnBonds(
        mol, candidate["bond_pair"], addDummies=True, dummyLabels=[(1, 1), (2, 2)]
    )
    groups = Chem.GetMolFrags(cut, asMols=False)
    fragments = Chem.GetMolFrags(cut, asMols=True, sanitizeFrags=True)
    smiles = {}
    for indices, fragment in zip(groups, fragments):
        # The dummy atoms were appended after the molecule's own atoms.
        own_atoms = {index for index in indices if index < atom_count}
        role = next(role for role in ROLES if own_atoms == set(candidate[role]))
        smiles[role.replace("_atoms", "_smiles")] = Chem.MolToSmiles(fragment)
    return smiles


def draw(mol, candidate=None):
    """Render a molecule as SVG, coloring the pieces of ``candidate`` if given.

    Returns ``{"svg": ..., "segments": [...]}``.  A segment holds the drawing
    coordinates of one bond; the browser uses them to lay click targets over
    the bonds when junctions are chosen by hand.
    """
    # The layout is computed from the molecule alone, so the picture stays put
    # when a different candidate is highlighted.
    display_mol = Chem.Mol(mol)
    rdDepictor.Compute2DCoords(display_mol, canonOrient=True)
    display_mol = rdMolDraw2D.PrepareMolForDrawing(display_mol, addChiralHs=False)
    drawer = rdMolDraw2D.MolDraw2DSVG(*DRAWING_SIZE)
    options = drawer.drawOptions()
    options.prepareMolsBeforeDrawing = False
    options.useBWAtomPalette()
    options.padding = 0.045
    options.bondLineWidth = 1.8
    options.highlightBondWidthMultiplier = 8

    atom_colors, bond_colors = {}, {}
    if candidate:
        for role, color in ROLE_COLORS.items():
            atom_colors.update({int(atom): color for atom in candidate[role]})
        for bond in display_mol.GetBonds():
            begin, end = bond.GetBeginAtomIdx(), bond.GetEndAtomIdx()
            if atom_colors[begin] == atom_colors[end]:
                bond_colors[bond.GetIdx()] = atom_colors[begin]
        bond_colors.update(dict.fromkeys(candidate["bond_pair"], JUNCTION_COLOR))
    drawer.DrawMolecule(
        display_mol,
        highlightAtoms=list(atom_colors),
        highlightAtomColors=atom_colors,
        highlightBonds=list(bond_colors),
        highlightBondColors=bond_colors,
    )

    segments = []
    for bond in mol.GetBonds():
        begin = drawer.GetDrawCoords(bond.GetBeginAtomIdx())
        end = drawer.GetDrawCoords(bond.GetEndAtomIdx())
        segments.append(
            {
                "id": bond.GetIdx(),
                "ring": bool(bond.IsInRing()),
                "x1": begin.x,
                "y1": begin.y,
                "x2": end.x,
                "y2": end.y,
            }
        )
    drawer.FinishDrawing()
    svg = drawer.GetDrawingText()
    return {"svg": svg[svg.index("<svg") :], "segments": segments}
