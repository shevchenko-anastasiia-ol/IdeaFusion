"""Аналіз моделі злиття: калібрування, довірчі інтервали, абляції, важливість ознак, кількість кандидатів K.

Запуск:
    uv run python scripts/11_fusion_analysis.py --part all

Результати: runs/analysis_<dataset>/ (summary.md, *.json, reliability_before_after.png)
"""

from __future__ import annotations

import argparse
import json
import math
import os
import time
from pathlib import Path

import joblib
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from sklearn.isotonic import IsotonicRegression
from sklearn.metrics import roc_auc_score

from copydet.benchmark import thresholds_of
from copydet.evaluation import _threshold_at_fpr
from copydet.fusion import (
    FEATURE_SETS,
    KP,
    FusionModel,
    add_derived,
    evaluate_pairs,
    expected_calibration_error,
    query_table,
)

ROOT = Path(__file__).resolve().parents[1]
SIGNALS = {
    "A1 pHash": ["phash_dist"],
    "A2 SSCD": ["sscd_raw", "sscd_norm", "sscd_gap", "rank"],
    "A3 keypoints": KP,
    "A4 CLIP": ["clip_raw", "clip_norm"],
}
HARD_TYPES = ("collage", "fragment", "screenshot")
LAT_DESCRIPTOR_MS, LAT_SEARCH_MS, LAT_VERIFY5_MS = 124.0, 2.0, 255.0


def load(ds: Path):
    out = ROOT / "runs" / f"fusion_{ds.name}"
    pairs = add_derived(pd.read_parquet(out / "pairs.parquet"))
    q = pd.read_parquet(ds / "queries.parquet")
    o = pd.read_parquet(ds / "originals.parquet")
    art = dict(zip(o["image_id"], o["artist"]))
    q["artist"] = np.where(q["is_negative"], q["related_artist"], q["original_id"].map(art))
    pairs = pairs.merge(q[["query_id", "artist"]], on="query_id", how="left")
    splits = {s: pairs[pairs["split"] == s].reset_index(drop=True) for s in ("train", "val", "test")}
    model_path = ROOT.parent / "models" / "v1" / "fusion_model.joblib"
    if not model_path.exists():
        model_path = out / "fusion_model.joblib"
    deployed = joblib.load(model_path)
    return splits, deployed, model_path


def out_dir(ds: Path) -> Path:
    d = ROOT / "runs" / f"analysis_{ds.name}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def qview(pairs: pd.DataFrame, p: np.ndarray) -> pd.DataFrame:
    t = query_table(pairs, p)
    return pd.DataFrame({
        "score": t["p_copy"].to_numpy(),
        "correct": t["label"].to_numpy().astype(bool),
        "neg": t["is_negative"].to_numpy().astype(bool),
        "aug_type": t["aug_type"].to_numpy(),
        "artist": t["artist"].to_numpy(),
        "in_cand": t["original_in_candidates"].to_numpy().astype(bool),
    })


def metrics_at(v: pd.DataFrame, thr: float, v_rank: pd.DataFrame | None = None) -> dict:
    s, c, n = v["score"].to_numpy(), v["correct"].to_numpy(), v["neg"].to_numpy()
    pos = ~n
    tp = (s >= thr) & c
    r = v if v_rank is None else v_rank
    rs, rc, rn = r["score"].to_numpy(), r["correct"].to_numpy(), r["neg"].to_numpy()
    oracle_t = _threshold_at_fpr(rs, rn, 0.01)
    m = (~rn & rc) | rn
    auc = float(roc_auc_score(rc[m], rs[m])) if rn.any() and (~rn & rc).any() else float("nan")
    res = {
        "recall_val_thr": float(tp[pos].mean()),
        "fpr_val_thr": float((s[n] >= thr).mean()),
        "recall_oracle": float(((rs >= oracle_t) & rc)[~rn].mean()),
        "recall_oracle_fpr5": float(((rs >= _threshold_at_fpr(rs, rn, 0.05)) & rc)[~rn].mean()),
        "auc": auc,
    }
    for ty in HARD_TYPES:
        mk = pos & (v["aug_type"].to_numpy() == ty)
        res[f"recall_{ty}"] = float(tp[mk].mean()) if mk.any() else float("nan")
    return res


