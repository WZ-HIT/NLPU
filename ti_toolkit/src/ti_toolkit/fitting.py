"""Offline 10-field parameter fitting and calibration (zero LLM calls).

Provides two reusable calibration pipelines extracted from the project:
1. **Joint Coordinate Ascent Fitting (B2)**:
   Extracts cacheable 10-field BM25 + exact-bonus feature matrices per task and
   optimizes lexicographic `(PR macro Recall@8, PR macro NDCG@8, PR macro Recall@20)`
   with non-negative mean-1 weights and base-group leak-free splits.
2. **Single-Field Recall@100 Calibration (G)**:
   Measures per-field PR-macro (and repo-macro) Recall@K and maps relative recall
   to integer weights `min_weight..max_weight` (default `1..8`).

Runs with Python standard library out of the box and automatically uses NumPy
for vectorized scoring/sorting when installed (`pip install ti-toolkit[fast]`).
"""
from __future__ import annotations

from collections import defaultdict
import gzip
import json
import math
from pathlib import Path
import random
from typing import Any, Sequence

from .constants import CORE_FIELDS, DEFAULT_BM25_B, DEFAULT_BM25_K1, WEIGHT_PRESETS
from .query import tokens
from .scoring import bm25_idf, match_document

try:
    import numpy as np  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - verified via fallback tests
    np = None

DEFAULT_KS = (8, 20, 100)
B0_VECTOR = tuple(WEIGHT_PRESETS["b0_manual"][f] for f in CORE_FIELDS)


def has_numpy() -> bool:
    return np is not None


def extract_feature_matrix(
    documents: list[dict[str, Any]],
    stats: dict[str, Any],
    queries: list[str] | tuple[str, ...],
    *,
    fields: tuple[str, ...] = CORE_FIELDS,
    mode: str = "or",
    selected: tuple[str, ...] = (),
    file: str | None = None,
    k1: float = DEFAULT_BM25_K1,
    b: float = DEFAULT_BM25_B,
    use_numpy: bool | None = None,
) -> tuple[Any, Any]:
    """Compute label-free per-field BM25 + exact-match feature matrix `X` and `eligible` mask.

    For any weight vector `w`, `X @ w` equals `score_document(..., weights=dict(zip(fields, w)))`
    within floating-point precision, allowing thousands of weight evaluations per second
    without re-tokenizing or re-scanning documents.
    """
    want_np = (np is not None) if use_numpy is None else bool(use_numpy)
    if want_np and np is None:
        raise RuntimeError("NumPy requested but not installed")

    n_docs = len(documents)
    n_fields = len(fields)
    if want_np:
        x: Any = np.zeros((n_docs, n_fields), dtype=np.float64)
        eligible: Any = np.zeros(n_docs, dtype=bool)
    else:
        x = [[0.0] * n_fields for _ in range(n_docs)]
        eligible = [False] * n_docs

    terms = set(tokens(" ".join(queries)))
    n = stats["n"]
    df = stats["df"]
    avg_map = stats["avg"]
    idf = {q: bm25_idf(n, df.get(q, 0)) for q in terms}
    columns = {f: i for i, f in enumerate(fields)}
    selected_set = set(selected) if selected else None

    for i, doc in enumerate(documents):
        if file and doc["path"] != file:
            continue
        allowed, hits = match_document(doc, queries, mode=mode, fields=selected)
        eligible[i] = allowed
        if not queries:
            continue
        for field_name, vector in doc["vectors"].items():
            if field_name not in columns:
                continue
            if selected_set is not None and field_name not in selected_set:
                continue
            length = sum(vector.values())
            average = avg_map.get(field_name) or 1.0
            denom_base = k1 * (1.0 - b + b * length / average)
            col = columns[field_name]
            val = sum(
                idf[q] * vector[q] * (k1 + 1.0) / (vector[q] + denom_base)
                for q in sorted(terms & vector.keys())
            )
            if want_np:
                x[i, col] = val
            else:
                x[i][col] = val

        for field_item, query in hits:
            field_name = field_item["field"]
            if field_name in columns and field_item["text"].casefold() == query.casefold():
                bonus = sum(idf[q] for q in sorted(set(tokens(query))))
                col = columns[field_name]
                if want_np:
                    x[i, col] += bonus
                else:
                    x[i][col] += bonus

    return x, eligible


