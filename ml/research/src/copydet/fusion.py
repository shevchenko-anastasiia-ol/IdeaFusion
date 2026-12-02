"""Модель злиття сигналів пари в каліброване P(copy), тип збігу і зону ризику."""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.isotonic import IsotonicRegression
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from copydet.evaluation import Retrieval, _threshold_at_fpr, evaluate

KP = ["kp_inliers_log", "kp_inlier_ratio", "kp_q_cov", "kp_r_cov", "kp_r_center_cov"]
FEATURE_SETS: dict[str, list[str]] = {
    "sscd": ["sscd_raw", "sscd_norm", "sscd_gap", "rank"],
    "sscd+phash": ["sscd_raw", "sscd_norm", "sscd_gap", "rank", "phash_dist"],
    "sscd+phash+kp": ["sscd_raw", "sscd_norm", "sscd_gap", "rank", "phash_dist", *KP],
    "full": ["sscd_raw", "sscd_norm", "sscd_gap", "rank", "phash_dist", *KP, "clip_raw", "clip_norm"],
}

EXACT_HAMMING = 8
MIN_INLIERS = 15
RED_FLOOR = 0.5
YELLOW_FLOOR = 0.1


def add_derived(pairs: pd.DataFrame) -> pd.DataFrame:
    return pairs.assign(kp_inliers_log=np.log1p(pairs["kp_inliers"]))


def make_model(kind: str):
    if kind == "lr":
        return make_pipeline(StandardScaler(), LogisticRegression(C=1.0, max_iter=5000))
    if kind == "gbm":
        return HistGradientBoostingClassifier(max_iter=300, learning_rate=0.05, max_leaf_nodes=15, l2_regularization=1.0, random_state=0)
    raise ValueError(kind)


@dataclass
class FusionModel:
    features: list[str]
    kind: str = "lr"
    model: object = None
    calibrator: IsotonicRegression | None = None
    thresholds: dict = field(default_factory=dict)

    def fit(self, train: pd.DataFrame) -> "FusionModel":
        self.model = make_model(self.kind).fit(train[self.features].to_numpy(), train["label"].to_numpy())
        return self

    def raw(self, pairs: pd.DataFrame) -> np.ndarray:
        return self.model.predict_proba(pairs[self.features].to_numpy())[:, 1]

    def calibrate(self, val: pd.DataFrame) -> "FusionModel":
        self.calibrator = IsotonicRegression(out_of_bounds="clip", y_min=0.0, y_max=1.0)
        self.calibrator.fit(self.raw(val), val["label"].to_numpy().astype(float))
        return self

    def predict(self, pairs: pd.DataFrame) -> np.ndarray:
        p = self.raw(pairs)
        if self.calibrator is None:
            return p
        return np.minimum(self.calibrator.predict(p) + 1e-6 * p, 1.0)

    def set_zones(
        self,
        val_queries: pd.DataFrame,
        red_fpr: float = 0.01,
        yellow_fpr: float = 0.10,
        red_floor: float = RED_FLOOR,
        yellow_floor: float = YELLOW_FLOOR,
    ) -> None:
        s, neg = val_queries["p_copy"].to_numpy(), val_queries["is_negative"].to_numpy()
        self.thresholds = {
            "red": max(_threshold_at_fpr(s, neg, red_fpr), red_floor),
            "yellow": max(_threshold_at_fpr(s, neg, yellow_fpr), yellow_floor),
        }


def query_table(pairs: pd.DataFrame, p: np.ndarray) -> pd.DataFrame:
    pairs = pairs.assign(p_copy=p)
    best = pairs.sort_values(["query_id", "p_copy"], ascending=[True, False]).groupby("query_id", sort=False).head(1)
    any_label = pairs.groupby("query_id")["label"].any().rename("original_in_candidates")
    return best.merge(any_label, on="query_id").reset_index(drop=True)


def as_retrieval(pairs: pd.DataFrame, p: np.ndarray) -> tuple[Retrieval, np.ndarray, pd.DataFrame]:
    pairs = pairs.assign(p_copy=p).sort_values(["query_id", "p_copy"], ascending=[True, False])
    groups = pairs.groupby("query_id", sort=False)
    k = int(groups.size().max())
    n = groups.ngroups
    ref_idx = np.full((n, k), -2, dtype=int)
    scores = np.full((n, k), -np.inf)
    meta = []
    for i, (_, g) in enumerate(groups):
        labels = g["label"].to_numpy()
        ref_idx[i, : len(g)] = np.where(labels, 0, 1 + np.arange(len(g)))
        scores[i, : len(g)] = g["p_copy"].to_numpy()
        first = g.iloc[0]
        meta.append({"query_id": first["query_id"], "aug_type": first["aug_type"], "is_negative": first["is_negative"],
                     "negative_kind": first["negative_kind"]})
    queries = pd.DataFrame(meta)
    gt = np.where(queries["is_negative"], -1, 0)
    return Retrieval(ref_idx, scores), gt, queries


def evaluate_pairs(pairs: pd.DataFrame, p: np.ndarray, transfer_thresholds: dict | None = None) -> dict:
    retr, gt, queries = as_retrieval(pairs, p)
    return evaluate(retr, gt, queries, transfer_thresholds=transfer_thresholds)


def match_type(row: pd.Series, thresholds: dict, clip_similar: float) -> str:
    if row["p_copy"] < thresholds["yellow"]:
        return "similar_composition" if row["clip_norm"] >= clip_similar else "none"
    if row["phash_dist"] <= EXACT_HAMMING:
        return "exact"
    if row["kp_inliers"] >= MIN_INLIERS and row["kp_scale"] > 1.5:
        return "partial"
    if row["kp_inliers"] >= MIN_INLIERS and 0 < row["kp_scale"] < 0.6:
        return "fragment"
    return "modified"


def risk_zone(p: float, thresholds: dict) -> str:
    if p >= thresholds["red"]:
        return "red"
    if p >= thresholds["yellow"]:
        return "yellow"
    return "green"


def expected_calibration_error(prob: np.ndarray, correct: np.ndarray, bins: int = 10) -> tuple[float, pd.DataFrame]:
    edges = np.linspace(0, 1, bins + 1)
    idx = np.clip(np.digitize(prob, edges[1:-1]), 0, bins - 1)
    rows, ece = [], 0.0
    for b in range(bins):
        m = idx == b
        if m.any():
            conf, acc = float(prob[m].mean()), float(correct[m].mean())
            ece += m.mean() * abs(conf - acc)
            rows.append({"bin": b, "lo": edges[b], "hi": edges[b + 1], "n": int(m.sum()), "confidence": conf, "accuracy": acc})
    return float(ece), pd.DataFrame(rows)


def finite(x: float) -> float | None:
    return x if x is not None and math.isfinite(x) else None
