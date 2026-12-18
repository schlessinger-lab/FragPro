"""CPU inference with the ONNX encoder and classifier."""

import hashlib
import json
from itertools import islice
from pathlib import Path

import numpy as np
import onnxruntime as ort

from .chemistry import (
    SCHEMA_VERSION,
    candidate_from_pair,
    describe_candidate,
    encoder_inputs,
    iter_candidates,
    parse_molecule,
)

ENCODER_INPUTS = {"atom_features", "source_atoms", "bond_features", "receivers"}
BATCH_SIZE = 256  # candidates scored per classifier call
TOP_K = 6  # ranked candidates kept for each molecule


def file_sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Predictor:
    """Ranks the candidate decompositions of a molecule.

    ``directory`` must hold ``encoder.onnx``, ``classifier.onnx`` and
    ``feature_schema.json``.  The encoder turns a molecule into one embedding
    per atom; the classifier scores a vector built from those embeddings for
    each candidate (see ``chemistry.describe_candidate``).

    ``fingerprint`` is a hash of the two model files and the schema.  Saved
    reviews record it, so results from different models are never mixed.
    """

    def __init__(self, directory):
        self.directory = Path(directory).expanduser().resolve()
        encoder_path = self.directory / "encoder.onnx"
        classifier_path = self.directory / "classifier.onnx"
        schema_path = self.directory / "feature_schema.json"
        if not schema_path.is_file() and (self.directory / "schema.json").is_file():
            schema_path = self.directory / "schema.json"
        missing = [
            path.name
            for path in (encoder_path, classifier_path, schema_path)
            if not path.is_file()
        ]
        if missing:
            raise FileNotFoundError(
                f"The model folder is missing {', '.join(missing)}: {self.directory}"
            )

        self.schema = json.loads(schema_path.read_text(encoding="utf-8"))
        if self.schema.get("version") != SCHEMA_VERSION:
            raise ValueError(
                "The feature schema is not the original FragPro atom-feature schema."
            )

        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        options.inter_op_num_threads = 1

        def load(path):
            return ort.InferenceSession(
                str(path), sess_options=options, providers=["CPUExecutionProvider"]
            )

        self.encoder = load(encoder_path)
        self.classifier = load(classifier_path)
        names = {node.name for node in self.encoder.get_inputs()}
        if names != ENCODER_INPUTS:
            raise ValueError(
                f"Unexpected encoder inputs: {sorted(names)}. Use the two exported ONNX files."
            )
        names = [node.name for node in self.classifier.get_inputs()]
        if names != ["candidate_vectors"]:
            raise ValueError("The classifier must accept candidate_vectors.")

        self.identity = {
            "encoder_sha256": file_sha256(encoder_path),
            "classifier_sha256": file_sha256(classifier_path),
            "feature_schema": self.schema,
        }
        identity_json = json.dumps(self.identity, sort_keys=True)
        self.fingerprint = hashlib.sha256(identity_json.encode()).hexdigest()
        self.reference_message = self.check_reference()

    def check_reference(self):
        """Compare the encoder with reference values exported alongside it.

        If the model folder contains ``encoder_reference.json`` (the encoder
        inputs and expected embeddings of one molecule), verify that this code
        builds the same features and that the ONNX encoder reproduces the
        embeddings.  Raises AssertionError on a mismatch and returns a short
        report otherwise.
        """
        path = self.directory / "encoder_reference.json"
        if not path.exists():
            return (
                "No encoder_reference.json provided; numerical reference check skipped."
            )
        reference = json.loads(path.read_text(encoding="utf-8"))
        inputs = {
            name: np.asarray(
                item["values"],
                dtype=np.int64 if name == "source_atoms" else np.float32,
            ).reshape(item["shape"])
            for name, item in reference["inputs"].items()
        }
        generated, _ = encoder_inputs(parse_molecule(reference["smiles"]), self.schema)
        for name in inputs:
            np.testing.assert_allclose(
                generated[name],
                inputs[name],
                rtol=0,
                atol=0,
                err_msg=f"Feature mismatch in {name}.",
            )
        actual = self.encoder.run(["atom_embeddings"], inputs)[0]
        expected = np.asarray(
            reference["expected_embeddings"]["values"], dtype=np.float32
        ).reshape(reference["expected_embeddings"]["shape"])
        np.testing.assert_allclose(
            actual,
            expected,
            rtol=1e-4,
            atol=1e-5,
            err_msg="Encoder differs from the Python export reference.",
        )
        difference = np.max(np.abs(actual - expected))
        return f"Encoder reference passed (maximum difference {difference:.2g})."

    def encode(self, mol):
        """Return the atom embeddings and the bond feature table of a molecule."""
        inputs, bond_table = encoder_inputs(mol, self.schema)
        embeddings = self.encoder.run(["atom_embeddings"], inputs)[0]
        return embeddings, bond_table

    def score(self, embeddings, candidates, bond_table):
        """Return one logit per candidate; higher logits rank first."""
        vectors = np.stack(
            [
                describe_candidate(embeddings, candidate, bond_table)
                for candidate in candidates
            ]
        )
        outputs = self.classifier.run(None, {"candidate_vectors": vectors})
        logits = outputs[0].reshape(-1)
        if not np.isfinite(logits).all():
            raise ValueError("The model returned a nonfinite score.")
        return logits

    def predict(self, smiles, stop=lambda: False):
        """Rank all candidate decompositions of one molecule.

        ``stop`` is called between batches; when it returns true the work is
        abandoned with InterruptedError.

        Returns the SMILES as given, the number of candidates scored, and the
        ``TOP_K`` best candidates, each with its ``logit`` and ``rank`` (1 is
        best).  Ties keep the order in which candidates were generated.
        """
        mol = parse_molecule(smiles)
        if sum(not bond.IsInRing() for bond in mol.GetBonds()) < 2:
            raise ValueError(
                "Fewer than two non-ring bonds: no three-fragment candidate can be generated."
            )
        embeddings, bond_table = self.encode(mol)
        candidates = iter_candidates(mol)
        best, total = [], 0
        while batch := list(islice(candidates, BATCH_SIZE)):
            if stop():
                raise InterruptedError(
                    "Processing stopped; completed rows have been saved."
                )
            logits = self.score(embeddings, batch, bond_table)
            best.extend(
                {**candidate, "logit": float(logit), "order": total + offset}
                for offset, (candidate, logit) in enumerate(zip(batch, logits))
            )
            best.sort(key=lambda candidate: (-candidate["logit"], candidate["order"]))
            best = best[:TOP_K]
            total += len(batch)
        for rank, candidate in enumerate(best, 1):
            candidate["rank"] = rank
            candidate.pop("order")
        return {"smiles": smiles, "number_candidates": total, "predictions": best}

    def manual(self, smiles, pair):
        """Score the candidate a user picked by hand; its ``rank`` is None."""
        mol = parse_molecule(smiles)
        candidate = candidate_from_pair(mol, pair)
        embeddings, bond_table = self.encode(mol)
        logit = self.score(embeddings, [candidate], bond_table)[0]
        candidate.update(logit=float(logit), rank=None)
        return candidate