def save_feature_cache(
    path: Path | str,
    ids: list[str],
    x: Any,
    eligible: Any,
    *,
    fields: tuple[str, ...] = CORE_FIELDS,
) -> Path:
    """Persist label-free feature matrices (`.npz` if NumPy available, else `.json.gz`)."""
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.suffix == ".npz":
        if np is None:
            raise RuntimeError("Saving .npz requires numpy; use .json.gz for stdlib mode")
        np.savez_compressed(
            destination,
            x=np.asarray(x, dtype=np.float64),
            eligible=np.asarray(eligible, dtype=bool),
            ids=np.asarray(ids),
            fields=np.asarray(fields),
        )
        return destination

    x_list = x.tolist() if np is not None and isinstance(x, np.ndarray) else x
    e_list = eligible.tolist() if np is not None and isinstance(eligible, np.ndarray) else eligible
    payload = {"ids": ids, "fields": list(fields), "x": x_list, "eligible": e_list}
    temporary = destination.with_suffix(destination.suffix + ".tmp")
    with gzip.open(temporary, "wt", encoding="utf-8", compresslevel=1) as stream:
        json.dump(payload, stream, ensure_ascii=False, separators=(",", ":"))
    temporary.replace(destination)
    return destination


def load_feature_cache(
    path: Path | str,
    *,
    use_numpy: bool | None = None,
) -> dict[str, Any]:
    """Load cached label-free feature matrix."""
    source = Path(path)
    want_np = (np is not None) if use_numpy is None else bool(use_numpy)
    if source.suffix == ".npz":
        if np is None:
            raise RuntimeError("Loading .npz requires numpy")
        with np.load(source, allow_pickle=False) as arrays:
            x = arrays["x"] if want_np else arrays["x"].tolist()
            eligible = arrays["eligible"] if want_np else arrays["eligible"].tolist()
            ids = arrays["ids"].tolist()
            fields = tuple(arrays["fields"].tolist())
        return {"ids": ids, "fields": fields, "x": x, "eligible": eligible}

    with gzip.open(source, "rt", encoding="utf-8") as stream:
        payload = json.load(stream)
    x = np.asarray(payload["x"], dtype=np.float64) if want_np and np is not None else payload["x"]
    eligible = (
        np.asarray(payload["eligible"], dtype=bool)
        if want_np and np is not None
        else payload["eligible"]
    )
    return {
        "ids": payload["ids"],
        "fields": tuple(payload["fields"]),
        "x": x,
        "eligible": eligible,
    }


def _dot(x: Any, weights: Sequence[float]) -> Any:
    if np is not None and isinstance(x, np.ndarray):
        return x @ np.asarray(weights, dtype=np.float64)
    return [sum(a * b for a, b in zip(row, weights)) for row in x]


def rank_indices(scores: Any, eligible: Any, k: int = 100) -> list[int]:
    """Return top-k eligible indices ordered by descending score, ties by ascending index."""
    if np is not None and isinstance(scores, np.ndarray):
        active = np.flatnonzero(eligible)
        if not len(active):
            return []
        if len(active) > k:
            boundary = np.partition(scores[active], len(active) - k)[len(active) - k]
            active = active[scores[active] >= boundary]
        ordered = active[np.argsort(-scores[active], kind="stable")[:k]]
        return [int(i) for i in ordered]

    active_py = [i for i, ok in enumerate(eligible) if ok]
    if not active_py:
        return []
    active_py.sort(key=lambda i: (-scores[i], i))
    return active_py[:k]


