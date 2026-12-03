import csv
import importlib.util
import json
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("loro", ROOT / "eval" / "loro.py")
loro = importlib.util.module_from_spec(spec)
spec.loader.exec_module(loro)

RECORDS = [
    {"id": 1, "associations": {"freedom": ["Полёт", "ветер", "полет"], "death": ["конец"]}},
    {"id": 2, "associations": {"freedom": ["полет", "простор"], "death": ["конец", "тишина"]}},
    {"id": 3, "associations": {"freedom": ["ветер"], "death": ["конец"], "solitude": ["тишина"]}},
    {"id": 4, "associations": {"solitude": ["тишина", "пустота"], "nonsense": ["пустота"]}},
]


def test_fold_recomputes_counts_instead_of_dropping_pairs():
    _respondents, index = loro.load_corpus(RECORDS)
    assert index["полет"]["freedom"] == {1, 2}  # ё/е and per-respondent dedup

    items = {(i["term"], i["given"]): i for i in loro.fold_items(index, held_out=1)}
    # filter_respondent_id would drop these pairs: respondent 1 contributed to them.
    assert items[("полет", "freedom")]["respondent_count"] == 1
    assert items[("ветер", "freedom")]["respondent_count"] == 1
    assert items[("конец", "death")]["respondent_count"] == 2
    assert items[("конец", "death")]["cross_given_counts"] == {
        "freedom": 0, "nonsense": 0, "solitude": 0, "death": 2}

    items = {(i["term"], i["given"]): i for i in loro.fold_items(index, held_out=3)}
    assert items[("тишина", "solitude")]["respondent_count"] == 1
    assert items[("тишина", "solitude")]["given_share"] == 0.5
    assert items[("тишина", "death")]["given_share"] == 0.5
    items = {(i["term"], i["given"]): i for i in loro.fold_items(index, held_out=4)}
    assert ("пустота", "solitude") not in items and ("пустота", "nonsense") not in items
    assert items[("тишина", "death")]["given_share"] == 0.5


def test_lexical_r1_rows_and_csv(tmp_path):
    rows = loro.run_loro(RECORDS, loro.EvidenceWeightConfig(), lexical=True)
    keyed = {(r["respondent_id"], r["true_given"]): r for r in rows}
    # One row per respondent and stimulus with associations.
    assert set(keyed) == {(1, "freedom"), (1, "death"), (2, "freedom"), (2, "death"),
                          (3, "freedom"), (3, "death"), (3, "solitude"),
                          (4, "solitude"), (4, "nonsense")}
    assert set(keyed[(1, "death")]["scores"]) == set(loro.GIVENS)
    assert keyed[(1, "death")]["scores"]["death"] > 0
    assert keyed[(1, "death")]["scores"]["freedom"] == 0
    # "пустота" was given only by respondent 4: nothing left to match.
    assert all(v == 0 for v in keyed[(4, "nonsense")]["scores"].values())
    assert keyed[(4, "nonsense")]["primary"] is None

    out = tmp_path / "r1.csv"
    loro.write_csv(rows, out)
    with open(out, encoding="utf-8", newline="") as f:
        parsed = list(csv.DictReader(f))
    assert list(parsed[0]) == loro.CSV_FIELDS
    assert json.loads(parsed[0]["scores"]) == rows[0]["scores"]
    with pytest.raises(FileExistsError):
        loro.write_csv(rows, out)


class FakeModel:
    VECTORS = {"полет": [1, 0, 0, 0], "ветер": [0.9, 0.1, 0, 0], "простор": [0.8, 0.2, 0, 0],
               "конец": [0, 0, 0, 1], "тишина": [0, 0, 1, 0.2], "пустота": [0, 1, 0.3, 0]}

    def __init__(self):
        self.calls = []

    def encode(self, texts, **kwargs):
        self.calls.append(list(texts))
        out = np.array([self.VECTORS[t] for t in texts], dtype=np.float32)
        return out / np.linalg.norm(out, axis=1, keepdims=True)

    def get_sentence_embedding_dimension(self):
        return 4


def test_semantic_mode_uses_in_memory_qdrant_and_caches_embeddings():
    model = FakeModel()
    rows = loro.run_loro(RECORDS, loro.EvidenceWeightConfig(), embedder=model, n_results=10)
    keyed = {(r["respondent_id"], r["true_given"]): r for r in rows}
    assert keyed[(1, "freedom")]["primary"] == "freedom"
    assert keyed[(2, "death")]["scores"]["death"] > 0
    # Every distinct term is encoded exactly once across all folds.
    encoded = [t for call in model.calls for t in call]
    assert sorted(encoded) == sorted(FakeModel.VECTORS)


def test_cli_refuses_to_overwrite(tmp_path):
    dataset = tmp_path / "dataset.json"
    dataset.write_text(json.dumps(RECORDS, ensure_ascii=False), encoding="utf-8")
    out = tmp_path / "out.csv"
    assert loro.main(["--dataset", str(dataset), "--output", str(out), "--lexical",
                      "--margin", "0.1"]) == 0
    assert out.read_text(encoding="utf-8").startswith(",".join(loro.CSV_FIELDS))
    with pytest.raises(SystemExit):
        loro.main(["--dataset", str(dataset), "--output", str(out), "--lexical"])
    assert loro.main(["--dataset", str(dataset), "--output", str(out), "--lexical", "--force"]) == 0