def fpr1_threshold(v: pd.DataFrame) -> float:
    return _threshold_at_fpr(v["score"].to_numpy(), v["neg"].to_numpy(), 0.01)


def save_json(obj, path: Path) -> None:
    path.write_text(json.dumps(obj, indent=2, ensure_ascii=False, default=float), encoding="utf-8")


def f3(x) -> str:
    return "—" if x is None or (isinstance(x, float) and not math.isfinite(x)) else f"{x:.3f}"


def part_calib(splits, model, od: Path) -> None:
    val, test = splits["val"], splits["test"]
    raw_val, raw_test = model.raw(val), model.raw(test)

    artists = np.array(sorted(val["artist"].dropna().unique()))
    rng = np.random.default_rng(0)
    fold_of = dict(zip(rng.permutation(artists), np.arange(len(artists)) % 5))
    folds = val["artist"].map(fold_of).fillna(0).astype(int).to_numpy()
    p_cv = np.zeros(len(val))
    y = val["label"].to_numpy().astype(float)
    for f in range(5):
        tr, te = folds != f, folds == f
        iso = IsotonicRegression(out_of_bounds="clip", y_min=0.0, y_max=1.0).fit(raw_val[tr], y[tr])
        p_cv[te] = np.minimum(iso.predict(raw_val[te]) + 1e-6 * raw_val[te], 1.0)

    res, curves = {}, {}
    for name, pairs, p in (
        ("val, in-sample (as in 09_fusion)", val, model.predict(val)),
        ("val, 5-fold cross-fitted", val, p_cv),
        ("test, before calibration", test, raw_test),
        ("test, after calibration (deployed)", test, model.predict(test)),
    ):
        t = query_table(pairs, p)
        prob, lab = t["p_copy"].to_numpy(), t["label"].to_numpy().astype(float)
        ece, rel = expected_calibration_error(prob, lab)
        res[name] = {"ece": ece, "brier": float(np.mean((prob - lab) ** 2)), "n": int(len(t))}
        curves[name] = rel
    save_json(res, od / "calibration.json")

    fig, axes = plt.subplots(1, 2, figsize=(9, 4.2))
    for ax, keys, title in (
        (axes[0], ["val, in-sample (as in 09_fusion)", "val, 5-fold cross-fitted"], "val"),
        (axes[1], ["test, before calibration", "test, after calibration (deployed)"], "test"),
    ):
        ax.plot([0, 1], [0, 1], color="0.7", lw=1, ls="--")
        for k in keys:
            r = curves[k]
            line, = ax.plot(r["confidence"], r["accuracy"], lw=1, alpha=0.6, label=f"{k.split(', ', 1)[1]} (ECE {res[k]['ece']:.3f})")
            ax.scatter(r["confidence"], r["accuracy"], s=8 + 25 * np.log10(r["n"]), color=line.get_color(), zorder=3)
            for _, b in r.iterrows():
                ax.annotate(str(int(b["n"])), (b["confidence"], b["accuracy"]), fontsize=6, xytext=(3, -8), textcoords="offset points", color=line.get_color())
        ax.set_title(title)
        ax.set_xlabel("predicted P(copy)")
        ax.set_ylabel("share that really are copies")
        ax.legend(fontsize=7)
    fig.tight_layout()
    fig.savefig(od / "reliability_before_after.png", dpi=130)
    plt.close(fig)
    print(json.dumps(res, indent=1))