def ranking_metrics(
    indices: Sequence[int],
    gold_mask: Sequence[bool],
    total_gold: int,
    *,
    ks: tuple[int, ...] = DEFAULT_KS,
) -> dict[str, Any]:
    """Compute Recall@k, NDCG@k, hits@k, and returned@k for one task."""
    hits = [bool(gold_mask[i]) for i in indices]
    out: dict[str, Any] = {
        "gold": total_gold,
        "candidate_gold": sum(1 for v in gold_mask if v),
    }
    for k in ks:
        values = hits[:k]
        hit_count = sum(1 for v in values if v)
        dcg = sum(1.0 / math.log2(i + 2) for i, v in enumerate(values) if v)
        ideal = sum(1.0 / math.log2(i + 2) for i in range(min(total_gold, k)))
        out[f"recall{k}"] = (hit_count / total_gold) if total_gold else None
        out[f"ndcg{k}"] = (dcg / ideal) if ideal else None
        out[f"hits{k}"] = hit_count
        out[f"returned{k}"] = len(values)
    return out


def normalize_weights(weights: Sequence[float]) -> list[float]:
    """Clamp to non-negative and normalize to mean 1.0."""
    clamped = [max(0.0, float(w)) for w in weights]
    total = sum(clamped)
    n = len(clamped)
    if total <= 0.0:
        return [1.0] * n
    scale = n / total
    return [w * scale for w in clamped]


def _objective(datasets: list[dict[str, Any]], weights: Sequence[float]) -> tuple[float, float, float]:
    r8_sum = 0.0
    n8_sum = 0.0
    r20_sum = 0.0
    count = 0
    for data in datasets:
        gold_count = data["gold_count"]
        if not gold_count:
            continue
        scores = _dot(data["x"], weights)
        ranked = rank_indices(scores, data["eligible"], 20)
        m = ranking_metrics(ranked, data["gold"], gold_count, ks=(8, 20))
        r8_sum += float(m["recall8"])
        n8_sum += float(m["ndcg8"])
        r20_sum += float(m["recall20"])
        count += 1
    if not count:
        return (0.0, 0.0, 0.0)
    return (r8_sum / count, n8_sum / count, r20_sum / count)


def grouped_split(
    items: Sequence[dict[str, Any]],
    folds: int = 5,
    seed: int = 20261120,
    *,
    group_keys: tuple[str, ...] = ("repo", "base_sha"),
    id_key: str = "task_id",
) -> dict[str, int]:
    """Assign whole `(repo, base_sha)` groups into balanced folds without base leakage."""
    grouped: dict[tuple[Any, ...], list[str]] = defaultdict(list)
    for item in items:
        key = tuple(item.get(k) for k in group_keys)
        grouped[key].append(item[id_key])
    rng = random.Random(seed)
    keys = list(grouped)
    rng.shuffle(keys)
    keys.sort(key=lambda k: -len(grouped[k]))
    assigned: dict[str, int] = {}
    sizes = [0] * folds
    for key in keys:
        fold = min(range(folds), key=lambda f: sizes[f])
        sizes[fold] += len(grouped[key])
        for identity in grouped[key]:
            assigned[identity] = fold
    return assigned


