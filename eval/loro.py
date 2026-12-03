"""
Leave-one-respondent-out (LORO) evaluation of crowd association hypotheses.

For every respondent the association corpus is rebuilt in memory without that
respondent: n(t, g), given_share and cross_given_counts are recomputed from the
remaining respondents. A (term, given) pair disappears only when no one else
gave it. (filter_respondent_id in CrowdAssociationService instead drops every
pair the respondent contributed to, even if others gave it too.)

The fold corpus is indexed in a temporary QdrantClient(":memory:") collection;
term embeddings are cached per term across folds. Each of the respondent's
associations to a stimulus is searched as in /assoc (single term, no query
fragments) but WITHOUT the given filter, since the given is what we predict.
Hits are deduplicated by (given, term), keeping the highest weight, and passed
to aggregate_given_evidence.

--lexical (configuration R1): no embeddings; only exact normalized term matches
count, with similarity 1.0 and the exact-match boost.

Output CSV: one row per (respondent, stimulus) with at least one association:
respondent_id, true_given, scores (JSON), primary, secondary, confidence.

Usage:
    python eval/loro.py --output eval/loro_semantic.csv
    python eval/loro.py --lexical --output eval/loro_r1.csv
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.crowd_artifacts import normalize_association_term  # noqa: E402
from src.crowd_association_service import (  # noqa: E402
    DEFAULT_MODEL,
    GIVENS,
    AssociationHit,
    CrowdAssociationService,
    EvidenceWeightConfig,
    association_evidence_weight,
)

COLLECTION = "loro_fold"
CSV_FIELDS = ["respondent_id", "true_given", "scores", "primary", "secondary", "confidence"]

# term -> given -> respondent ids
TermIndex = Dict[str, Dict[str, Set[int]]]
# respondent id -> given -> ordered unique normalized terms
RespondentTerms = Dict[int, Dict[str, List[str]]]


def load_corpus(records: Iterable[Dict[str, Any]]) -> Tuple[RespondentTerms, TermIndex]:
    """Per-respondent deduplicated terms and the full term index (as crowd_artifacts)."""
    respondents: RespondentTerms = {}
    index: TermIndex = defaultdict(lambda: defaultdict(set))
    for record in records:
        rid = record["id"]
        associations = record.get("associations", {}) or {}
        per_given: Dict[str, List[str]] = {}
        for given in GIVENS:
            terms: List[str] = []
            for raw in associations.get(given, []) or []:
                term = normalize_association_term(raw) if isinstance(raw, str) else ""
                if term and term not in terms:
                    terms.append(term)
                    index[term][given].add(rid)
            per_given[given] = terms
        respondents[rid] = per_given
    return respondents, index


def fold_items(index: TermIndex, held_out: int) -> List[Dict[str, Any]]:
    """Corpus items without `held_out`, with counts and shares recomputed."""
    items: List[Dict[str, Any]] = []
    for term in sorted(index):
        counts = {g: len(index[term].get(g, set()) - {held_out}) for g in GIVENS}
        total = sum(counts.values())
        if total == 0:
            continue
        for given in GIVENS:
            if counts[given] == 0:
                continue
            items.append({
                "term": term,
                "given": given,
                "respondent_count": counts[given],
                "given_share": round(counts[given] / total, 4),
                "cross_given_counts": dict(counts),
            })
    return items


class CachingEmbedder:
    """SentenceTransformer wrapper that encodes each distinct text once."""

    def __init__(self, model: Any):
        self.model = model
        self.cache: Dict[str, np.ndarray] = {}

    def warm(self, texts: Iterable[str], batch_size: int = 128) -> None:
        missing = sorted({t for t in texts if t not in self.cache})
        if missing:
            vectors = self.model.encode(missing, batch_size=batch_size,
                                        normalize_embeddings=True, show_progress_bar=False)
            for text, vec in zip(missing, vectors):
                self.cache[text] = np.asarray(vec, dtype=np.float32)

    def encode(self, texts: Sequence[str], **_kwargs) -> np.ndarray:
        self.warm(texts)
        return np.stack([self.cache[t] for t in texts])

    def dimension(self) -> int:
        current = getattr(self.model, "get_embedding_dimension", None)
        if callable(current):
            return int(current())
        return int(self.model.get_sentence_embedding_dimension())


def build_fold_collection(client: Any, embedder: CachingEmbedder, items: List[Dict[str, Any]]) -> None:
    from qdrant_client.http import models as qmodels

    if client.collection_exists(COLLECTION):
        client.delete_collection(COLLECTION)
    client.create_collection(COLLECTION, vectors_config=qmodels.VectorParams(
        size=embedder.dimension(), distance=qmodels.Distance.COSINE))
    vectors = embedder.encode([item["term"] for item in items])
    points = [
        qmodels.PointStruct(id=i, vector=vec.tolist(), payload={**item, "display_term": item["term"]})
        for i, (item, vec) in enumerate(zip(items, vectors))
    ]
    for start in range(0, len(points), 512):
        client.upsert(COLLECTION, points=points[start:start + 512])


def lexical_hits(term: str, items_by_term: Dict[str, List[Dict[str, Any]]],
                 cfg: EvidenceWeightConfig) -> List[AssociationHit]:
    hits = []
    for item in items_by_term.get(term, []):
        hit = AssociationHit(
            term=item["term"], display_term=item["term"], given=item["given"], similarity=1.0,
            respondent_count=item["respondent_count"], given_share=item["given_share"],
            cross_given_counts=item["cross_given_counts"], matched_fragment=term, is_exact=True,
        )
        hit.weight = association_evidence_weight(hit, cfg, is_exact=True)
        hits.append(hit)
    return hits


def aggregate(service: CrowdAssociationService, hits: Iterable[AssociationHit]) -> Dict[str, Any]:
    unique: Dict[Tuple[str, str], AssociationHit] = {}
    for hit in hits:
        if hit.weight <= 0:
            continue
        key = (hit.given, hit.term)
        if key not in unique or hit.weight > unique[key].weight:
            unique[key] = hit
    hypothesis = service.aggregate_given_evidence(list(unique.values()))
    return {
        "scores": hypothesis.scores,
        "primary": hypothesis.primary,
        "secondary": hypothesis.secondary,
        "confidence": hypothesis.confidence,
    }


def run_loro(
    records: List[Dict[str, Any]],
    cfg: EvidenceWeightConfig,
    *,
    lexical: bool = False,
    embedder: Any = None,
    n_results: int = 15,
    respondent_ids: Optional[Sequence[int]] = None,
    progress: bool = False,
) -> List[Dict[str, Any]]:
    """Return one result row per (respondent, stimulus) with at least one association."""
    respondents, index = load_corpus(records)
    selected = list(respondent_ids) if respondent_ids is not None else sorted(respondents)

    client = None
    caching = None
    if not lexical:
        if embedder is None:
            raise ValueError("Semantic mode needs an embedder")
        from qdrant_client import QdrantClient

        caching = embedder if isinstance(embedder, CachingEmbedder) else CachingEmbedder(embedder)
        caching.warm(index.keys())
        client = QdrantClient(":memory:")
    service = CrowdAssociationService(collection_name=COLLECTION, config=cfg,
                                      qdrant_client=client, embedder=caching)

    rows: List[Dict[str, Any]] = []
    started = time.time()
    try:
        for n, rid in enumerate(selected, 1):
            items = fold_items(index, rid)
            items_by_term: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
            for item in items:
                items_by_term[item["term"]].append(item)
            if not lexical:
                build_fold_collection(client, caching, items)
            for true_given in GIVENS:
                terms = respondents[rid][true_given]
                if not terms:
                    continue
                hits: List[AssociationHit] = []
                for term in terms:
                    if lexical:
                        hits.extend(lexical_hits(term, items_by_term, cfg))
                    else:
                        hits.extend(service.search_similar_associations(
                            term, n_results=n_results, use_fragments=False))
                rows.append({"respondent_id": rid, "true_given": true_given,
                             **aggregate(service, hits)})
            if progress:
                print(f"[LORO] {n}/{len(selected)} respondents, {time.time() - started:.1f}s",
                      file=sys.stderr)
    finally:
        if client is not None:
            client.close()
    return rows


def write_csv(rows: List[Dict[str, Any]], path: Path) -> None:
    with open(path, "x", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow({**row, "scores": json.dumps(row["scores"], sort_keys=True),
                             "primary": row["primary"] or "", "secondary": row["secondary"] or ""})


def config_from_args(args: argparse.Namespace) -> EvidenceWeightConfig:
    cfg = EvidenceWeightConfig()
    for arg, attr in (
        ("alpha", "alpha_specificity"), ("beta", "beta_frequency"),
        ("sim_floor", "similarity_floor"), ("top_k", "top_k_per_given"),
        ("min_threshold", "min_confidence_threshold"), ("margin", "margin_threshold"),
        ("strong_margin", "strong_margin_threshold"), ("exact_boost", "exact_match_boost"),
        ("exact_sim", "exact_similarity_threshold"), ("rank_decay", "rank_decay"),
    ):
        value = getattr(args, arg)
        if value is not None:
            setattr(cfg, attr, value)
    return cfg


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Leave-one-respondent-out crowd hypothesis evaluation")
    parser.add_argument("--dataset", type=Path, default=ROOT / "data" / "dataset.json")
    parser.add_argument("--output", type=Path, required=True, help="CSV path (must not exist unless --force)")
    parser.add_argument("--force", action="store_true", help="Replace an existing output file")
    parser.add_argument("--lexical", action="store_true", help="R1: exact lexical matching, no embeddings")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="SentenceTransformer model for terms")
    parser.add_argument("--n-results", type=int, default=15, help="Hits per association term (as /assoc)")
    parser.add_argument("--limit", type=int, default=None, help="Evaluate only the first N respondents")
    group = parser.add_argument_group("EvidenceWeightConfig (defaults: environment / service defaults)")
    group.add_argument("--alpha", type=float)
    group.add_argument("--beta", type=float)
    group.add_argument("--sim-floor", type=float)
    group.add_argument("--top-k", type=int)
    group.add_argument("--min-threshold", type=float)
    group.add_argument("--margin", type=float)
    group.add_argument("--strong-margin", type=float)
    group.add_argument("--exact-boost", type=float)
    group.add_argument("--exact-sim", type=float)
    group.add_argument("--rank-decay", type=float)
    args = parser.parse_args(argv)

    if args.output.exists() and not args.force:
        parser.error(f"{args.output} exists; use --force to replace it")
    records = json.loads(args.dataset.read_text(encoding="utf-8"))
    cfg = config_from_args(args)

    embedder = None
    if not args.lexical:
        from sentence_transformers import SentenceTransformer
        embedder = SentenceTransformer(args.model)

    ids = sorted(r["id"] for r in records)
    rows = run_loro(records, cfg, lexical=args.lexical, embedder=embedder, n_results=args.n_results,
                    respondent_ids=ids[:args.limit] if args.limit else None, progress=True)
    if args.force and args.output.exists():
        args.output.unlink()
    write_csv(rows, args.output)
    print(f"[LORO] {len(rows)} rows written to {args.output} "
          f"({'lexical R1' if args.lexical else args.model})", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