def part_bootstrap(splits, model, od: Path, reps: int = 1000) -> None:
    val, test = splits["val"], splits["test"]
    sn_v, sn_t = qview(val, val["sscd_norm"].to_numpy()), qview(test, test["sscd_norm"].to_numpy())
    methods = {
        "deployed (gbm: sscd+phash+kp)": (qview(val, model.predict(val)), qview(test, model.predict(test)), qview(test, model.raw(test))),
        "sscd+norm (no model)": (sn_v, sn_t, sn_t),
    }
    thr = {k: fpr1_threshold(v) for k, (v, _, _) in methods.items()}
    point = {k: metrics_at(t, thr[k], tr) for k, (_, t, tr) in methods.items()}

    artists = np.array(sorted(test["artist"].dropna().unique()))
    idx = {k: ({a: np.nonzero(t["artist"].to_numpy() == a)[0] for a in artists},
               {a: np.nonzero(tr["artist"].to_numpy() == a)[0] for a in artists}) for k, (_, t, tr) in methods.items()}
    rng = np.random.default_rng(0)
    samples = {k: [] for k in methods}
    t0 = time.time()
    for _ in range(reps):
        pick = rng.choice(artists, size=len(artists), replace=True)
        for k, (_, t, tr) in methods.items():
            rows = np.concatenate([idx[k][0][a] for a in pick])
            rows_r = np.concatenate([idx[k][1][a] for a in pick])
            samples[k].append(metrics_at(t.iloc[rows], thr[k], tr.iloc[rows_r]))
    print(f"bootstrap {reps} reps in {time.time() - t0:.0f}s")

    def ci(vals):
        a = np.array([x for x in vals if math.isfinite(x)])
        return [float(np.percentile(a, 2.5)), float(np.percentile(a, 97.5))] if len(a) else [None, None]

    res = {"reps": reps, "unit": "artist", "n_artists": int(len(artists)), "methods": {}}
    keys = list(point[next(iter(point))])
    for k in methods:
        res["methods"][k] = {m: {"point": point[k][m], "ci95": ci([s[m] for s in samples[k]])} for m in keys}
    a, b = list(methods)
    res["difference (deployed - sscd+norm)"] = {
        m: {"point": point[a][m] - point[b][m], "ci95": ci([sa[m] - sb[m] for sa, sb in zip(samples[a], samples[b])])}
        for m in keys
    }
    res["n_hard_negatives_test"] = int(methods[a][1]["neg"].sum())
    save_json(res, od / "bootstrap.json")
    print(json.dumps(res["difference (deployed - sscd+norm)"], indent=1))


def _ablation_sets() -> dict[str, list[str]]:
    full = [f for s in SIGNALS.values() for f in s]
    sets = {"full (A1+A2+A3+A4)": full}
    for name, feats in SIGNALS.items():
        if name.startswith("A2"):
            continue
        sets[f"full - {name}"] = [f for f in full if f not in feats]
    sets["A2 only (SSCD)"] = SIGNALS["A2 SSCD"]
    sets["full - A2 SSCD"] = [f for f in full if f not in SIGNALS["A2 SSCD"]]
    return sets


def part_ablation(splits, model, od: Path) -> None:
    train, val, test = splits["train"], splits["val"], splits["test"]
    res = {}
    for kind in ("gbm", "lr"):
        for name, feats in _ablation_sets().items():
            t0 = time.time()
            m = FusionModel(feats, kind).fit(train).calibrate(val)
            mt = metrics_at(qview(test, m.predict(test)), fpr1_threshold(qview(val, m.predict(val))), qview(test, m.raw(test)))
            key = f"{kind}: {name}"
            res[key] = {"features": feats, "muap": evaluate_pairs(test, m.raw(test))["muap"], **mt}
            print(f"{key:34s} oracle {res[key]['recall_oracle']:.3f} auc {res[key]['auc']:.3f} ({time.time() - t0:.0f}s)")
    save_json(res, od / "ablation.json")