def fit_coordinate_ascent(
    training: list[dict[str, Any]],
    validation: list[dict[str, Any]],
    *,
    fields: tuple[str, ...] = CORE_FIELDS,
    seed: int = 20261120,
    restarts: int = 5,
    sweeps: int = 4,
    prior_weights: Sequence[float] | None = None,
) -> dict[str, Any]:
    """B2 joint weight fitting via multi-restart coordinate ascent.

    Steps optimize training labels; checkpoint selection uses validation labels only,
    tie-broken by L2 proximity to uniform weights (`-sum((w - 1)^2)`).
    """
    if not training:
        raise ValueError("training dataset must be non-empty")
    rng = random.Random(seed)
    first_x = training[0]["x"]
    dimensions = first_x.shape[1] if (np is not None and isinstance(first_x, np.ndarray)) else len(first_x[0])
    if dimensions != len(fields):
        raise ValueError(f"Feature dimension {dimensions} does not match {len(fields)} fields")

    prior = list(prior_weights) if prior_weights is not None else [
        WEIGHT_PRESETS["b0_manual"].get(f, 1.0) for f in fields
    ]
    starts: list[list[float]] = [[1.0] * dimensions, normalize_weights(prior)]
    for _ in range(max(0, restarts - 2)):
        starts.append(normalize_weights([rng.uniform(0.05, 2.0) for _ in range(dimensions)]))
    starts = starts[: max(1, restarts)]

    best: tuple[tuple[float, float, float, float], list[float], tuple[float, float, float], int] | None = None
    history: list[dict[str, Any]] = []
    evaluations = 0

    for restart, start in enumerate(starts):
        weights = normalize_weights(start)
        score = _objective(training, weights)
        evaluations += 1

        def checkpoint() -> None:
            nonlocal best
            val_obj = _objective(validation, weights) if validation else score
            distance = sum((w - 1.0) ** 2 for w in weights)
            key = (val_obj[0], val_obj[1], val_obj[2], -distance)
            if best is None or key > best[0]:
                best = (key, list(weights), score, restart)

        checkpoint()
        for sweep in range(sweeps):
            changed = False
            columns = list(range(dimensions))
            rng.shuffle(columns)
            for column in columns:
                champion_score = score
                champion_weights = weights
                proposals = sorted({
                    0.0,
                    0.125,
                    0.25,
                    0.5,
                    1.0,
                    2.0,
                    4.0,
                    8.0,
                    float(weights[column] * 0.5),
                    float(weights[column] * 2.0),
                })
                for value in proposals:
                    candidate = list(weights)
                    candidate[column] = value
                    candidate = normalize_weights(candidate)
                    trial = _objective(training, candidate)
                    evaluations += 1
                    if trial > champion_score:
                        champion_score = trial
                        champion_weights = candidate
                if champion_score > score:
                    score = champion_score
                    weights = champion_weights
                    changed = True
                    checkpoint()
            history.append({
                "restart": restart,
                "sweep": sweep,
                "fit_objective": list(score),
            })
            if not changed:
                break

    assert best is not None
    return {
        "fields": list(fields),
        "weights": dict(zip(fields, best[1])),
        "weight_vector": best[1],
        "validation_objective": list(best[0][:3]),
        "fit_objective": list(best[2]),
        "selected_restart": best[3],
        "function_evaluations": evaluations,
        "history": history,
    }


def fit_unified_joint(
    frames: list[dict[str, Any]],
    *,
    fields: tuple[str, ...] = CORE_FIELDS,
    folds: int = 5,
    seed: int = 20261120,
    restarts: int = 5,
    sweeps: int = 4,
) -> dict[str, Any]:
    """Fit one unified weight vector using a base-group 4:1 fit/validation split."""
    assigned = grouped_split(frames, folds=folds, seed=seed)
    training = [d for d in frames if assigned[d["task_id"]] != 0 and d["gold_count"]]
    validation = [d for d in frames if assigned[d["task_id"]] == 0 and d["gold_count"]]
    if not training:
        training = [d for d in frames if d["gold_count"]]
        validation = []
    model = fit_coordinate_ascent(
        training,
        validation,
        fields=fields,
        seed=seed,
        restarts=restarts,
        sweeps=sweeps,
    )
    model["split"] = {
        "folds": folds,
        "fit_tasks": [d["task_id"] for d in training],
        "validation_tasks": [d["task_id"] for d in validation],
    }
    return model


def fit_leave_one_repo_out(
    frames: list[dict[str, Any]],
    *,
    fields: tuple[str, ...] = CORE_FIELDS,
    folds: int = 5,
    seed: int = 20261120,
    restarts: int = 5,
    sweeps: int = 4,
) -> dict[str, dict[str, Any]]:
    """Leave-one-repository-out B2 fitting with inner base-group validation splits."""
    repos = sorted({d["repo"] for d in frames})
    models: dict[str, dict[str, Any]] = {}
    for index, held in enumerate(repos):
        pool = [d for d in frames if d["repo"] != held]
        test = [d for d in frames if d["repo"] == held]
        split = grouped_split(pool, folds=folds, seed=seed + index)
        training = [d for d in pool if split[d["task_id"]] != 0 and d["gold_count"]]
        validation = [d for d in pool if split[d["task_id"]] == 0 and d["gold_count"]]
        if not training:
            training = [d for d in pool if d["gold_count"]]
            validation = []
        model = fit_coordinate_ascent(
            training,
            validation,
            fields=fields,
            seed=seed + index,
            restarts=restarts,
            sweeps=sweeps,
        )
        model["held_repository"] = held
        model["fit_tasks"] = [d["task_id"] for d in training]
        model["validation_tasks"] = [d["task_id"] for d in validation]
        model["test_tasks"] = [d["task_id"] for d in test]
        models[held] = model
    return models


