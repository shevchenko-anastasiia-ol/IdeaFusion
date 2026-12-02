"""Уся система з донавченим SSCD проти розгорнутої v1; за кращого результату — експорт нової версії моделі.

Запуск:
    uv run python scripts/20_finetuned_pipeline.py --part all
    uv run python scripts/20_finetuned_pipeline.py --part export --version v2   # лише якщо вердикт BETTER

Результати: runs/fusion_<dataset>_ft/ (summary.md, comparison.json, pairs.parquet, fusion_model.joblib);
експорт — models/<version>/
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import shutil
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import joblib
import numpy as np
import pandas as pd

from copydet.benchmark import Benchmark, thresholds_of
from copydet.descriptors import embed_cached
from copydet.evaluation import _threshold_at_fpr, normalize_with_background, search_cosine
from copydet.fusion import FEATURE_SETS, FusionModel, add_derived, evaluate_pairs, query_table, risk_zone

ROOT = Path(__file__).resolve().parents[1]
MODELS = ROOT.parent / "models"
FT_WEIGHTS = ROOT / "runs" / "finetune_artbench_v1" / "sscd_finetuned.torchscript.pt"
DEPLOYED = "gbm: sscd+phash+kp"
KP_COLS = ["kp_good", "kp_inliers", "kp_inlier_ratio", "kp_q_cov", "kp_r_cov", "kp_r_center_cov", "kp_scale", "kp_mirrored"]


def _load_script(name: str):
    spec = importlib.util.spec_from_file_location(name.replace(".py", ""), ROOT / "scripts" / name)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


_REF_CACHE: dict = {}


def _kp_job(job: tuple[str, list[str]]) -> list[dict]:
    from copydet import keypoints as K
    from copydet.imageio import load_rgb

    query_path, ref_paths = job
    qf = K.extract_with_mirror(load_rgb(query_path))
    out = []
    for p in ref_paths:
        if p not in _REF_CACHE:
            if len(_REF_CACHE) > 600:
                _REF_CACHE.pop(next(iter(_REF_CACHE)))
            _REF_CACHE[p] = K.extract(load_rgb(p))
        out.append(K.match(qf, _REF_CACHE[p]))
    return out


class _Cached:

    dtype = "float32"

    def __init__(self, name: str):
        self.name = name

    def embed(self, paths):
        raise SystemExit(f"{len(paths)} images are missing from the {self.name} cache: run --part embed first")


def out_dir(ds: Path, check: bool) -> Path:
    d = ROOT / "runs" / f"fusion_{ds.name}_{'v1check' if check else 'ft'}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def part_embed(bench: Benchmark, weights: Path) -> None:
    from copydet.descriptors import SSCD

    rebase = _load_script("14_finetune_sscd.py").rebase
    bench.background["path"] = bench.background["path"].map(rebase)
    cache = bench.cache_dir / "sscd_ft.npz"
    if cache.exists():
        with np.load(cache) as z:
            keys, e = z["keys"], z["emb"]
        ok = np.linalg.norm(e, axis=1) > 1e-6
        if not ok.all():
            print(f"sscd_ft cache: dropping {int((~ok).sum())} zero vectors (will be recomputed)")
            np.savez(cache, keys=keys[ok], emb=e[ok])
    sscd = SSCD(weights, name="sscd_ft")
    emb, bg = bench.embed(sscd)
    print(f"sscd_ft: {emb.shape[0]} images + {bg.shape[0]} background cached in {bench.cache_dir / 'sscd_ft.npz'}")


def part_pairs(bench: Benchmark, ds: Path, check: bool, k: int, workers: int) -> None:
    name = "sscd" if check else "sscd_ft"
    emb, bg = bench.embed(_Cached(name))
    zero = np.linalg.norm(emb, axis=1) < 1e-6
    if zero.any():
        raise SystemExit(f"{int(zero.sum())} zero vectors in the {name} cache: run --part embed first")
    phash = embed_cached(_Cached("phash"), bench.image_keys, bench.image_paths(), bench.cache_dir)
    old = pd.read_parquet(ROOT / "runs" / f"fusion_{ds.name}" / "pairs.parquet")
    prev = out_dir(ds, check) / "pairs.parquet"
    if prev.exists():
        old = pd.concat([old, pd.read_parquet(prev)], ignore_index=True)
    kp_cache = old.set_index(["query_path", "ref_path"])[KP_COLS]
    kp_cache = kp_cache[~kp_cache.index.duplicated()]
    p08 = _load_script("08_pair_features.py")

    frames = []
    for split in ("train", "val", "test"):
        view = bench.split(split)
        q_s, r_s = emb[view.query_rows], emb[view.ref_rows]
        retr = search_cosine(q_s, r_s, k)
        bg_s = p08.kth_background(q_s, bg)
        norm = normalize_with_background(retr, q_s, bg)
        q_h, r_h = phash[view.query_rows], phash[view.ref_rows]
        n = retr.ref_idx.shape[0]
        qi, ri = np.repeat(np.arange(n), k), retr.ref_idx.ravel()
        ham = np.minimum(np.bitwise_count((q_h[qi, 0] ^ r_h[ri, 0]).view(np.uint64)),
                         np.bitwise_count((q_h[qi, 0] ^ r_h[ri, 1]).view(np.uint64)))
        q = view.queries
        frame = pd.DataFrame({
            "split": split, "query_id": q["query_id"].to_numpy()[qi], "aug_type": q["aug_type"].to_numpy()[qi],
            "is_negative": q["is_negative"].to_numpy()[qi], "negative_kind": q["negative_kind"].to_numpy()[qi],
            "query_path": q["path"].to_numpy()[qi], "ref_id": view.refs["image_id"].to_numpy()[ri],
            "ref_path": view.refs["path"].to_numpy()[ri], "ref_kind": view.refs["kind"].to_numpy()[ri],
            "rank": np.tile(np.arange(k), n), "label": ri == np.repeat(view.gt, k),
            "sscd_raw": retr.scores.ravel(), "sscd_norm": norm.scores.ravel(), "sscd_bg": np.repeat(bg_s, k),
            "sscd_gap": np.repeat(retr.scores[:, 0] - retr.scores[:, 1], k), "phash_dist": ham.astype(np.int16),
            "clip_raw": 0.0, "clip_norm": 0.0,
        })
        idx = pd.MultiIndex.from_arrays([frame["query_path"], frame["ref_path"]])
        known = idx.isin(kp_cache.index)
        kp = pd.DataFrame(index=frame.index, columns=KP_COLS)
        kp.loc[known, KP_COLS] = kp_cache.loc[idx[known]].to_numpy()
        todo = frame.loc[~known]
        print(f"{split}: {n} queries, {len(frame)} pairs, keypoints reused {int(known.sum())}, new {len(todo)}", flush=True)
        if len(todo):
            jobs = [(str(bench.dataset / qp), [str(bench.dataset / p) for p in g["ref_path"]]) for qp, g in todo.groupby("query_path", sort=False)]
            with ProcessPoolExecutor(workers) as ex:
                res = list(ex.map(_kp_job, jobs, chunksize=8))
            for (qp, g), r in zip(todo.groupby("query_path", sort=False), res):
                kp.loc[g.index, KP_COLS] = pd.DataFrame(r, index=g.index)[KP_COLS].to_numpy()
        kp = kp.astype({c: float for c in KP_COLS if c != "kp_mirrored"}).astype({"kp_mirrored": bool, "kp_good": int, "kp_inliers": int})
        frames.append(pd.concat([frame, kp], axis=1))
    pairs = pd.concat(frames, ignore_index=True)
    pairs.to_parquet(out_dir(ds, check) / "pairs.parquet", index=False)
    print("->", out_dir(ds, check) / "pairs.parquet", pairs.shape)


def _fit(pairs: pd.DataFrame):
    train, val, test = (pairs[pairs["split"] == s].reset_index(drop=True) for s in ("train", "val", "test"))
    for name, d in (("train", train), ("val", val), ("test", test)):
        if not d["label"].any():
            raise SystemExit(f"no correct candidate in {name}: the {name} vectors are broken, re-run --part embed and --part pairs")
    results, models = {}, {}
    r_val = evaluate_pairs(val, val["sscd_norm"].to_numpy())
    results["sscd+norm (no model)"] = {"val": r_val, "test": evaluate_pairs(test, test["sscd_norm"].to_numpy(), thresholds_of(r_val))}
    for kind in ("lr", "gbm"):
        name = "sscd+phash+kp"
        m = FusionModel(FEATURE_SETS[name], kind).fit(train).calibrate(val)
        r_val = evaluate_pairs(val, m.predict(val))
        results[f"{kind}: {name}"] = {"val": r_val, "test": evaluate_pairs(test, m.predict(test), thresholds_of(r_val))}
        models[f"{kind}: {name}"] = m
    model = models[DEPLOYED]
    model.set_zones(query_table(val, model.predict(val)))
    return results, model, val, test


def val_score(r: dict) -> float:
    return r["operating_points"]["fpr1"]["recall"] + 0.1 * r["muap"]


def _qv(pairs: pd.DataFrame, p: np.ndarray, artists: dict) -> pd.DataFrame:
    t = query_table(pairs, p)
    return pd.DataFrame({"score": t["p_copy"].to_numpy(), "correct": t["label"].to_numpy().astype(bool),
                         "neg": t["is_negative"].to_numpy().astype(bool), "aug_type": t["aug_type"].to_numpy(),
                         "artist": t["query_id"].map(artists).to_numpy()})


def _m(v: pd.DataFrame, thr: float, zones: dict, rank: pd.DataFrame) -> dict:
    s, c, n = v["score"].to_numpy(), v["correct"].to_numpy(), v["neg"].to_numpy()
    rs, rc, rn = rank["score"].to_numpy(), rank["correct"].to_numpy(), rank["neg"].to_numpy()
    ot = _threshold_at_fpr(rs, rn, 0.01)
    from sklearn.metrics import roc_auc_score

    mask = (~rn & rc) | rn
    out = {"recall_val_thr": float(((s >= thr) & c)[~n].mean()), "fpr_val_thr": float((s[n] >= thr).mean()),
           "recall_oracle": float(((rs >= ot) & rc)[~rn].mean()), "auc": float(roc_auc_score(rc[mask], rs[mask])),
           "red_honest": float((s[n] >= zones["red"]).mean()), "yellow_or_red_honest": float((s[n] >= zones["yellow"]).mean()),
           "red_copies": float(((s >= zones["red"]) & c)[~n].mean())}
    for ty in ("collage", "fragment", "screenshot"):
        mk = ~n & (v["aug_type"].to_numpy() == ty)
        out[ty] = float(((s >= thr) & c)[mk].mean())
    return out


def part_fusion_compare(bench: Benchmark, ds: Path, check: bool, reps: int) -> None:
    od = out_dir(ds, check)
    pairs = add_derived(pd.read_parquet(od / "pairs.parquet"))
    results, model, val, test = _fit(pairs)
    joblib.dump(model, od / "fusion_model.joblib")
    v1_thr = json.loads((MODELS / "v1" / "thresholds.json").read_text(encoding="utf-8"))
    thresholds = {**v1_thr, "model": DEPLOYED, "features": model.features,
                  "zones": {k: (v if math.isfinite(v) else None) for k, v in model.thresholds.items()}}
    (od / "thresholds.json").write_text(json.dumps(thresholds, indent=2), encoding="utf-8")
    (od / "metrics.json").write_text(json.dumps(results, indent=2, default=float), encoding="utf-8")

    q = pd.read_parquet(ds / "queries.parquet")
    o = pd.read_parquet(ds / "originals.parquet")
    art = dict(zip(o["image_id"], o["artist"]))
    artists = dict(zip(q["query_id"], np.where(q["is_negative"], q["related_artist"], q["original_id"].map(art))))
    v1_model = joblib.load(MODELS / "v1" / "fusion_model.joblib")
    v1_pairs = add_derived(pd.read_parquet(ROOT / "runs" / f"fusion_{ds.name}" / "pairs.parquet"))
    v1v, v1t = (v1_pairs[v1_pairs["split"] == s].reset_index(drop=True) for s in ("val", "test"))
    zones_v1 = {k: (v if v is not None else math.inf) for k, v in v1_thr["zones"].items()}
    sides = {
        "v1 (deployed)": (_qv(v1v, v1_model.predict(v1v), artists), _qv(v1t, v1_model.predict(v1t), artists),
                          _qv(v1t, v1_model.raw(v1t), artists), zones_v1),
        "fine-tuned SSCD": (_qv(val, model.predict(val), artists), _qv(test, model.predict(test), artists),
                            _qv(test, model.raw(test), artists), {k: (v if math.isfinite(v) else math.inf) for k, v in model.thresholds.items()}),
    }
    thr = {k: _threshold_at_fpr(s[0]["score"].to_numpy(), s[0]["neg"].to_numpy(), 0.01) for k, s in sides.items()}
    point = {k: _m(s[1], thr[k], s[3], s[2]) for k, s in sides.items()}
    arts = np.array(sorted({a for s in sides.values() for a in s[1]["artist"].dropna()}))
    idx = {k: ({a: np.nonzero(s[1]["artist"].to_numpy() == a)[0] for a in arts}, {a: np.nonzero(s[2]["artist"].to_numpy() == a)[0] for a in arts})
           for k, s in sides.items()}
    rng = np.random.default_rng(0)
    diffs = []
    a_key, b_key = list(sides)
    for _ in range(reps):
        pick = rng.choice(arts, len(arts), replace=True)
        r = {}
        for k, s in sides.items():
            rows = np.concatenate([idx[k][0][a] for a in pick])
            rows_r = np.concatenate([idx[k][1][a] for a in pick])
            r[k] = _m(s[1].iloc[rows], thr[k], s[3], s[2].iloc[rows_r])
        diffs.append({m: r[b_key][m] - r[a_key][m] for m in r[a_key]})
    ci = {m: [float(np.percentile([d[m] for d in diffs], 2.5)), float(np.percentile([d[m] for d in diffs], 97.5))] for m in diffs[0]}

    v1_val = json.loads((ROOT / "runs" / f"fusion_{ds.name}" / "metrics.json").read_text(encoding="utf-8"))[DEPLOYED]["val"]
    vs_new, vs_old = val_score(results[DEPLOYED]["val"]), val_score(v1_val)
    better = (vs_new > vs_old and ci["recall_oracle"][1] > 0 and point[b_key]["recall_oracle"] >= point[a_key]["recall_oracle"]
              and point[b_key]["red_honest"] <= point[a_key]["red_honest"])
    verdict = {"better": bool(better), "val_score": {"v1": vs_old, "fine-tuned": vs_new}, "test": point,
               "difference_ci95 (fine-tuned - v1)": ci, "bootstrap": {"reps": reps, "unit": "artist", "n": int(len(arts))}}
    (od / "comparison.json").write_text(json.dumps(verdict, indent=2), encoding="utf-8")

    lab = {"recall_val_thr": "recall @ ≤1% FPR (val threshold)", "fpr_val_thr": "actual same-artist FPR there",
           "recall_oracle": "recall @ 1% FPR (oracle)", "auc": "AUC copy vs same-artist work",
           "red_honest": "same-artist works in the red zone", "yellow_or_red_honest": "same-artist works in red or yellow",
           "red_copies": "copies in the red zone", "collage": "collage", "fragment": "fragment", "screenshot": "screenshot"}
    L = ["# Whole pipeline: v1 vs fine-tuned SSCD (`20_finetuned_pipeline.py`)", "",
         f"Both: top-5 candidates, pHash, SIFT + RANSAC, `{DEPLOYED}`, isotonic calibration and zones on val. Test split, "
         f"paired bootstrap over {len(arts)} artists ({reps} resamples).", "",
         "| metric | v1 (deployed) | fine-tuned SSCD | difference [95% CI] |", "|---|---|---|---|",
         *(f"| {lab[m]} | {point[a_key][m]:.3f} | {point[b_key][m]:.3f} | {point[b_key][m] - point[a_key][m]:+.3f} [{ci[m][0]:+.3f}; {ci[m][1]:+.3f}] |"
           for m in point[a_key]),
         "", f"Selection score on val (recall@FPR1% + 0.1·muAP): v1 {vs_old:.4f}, fine-tuned {vs_new:.4f}.", "",
         f"**Verdict: {'BETTER - export as a new model version' if better else 'NOT better - keep v1'}.**", ""]
    (od / "summary.md").write_text("\n".join(L), encoding="utf-8")
    print("\n".join(L))


def part_export(bench: Benchmark, ds: Path, version: str, weights: Path, force: bool) -> None:
    od = out_dir(ds, False)
    cmp_ = json.loads((od / "comparison.json").read_text(encoding="utf-8"))
    if not cmp_["better"] and not force:
        raise SystemExit("comparison says the fine-tuned pipeline is not better than v1: nothing exported")
    out = MODELS / version
    if out.exists() and any(out.iterdir()):
        raise SystemExit(f"{out} already exists; choose another --version")
    out.mkdir(parents=True)
    exp = _load_script("10_export_model.py")
    shutil.copy2(weights, out / weights.name)
    np.save(out / "background_sscd.npy", exp.cached_background(bench, "sscd_ft"))
    shutil.copy2(od / "fusion_model.joblib", out / "fusion_model.joblib")
    thresholds = json.loads((od / "thresholds.json").read_text(encoding="utf-8"))
    (out / "thresholds.json").write_text(json.dumps(thresholds, indent=2), encoding="utf-8")
    metrics = json.loads((od / "metrics.json").read_text(encoding="utf-8"))
    chosen, base = metrics[DEPLOYED]["test"], metrics["sscd+norm (no model)"]["test"]
    op = lambda r, n: r["operating_points"].get(f"{n}_from_val", r["operating_points"][n])
    files = sorted(p.name for p in out.iterdir() if p.is_file())
    model = joblib.load(out / "fusion_model.joblib")
    manifest = {
        "version": version, "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "dataset": ds.name,
        "sscd_weights": weights.name,
        "sscd_weights_url": None,
        "sscd_base": "sscd_disc_mixup, fine-tuned on illustrations (research/scripts/14_finetune_sscd.py)",
        "fusion_model": DEPLOYED, "features": model.features, "uses_clip": False, "background_size": int(len(bench.bg_keys)),
        "files": {n: exp.sha256(out / n) for n in files},
        "test_metrics": {"muap": chosen["muap"], "recall_at_fpr1_val_threshold": op(chosen, "fpr1")["recall"],
                         "hard_negative_fpr_at_that_threshold": op(chosen, "fpr1")["hard_negative_fpr"].get("all"),
                         "recall_at_fpr1_oracle": chosen["operating_points"]["fpr1"]["recall"],
                         "auc_copy_vs_hard_negative": chosen["auc_copy_vs_hard_negative"],
                         "recall_by_type_at_fpr1": op(chosen, "fpr1")["recall_by_type"]},
        "compared_with": {"v1": cmp_["test"]["v1 (deployed)"], "this": cmp_["test"]["fine-tuned SSCD"],
                          "difference_ci95": cmp_["difference_ci95 (fine-tuned - v1)"]},
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    card = exp.model_card(manifest, thresholds, chosen, base).replace(
        "1. SSCD (`sscd_disc_mixup`, Pizzi et al. 2022) 512-d descriptor",
        "1. SSCD (`sscd_disc_mixup`, Pizzi et al. 2022, layer3-4 and projection fine-tuned on illustrations) 512-d descriptor")
    card += ("\n## Versus v1\n\n" + (od / "summary.md").read_text(encoding="utf-8").split("\n", 2)[2] +
             "\nSwitching from v1 changes the descriptor: published works must be re-indexed "
             "(`POST /api/copycheck/reindex`), otherwise new uploads are compared with v1 vectors.\n")
    (out / "MODEL_CARD.md").write_text(card, encoding="utf-8")
    print(f"-> {out}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dataset", type=Path, default=Path("data/processed/artbench_v1"))
    ap.add_argument("--catalog", type=Path, default=Path("data/manifests/catalog.parquet"))
    ap.add_argument("--weights", type=Path, default=FT_WEIGHTS)
    ap.add_argument("--part", required=True, choices=["all", "embed", "pairs", "fusion", "export"])
    ap.add_argument("--check-v1", action="store_true", help="use the original SSCD vectors: must reproduce v1")
    ap.add_argument("--version", default="v2")
    ap.add_argument("--force", action="store_true", help="export even if not better (do not)")
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 1))
    ap.add_argument("--reps", type=int, default=1000)
    args = ap.parse_args()
    os.chdir(ROOT)
    bench = Benchmark(args.dataset, args.catalog, splits=("train", "val", "test"))
    parts = ["embed", "pairs", "fusion"] if args.part == "all" else [args.part]
    if args.check_v1 and "embed" in parts:
        parts.remove("embed")
    for p in parts:
        if p == "embed":
            part_embed(bench, args.weights)
        elif p == "pairs":
            part_pairs(bench, args.dataset, args.check_v1, args.k, args.workers)
        elif p == "fusion":
            part_fusion_compare(bench, args.dataset, args.check_v1, args.reps)
        else:
            part_export(bench, args.dataset, args.version, args.weights, args.force)


if __name__ == "__main__":
    main()