def part_importance(splits, model, od: Path, repeats: int = 10) -> None:
    test = splits["test"]
    base_v = qview(test, model.raw(test))
    base = metrics_at(base_v, fpr1_threshold(base_v))
    rng = np.random.default_rng(0)
    res = {"baseline": {"recall_oracle": base["recall_oracle"], "auc": base["auc"]}, "groups": {}}
    for name, feats in SIGNALS.items():
        feats = [f for f in feats if f in model.features]
        if not feats:
            continue
        drops_r, drops_a = [], []
        for _ in range(repeats):
            perm = test.copy()
            order = rng.permutation(len(perm))
            perm[feats] = perm[feats].to_numpy()[order]
            v = qview(perm, model.raw(perm))
            mt = metrics_at(v, fpr1_threshold(v))
            drops_r.append(base["recall_oracle"] - mt["recall_oracle"])
            drops_a.append(base["auc"] - mt["auc"])
        res["groups"][name] = {
            "features": feats,
            "drop_recall_oracle": [float(np.mean(drops_r)), float(np.std(drops_r))],
            "drop_auc": [float(np.mean(drops_a)), float(np.std(drops_a))],
        }
        print(name, res["groups"][name]["drop_recall_oracle"], res["groups"][name]["drop_auc"])

    train, val = splits["train"], splits["val"]
    res["lr_weights"] = {}
    for set_name in ("sscd+phash+kp", "full"):
        lr = FusionModel(FEATURE_SETS[set_name], "lr").fit(train).calibrate(val)
        coef = lr.model[-1].coef_[0]
        res["lr_weights"][set_name] = dict(sorted(zip(lr.features, map(float, coef)), key=lambda x: -abs(x[1])))
    save_json(res, od / "importance.json")


def part_ksweep(splits, model, od: Path) -> None:
    val, test = splits["val"], splits["test"]
    res = {}
    for k in range(1, int(test["rank"].max()) + 2):
        v_k, t_k = val[val["rank"] < k], test[test["rank"] < k]
        vq, tq = qview(v_k, model.predict(v_k)), qview(t_k, model.predict(t_k))
        m = metrics_at(tq, fpr1_threshold(vq), qview(t_k, model.raw(t_k)))
        m["original_in_candidates"] = float(tq.loc[~tq["neg"], "in_cand"].mean())
        m["latency_ms_est"] = LAT_DESCRIPTOR_MS + LAT_SEARCH_MS + LAT_VERIFY5_MS / 5 * k
        res[str(k)] = m
        print(k, {a: round(b, 3) for a, b in m.items()})
    save_json(res, od / "ksweep.json")