def map_recalls_to_integer_weights(
    recalls: dict[str, float],
    *,
    max_weight: int = 8,
    min_weight: int = 1,
) -> dict[str, int]:
    """G-method linear mapping: `W_f = max(min_weight, floor(max_weight * R_f / max_j R_j + 0.5))`."""
    if not recalls:
        raise ValueError("recalls mapping must not be empty")
    max_recall = max(recalls.values())
    if max_recall <= 0.0:
        return {field: min_weight for field in recalls}
    return {
        field: max(min_weight, math.floor(max_weight * (value / max_recall) + 0.5))
        for field, value in recalls.items()
    }


def calibrate_single_field_recall(
    frames: list[dict[str, Any]],
    *,
    fields: tuple[str, ...] = CORE_FIELDS,
    cutoff: int = 100,
    max_weight: int = 8,
    min_weight: int = 1,
) -> dict[str, Any]:
    """G-method single-field Recall@K calibration across repositories.

    For each field `f`, ranks only candidates with a positive feature value in field `f`
    (matching the original single-field literal hit filter), takes up to `cutoff`
    items without padding, computes PR-macro and repo-macro Recall@K, and maps to
    integer weights `min_weight..max_weight`.
    """
    positive = [d for d in frames if d["gold_count"] > 0]
    if not positive:
        raise ValueError("At least one positive-target task is required")

    per_field_pr_recalls: dict[str, list[float]] = {f: [] for f in fields}
    per_repo_field_recalls: dict[str, dict[str, list[float]]] = defaultdict(
        lambda: {f: [] for f in fields}
    )

    for data in positive:
        repo = data.get("repo", "default")
        gold_mask = data["gold"]
        gold_count = data["gold_count"]
        x = data["x"]
        explicit_field_eligible = data.get("field_eligible")
        for col, field in enumerate(fields):
            if np is not None and isinstance(x, np.ndarray):
                col_scores = x[:, col]
                if explicit_field_eligible is not None:
                    field_eligible = explicit_field_eligible[:, col]
                else:
                    field_eligible = col_scores > 0.0
            else:
                col_scores = [row[col] for row in x]
                if explicit_field_eligible is not None:
                    field_eligible = [row[col] for row in explicit_field_eligible]
                else:
                    field_eligible = [val > 0.0 for val in col_scores]
            ranked = rank_indices(col_scores, field_eligible, cutoff)
            hits = sum(1 for i in ranked if gold_mask[i])
            recall = hits / gold_count
            per_field_pr_recalls[field].append(recall)
            per_repo_field_recalls[repo][field].append(recall)

    pr_macro_recall = {
        field: sum(values) / len(values) for field, values in per_field_pr_recalls.items()
    }
    repos = sorted(per_repo_field_recalls)
    by_repo_recall = {
        repo: {
            field: sum(vals) / len(vals)
            for field, vals in per_repo_field_recalls[repo].items()
        }
        for repo in repos
    }
    repo_macro_recall = {
        field: sum(by_repo_recall[repo][field] for repo in repos) / len(repos)
        for field in fields
    }

    return {
        "cutoff": cutoff,
        "positive_tasks": len(positive),
        "repositories": repos,
        "pr_macro_recall": pr_macro_recall,
        "primary_pr_macro_weights": map_recalls_to_integer_weights(
            pr_macro_recall, max_weight=max_weight, min_weight=min_weight
        ),
        "repo_macro_recall": repo_macro_recall,
        "secondary_repo_macro_weights": map_recalls_to_integer_weights(
            repo_macro_recall, max_weight=max_weight, min_weight=min_weight
        ),
        "by_repository_recall": by_repo_recall,
        "by_repository_weights": {
            repo: map_recalls_to_integer_weights(
                recalls, max_weight=max_weight, min_weight=min_weight
            )
            for repo, recalls in by_repo_recall.items()
        },
    }