def part_report(od: Path, model_path: Path) -> None:
    L = ["# Analysis of the fusion model (`11_fusion_analysis.py`)", "",
         f"Deployed model loaded from `{model_path.relative_to(ROOT.parent).as_posix()}`; nothing is written back to the platform.", ""]
    if (od / "calibration.json").exists():
        c = json.loads((od / "calibration.json").read_text(encoding="utf-8"))
        L += ["## Calibration (E5)", "",
              "ECE on val measured on the same pairs the isotonic map was fitted on is 0 by construction; "
              "the honest val number is the cross-fitted one.", "",
              "| setting | ECE | Brier | queries |", "|---|---|---|---|",
              *(f"| {k} | {v['ece']:.3f} | {v['brier']:.4f} | {v['n']} |" for k, v in c.items()),
              "", "Plot: `reliability_before_after.png` (numbers = queries per bin). Almost all queries sit at P≈0 or P≈1, "
              "so the jagged middle of the curve rests on a few queries per bin and ECE is dominated by the extremes.", ""]
    if (od / "bootstrap.json").exists():
        b = json.loads((od / "bootstrap.json").read_text(encoding="utf-8"))
        L += [f"## 95% confidence intervals on test ({b['reps']} bootstrap resamples of {b['n_artists']} artists)", "",
              f"Test has {b['n_hard_negatives_test']} hard negatives: 1% FPR is about {b['n_hard_negatives_test'] / 100:.0f} works.", "",
              "| metric | deployed | SSCD+norm | difference |", "|---|---|---|---|"]
        dep, base = b["methods"].values()
        diff = b["difference (deployed - sscd+norm)"]
        for m in dep:
            cell = lambda d: f"{f3(d['point'])} [{f3(d['ci95'][0])}; {f3(d['ci95'][1])}]"
            L.append(f"| {m} | {cell(dep[m])} | {cell(base[m])} | {cell(diff[m])} |")
        L += ["", "`recall_val_thr`/`fpr_val_thr`: calibrated score, threshold for ≤1% FPR chosen on val (what the service does); "
              "`recall_oracle`, `auc`: raw classifier score, threshold for 1% FPR on test itself (ranking quality). "
              "At 1% FPR only 2 of ~287 negatives may fire, so a resample that repeats the near-duplicate "
              "hard negative (two photos of the same mural) moves the threshold a lot: the interval of `recall_oracle` "
              "is wide, `recall_oracle_fpr5` (5% FPR) is tighter.", ""]
    if (od / "ablation.json").exists():
        a = json.loads((od / "ablation.json").read_text(encoding="utf-8"))
        L += ["## Leave-one-signal-out ablation (E4), test", "", "muAP, oracle recall and AUC on the raw classifier score (see bootstrap note).", "",
              "| model | muAP | recall@FPR≤1% (val thr) | actual FPR | recall (oracle) | AUC | collage | fragment | screenshot |",
              "|---|---|---|---|---|---|---|---|---|",
              *(f"| {k} | {f3(v['muap'])} | {f3(v['recall_val_thr'])} | {f3(v['fpr_val_thr'])} | {f3(v['recall_oracle'])} | "
                f"{f3(v['auc'])} | {f3(v['recall_collage'])} | {f3(v['recall_fragment'])} | {f3(v['recall_screenshot'])} |"
                for k, v in a.items()), ""]
    if (od / "importance.json").exists():
        im = json.loads((od / "importance.json").read_text(encoding="utf-8"))
        L += ["## Which signal the deployed GBM relies on (grouped permutation importance, test)", "",
              f"Baseline: recall (oracle) {im['baseline']['recall_oracle']:.3f}, AUC {im['baseline']['auc']:.3f}.", "",
              "| signal | drop of recall (oracle) | drop of AUC |", "|---|---|---|",
              *(f"| {g} | {v['drop_recall_oracle'][0]:.3f} ± {v['drop_recall_oracle'][1]:.3f} | {v['drop_auc'][0]:.3f} ± {v['drop_auc'][1]:.3f} |"
                for g, v in im["groups"].items()), "", "### Logistic regression weights (standardised features)", ""]
        for s, w in im["lr_weights"].items():
            L += [f"`lr: {s}`", "", "| feature | weight |", "|---|---|", *(f"| {f} | {c:+.2f} |" for f, c in w.items()), ""]
    if (od / "ksweep.json").exists():
        k = json.loads((od / "ksweep.json").read_text(encoding="utf-8"))
        L += ["## Number of verified candidates K (step 6), test", "",
              "| K | original among candidates | recall@FPR≤1% (val thr) | actual FPR | recall (oracle) | fragment | collage | est. latency, ms |",
              "|---|---|---|---|---|---|---|---|",
              *(f"| {kk} | {f3(v['original_in_candidates'])} | {f3(v['recall_val_thr'])} | {f3(v['fpr_val_thr'])} | "
                f"{f3(v['recall_oracle'])} | {f3(v['recall_fragment'])} | {f3(v['recall_collage'])} | {v['latency_ms_est']:.0f} |"
                for kk, v in k.items()),
              "", "The deployed model was trained with K = 5; smaller K only drops candidates. Latency is estimated "
              "from the measured per-stage medians in `service/benchmarks/latency.md`.", ""]
    (od / "summary.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    print(f"-> {od / 'summary.md'}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dataset", type=Path, default=Path("data/processed/artbench_v1"))
    ap.add_argument("--part", default="all", choices=["all", "calib", "bootstrap", "ablation", "importance", "ksweep", "report"])
    ap.add_argument("--reps", type=int, default=1000)
    args = ap.parse_args()
    os.chdir(ROOT)
    od = out_dir(args.dataset)
    splits, model, model_path = load(args.dataset)
    parts = ["calib", "bootstrap", "ablation", "importance", "ksweep", "report"] if args.part == "all" else [args.part]
    for p in parts:
        if p == "report":
            part_report(od, model_path)
        elif p == "bootstrap":
            part_bootstrap(splits, model, od, args.reps)
        else:
            {"calib": part_calib, "ablation": part_ablation, "importance": part_importance, "ksweep": part_ksweep}[p](splits, model, od)


if __name__ == "__main__":
    main()
