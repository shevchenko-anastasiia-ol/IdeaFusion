"""Класичні перевірки й межі методу: dHash, ORB проти SIFT, ключові точки пласких робіт, малі фрагменти.

Запуск (кожна частина продовжує з місця зупинки, --budget обмежує час у секундах):
    uv run python scripts/12_local_baselines.py --part dhash
    uv run python scripts/12_local_baselines.py --part orb
    uv run python scripts/12_local_baselines.py --part kpstats
    uv run python scripts/12_local_baselines.py --part fragsweep
    uv run python scripts/12_local_baselines.py --part eval
    uv run python scripts/12_local_baselines.py --part report

Результати: runs/local_<dataset>/
"""

from __future__ import annotations

import argparse
import json
import math
import os
import time
from pathlib import Path

import cv2
import imagehash
import numpy as np
import pandas as pd
from PIL import Image, ImageOps

from copydet import keypoints as K
from copydet.benchmark import Benchmark, thresholds_of
from copydet.evaluation import _threshold_at_fpr, evaluate, search_phash
from copydet.imageio import load_rgb

ROOT = Path(__file__).resolve().parents[1]
FRAG_AREAS = (0.02, 0.05, 0.10, 0.20, 0.40)
HARD = ("collage", "fragment", "screenshot", "crop")


def od(ds: Path) -> Path:
    d = ROOT / "runs" / f"local_{ds.name}"
    d.mkdir(parents=True, exist_ok=True)
    return d


class Budget:
    def __init__(self, seconds: float):
        self.end = time.time() + seconds

    def left(self) -> bool:
        return time.time() < self.end


def _append(path: Path, rows: list[dict]) -> None:
    if not rows:
        return
    new = pd.DataFrame(rows)
    if path.exists():
        new = pd.concat([pd.read_parquet(path), new], ignore_index=True)
    new.to_parquet(path, index=False)


def _done(path: Path, col: str) -> set:
    return set(pd.read_parquet(path)[col]) if path.exists() else set()


def _to_int64(h: imagehash.ImageHash) -> int:
    v = 0
    for b in h.hash.flatten():
        v = (v << 1) | int(b)
    return int(np.array(v, dtype=np.uint64).view(np.int64))


def part_dhash(ds: Path, catalog: Path, budget: Budget) -> None:
    bench = Benchmark(ds, catalog)
    cache = od(ds) / "dhash_cache.parquet"
    done = _done(cache, "key")
    rows = []
    for key, path in zip(bench.image_keys, bench.image_paths()):
        if key in done:
            continue
        if not budget.left():
            break
        img = load_rgb(path)
        t0 = time.perf_counter()
        h, hm = imagehash.dhash(img, hash_size=8), imagehash.dhash(ImageOps.mirror(img), hash_size=8)
        rows.append({"key": key, "dhash": _to_int64(h), "dhash_mirror": _to_int64(hm), "ms": 1000 * (time.perf_counter() - t0)})
        if len(rows) >= 500:
            _append(cache, rows)
            rows = []
    _append(cache, rows)
    n = len(_done(cache, "key"))
    print(f"dhash: {n}/{len(bench.image_keys)} images")
    if n < len(bench.image_keys):
        print("not finished - run the same command again")
        return

    c = pd.read_parquet(cache).set_index("key").loc[bench.image_keys]
    emb = c[["dhash", "dhash_mirror"]].to_numpy().astype(np.int64)
    results = {}
    for split in ("val", "test"):
        view = bench.split(split)
        q, r = emb[view.query_rows], emb[view.ref_rows]
        retr = search_phash(q, r[:, [0, 1]], 10)
        tt = thresholds_of(results["val"]) if split == "test" else None
        results[split] = evaluate(retr, view.gt, view.queries, transfer_thresholds=tt)
    results["ms_per_image"] = float(c["ms"].median())
    (od(ds) / "dhash_metrics.json").write_text(json.dumps(results, indent=2, default=float), encoding="utf-8")
    print("dhash test muAP", round(results["test"]["muap"], 3))


ORB_N = 2000
ORB_RATIO = 0.8


def orb_extract(img: Image.Image) -> K.Features:
    scale = K.SIDE / max(img.size)
    w, h = max(1, round(img.width * scale)), max(1, round(img.height * scale))
    gray = np.asarray(img.convert("L").resize((w, h), Image.Resampling.BICUBIC))
    kps, desc = cv2.ORB_create(nfeatures=ORB_N).detectAndCompute(gray, None)
    if desc is None:
        return K.Features(np.zeros((0, 2), np.float32), np.zeros((0, 32), np.uint8), (w, h))
    return K.Features(np.array([k.pt for k in kps], np.float32), desc, (w, h))


def orb_match_one(q: K.Features, r: K.Features) -> dict:
    if len(q.desc) < 2 or len(r.desc) < 2:
        return dict(K.EMPTY)
    knn = cv2.BFMatcher(cv2.NORM_HAMMING).knnMatch(q.desc, r.desc, k=2)
    good = [m for m, *rest in knn if rest and m.distance < ORB_RATIO * rest[0].distance]
    out = dict(K.EMPTY, kp_good=len(good))
    if len(good) < 4:
        return out
    src, dst = q.pts[[m.queryIdx for m in good]], r.pts[[m.trainIdx for m in good]]
    model, mask = cv2.estimateAffinePartial2D(src, dst, method=cv2.RANSAC, ransacReprojThreshold=K.RANSAC_PX,
                                              maxIters=2000, confidence=0.99)
    if model is None or mask is None:
        return out
    scale = float(np.hypot(model[0, 0], model[1, 0]))
    if not K.MIN_SCALE <= scale <= K.MAX_SCALE:
        return out
    inl = mask.ravel().astype(bool)
    q_cov, _ = K._coverage(src[inl], q.size)
    r_cov, r_center = K._coverage(dst[inl], r.size)
    out.update(kp_inliers=int(inl.sum()), kp_inlier_ratio=float(inl.mean()), kp_q_cov=q_cov, kp_r_cov=r_cov,
               kp_r_center_cov=r_center, kp_scale=scale)
    return out


def orb_match(q_img: Image.Image, r_feat: K.Features) -> dict:
    a = orb_match_one(orb_extract(q_img), r_feat)
    b = orb_match_one(orb_extract(ImageOps.mirror(q_img)), r_feat)
    return b if b["kp_inliers"] > a["kp_inliers"] else a


def _top1_pairs(ds: Path) -> pd.DataFrame:
    pairs = pd.read_parquet(ROOT / "runs" / f"fusion_{ds.name}" / "pairs.parquet")
    return pairs[(pairs["rank"] == 0) & pairs["split"].isin(["val", "test"])].reset_index(drop=True)


def part_orb(ds: Path, budget: Budget) -> None:
    pairs = _top1_pairs(ds)
    cache = od(ds) / "orb_pairs.parquet"
    done = _done(cache, "query_id")
    ref_cache: dict[str, K.Features] = {}
    rows, timed = [], len(done)
    for _, p in pairs.iterrows():
        if p["query_id"] in done:
            continue
        if not budget.left():
            break
        q_img = load_rgb(ds / p["query_path"])
        r_img = load_rgb(ds / p["ref_path"])
        t0 = time.perf_counter()
        rf = ref_cache.get(p["ref_path"]) or orb_extract(r_img)
        ref_cache[p["ref_path"]] = rf
        m = orb_match(q_img, orb_extract(r_img) if timed < 200 else rf)
        orb_ms = 1000 * (time.perf_counter() - t0)
        row = {"query_id": p["query_id"], **{f"orb_{k[3:]}": v for k, v in m.items()}, "orb_ms": orb_ms}
        if timed < 200:
            t0 = time.perf_counter()
            K.match(K.extract_with_mirror(q_img), K.extract(r_img))
            row["sift_ms"] = 1000 * (time.perf_counter() - t0)
            timed += 1
        rows.append(row)
        if len(rows) >= 300:
            _append(cache, rows)
            rows = []
    _append(cache, rows)
    print(f"orb: {len(_done(cache, 'query_id'))}/{len(pairs)} pairs")


def _lr_eval(val: pd.DataFrame, test: pd.DataFrame, feats: list[str]) -> dict:
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    m = make_pipeline(StandardScaler(), LogisticRegression(max_iter=5000)).fit(val[feats], val["label"])
    sv, st = m.predict_proba(val[feats])[:, 1], m.predict_proba(test[feats])[:, 1]
    return _op(val, sv, test, st)


def _op(val: pd.DataFrame, sv: np.ndarray, test: pd.DataFrame, st: np.ndarray) -> dict:
    thr = _threshold_at_fpr(sv, val["is_negative"].to_numpy(), 0.01)
    fire = st >= thr
    pos = ~test["is_negative"].to_numpy()
    tp = fire & test["label"].to_numpy()
    out = {"recall": float(tp[pos].mean()), "fpr": float(fire[~pos].mean())}
    for ty in HARD:
        mk = pos & (test["aug_type"].to_numpy() == ty)
        out[ty] = float(tp[mk].mean())
    return out


def eval_orb(ds: Path) -> dict:
    pairs = _top1_pairs(ds).merge(pd.read_parquet(od(ds) / "orb_pairs.parquet"), on="query_id")
    pairs["sift_inliers_log"] = np.log1p(pairs["kp_inliers"])
    pairs["orb_inliers_log"] = np.log1p(pairs["orb_inliers"])
    val, test = pairs[pairs["split"] == "val"], pairs[pairs["split"] == "test"]
    sift_f = ["sscd_norm", "sift_inliers_log", "kp_inlier_ratio", "kp_q_cov", "kp_r_cov", "kp_r_center_cov"]
    orb_f = ["sscd_norm", "orb_inliers_log", "orb_inlier_ratio", "orb_q_cov", "orb_r_cov", "orb_r_center_cov"]
    res = {
        "n_pairs": {"val": int(len(val)), "test": int(len(test))},
        "inliers only": {
            "SIFT": _op(val, val["kp_inliers"].to_numpy(), test, test["kp_inliers"].to_numpy()),
            "ORB": _op(val, val["orb_inliers"].to_numpy(), test, test["orb_inliers"].to_numpy()),
        },
        "SSCD+norm + verifier (LR on val)": {
            "SSCD+norm alone": _op(val, val["sscd_norm"].to_numpy(), test, test["sscd_norm"].to_numpy()),
            "SIFT": _lr_eval(val, test, sift_f),
            "ORB": _lr_eval(val, test, orb_f),
        },
        "median_inliers_true_copy": {
            "SIFT": float(test.loc[test["label"], "kp_inliers"].median()),
            "ORB": float(test.loc[test["label"], "orb_inliers"].median()),
        },
        "ms_per_pair_median": {"SIFT": float(pairs["sift_ms"].median()), "ORB": float(pairs["orb_ms"].median())},
        "timed_pairs": int(pairs["sift_ms"].notna().sum()),
    }
    (od(ds) / "orb_metrics.json").write_text(json.dumps(res, indent=2), encoding="utf-8")
    return res


def part_kpstats(ds: Path, budget: Budget) -> None:
    o = pd.read_parquet(ds / "originals.parquet")
    o = o[o["split"] == "test"]
    cache = od(ds) / "kpstats.parquet"
    done = _done(cache, "image_id")
    rows = []
    for _, r in o.iterrows():
        if r["image_id"] in done:
            continue
        if not budget.left():
            break
        img = load_rgb(ds / r["path"])
        f = K.extract(img)
        gray = np.asarray(img.convert("L").resize(f.size))
        edges = cv2.Canny(gray, 100, 200)
        small = np.asarray(img.resize((64, 64)).quantize(colors=256))
        rows.append({"image_id": r["image_id"], "sift_kp": len(f.pts), "edge_density": float((edges > 0).mean()),
                     "colors_64px": int(len(np.unique(small)))})
    _append(cache, rows)
    print(f"kpstats: {len(_done(cache, 'image_id'))}/{len(o)} originals")


def _crop_area(img: Image.Image, area: float, rng: np.random.Generator) -> Image.Image:
    ar = rng.uniform(0.6, 1.6)
    w = min(1.0, math.sqrt(area * ar))
    h = min(1.0, area / w)
    x, y = rng.uniform(0, 1 - w), rng.uniform(0, 1 - h)
    W, H = img.size
    return img.crop((round(x * W), round(y * H), round((x + w) * W), round((y + h) * H)))


def part_fragsweep(ds: Path, budget: Budget) -> None:
    o = pd.read_parquet(ds / "originals.parquet")
    o = o[o["split"] == "test"].reset_index(drop=True)
    q = pd.read_parquet(ds / "queries.parquet")
    negs = q[q["is_negative"] & (q["split"] == "test")]
    cache = od(ds) / "fragsweep.parquet"
    done = _done(cache, "image_id")
    rows = []
    for i, r in o.iterrows():
        if r["image_id"] in done:
            continue
        if not budget.left():
            break
        rng = np.random.default_rng(i)
        orig = load_rgb(ds / r["path"])
        f_orig = K.extract(orig)
        f_negs = [K.extract(load_rgb(ds / p)) for p in negs.loc[negs["related_artist"] == r["artist"], "path"].head(5)]
        for area in FRAG_AREAS:
            frag = _crop_area(orig, area, rng)
            qf = K.extract_with_mirror(frag)
            m = K.match(qf, f_orig)
            neg_best = max((K.match(qf, fn)["kp_inliers"] for fn in f_negs), default=0)
            rows.append({"image_id": r["image_id"], "area": area, "inliers": m["kp_inliers"],
                         "neg_inliers_max": neg_best, "n_negs": len(f_negs)})
    _append(cache, rows)
    print(f"fragsweep: {len(_done(cache, 'image_id'))}/{len(o)} originals")


def eval_e7(ds: Path) -> dict:
    res = {}
    fs = od(ds) / "fragsweep.parquet"
    if fs.exists():
        f = pd.read_parquet(fs)
        thr = K_MIN = 15
        g = f.groupby("area")
        res["fragsweep"] = {
            "min_inliers": K_MIN,
            "n_originals": int(f["image_id"].nunique()),
            "by_area": {
                f"{a:.2f}": {
                    "found_share": float((d["inliers"] >= thr).mean()),
                    "median_inliers": float(d["inliers"].median()),
                    "false_match_share_hard_neg": float((d.loc[d["n_negs"] > 0, "neg_inliers_max"] >= thr).mean()),
                }
                for a, d in g
            },
        }
    ks = od(ds) / "kpstats.parquet"
    if ks.exists():
        k = pd.read_parquet(ks)
        k["tercile"] = pd.qcut(k["sift_kp"].rank(method="first"), 3, labels=["low", "mid", "high"])
        res["kpstats"] = {
            "terciles_sift_kp": {t: [int(d["sift_kp"].min()), int(d["sift_kp"].max())] for t, d in k.groupby("tercile", observed=True)},
            "corr_kp_edge_density": float(k["sift_kp"].corr(k["edge_density"])),
        }
        if fs.exists():
            m = f.merge(k[["image_id", "tercile"]], on="image_id")
            res["fragsweep_by_kp_tercile"] = {
                f"{t}": {f"{a:.2f}": float((d2["inliers"] >= 15).mean()) for a, d2 in d.groupby("area")}
                for t, d in m.groupby("tercile", observed=True)
            }
        an = ROOT / "runs" / f"fusion_{ds.name}" / "pairs.parquet"
        try:
            import joblib

            model = joblib.load(ROOT.parent / "models" / "v1" / "fusion_model.joblib")
            from copydet.fusion import add_derived, query_table

            pairs = add_derived(pd.read_parquet(an))
            val, test = pairs[pairs["split"] == "val"], pairs[pairs["split"] == "test"]
            qv, qt = query_table(val, model.predict(val)), query_table(test, model.predict(test))
            thr = _threshold_at_fpr(qv["p_copy"].to_numpy(), qv["is_negative"].to_numpy(), 0.01)
            qq = pd.read_parquet(ds / "queries.parquet")[["query_id", "original_id"]]
            qt = qt.merge(qq, on="query_id").merge(k[["image_id", "tercile"]], left_on="original_id", right_on="image_id")
            qt["found"] = (qt["p_copy"] >= thr) & qt["label"]
            res["fused_recall_by_kp_tercile"] = {
                ty: {str(t): float(d["found"].mean()) for t, d in qt[qt["aug_type"] == ty].groupby("tercile", observed=True)}
                for ty in ("fragment", "collage", "screenshot", "crop")
            }
        except Exception as e:
            res["fused_recall_by_kp_tercile_error"] = repr(e)
    (od(ds) / "e7_metrics.json").write_text(json.dumps(res, indent=2), encoding="utf-8")
    return res


def f3(x) -> str:
    return "—" if x is None or (isinstance(x, float) and not math.isfinite(x)) else f"{x:.3f}"


def part_report(ds: Path) -> None:
    d = od(ds)
    L = ["# Classical baselines and limits of the method (`12_local_baselines.py`)", ""]
    if (d / "dhash_metrics.json").exists():
        m = json.loads((d / "dhash_metrics.json").read_text(encoding="utf-8"))
        b = json.loads((ROOT / "runs" / f"baselines_{ds.name}" / "metrics.json").read_text(encoding="utf-8"))
        ph = b.get("phash", {}).get("test") if isinstance(b.get("phash"), dict) else None
        t = m["test"]
        f1 = t["operating_points"].get("fpr1_from_val", t["operating_points"]["fpr1"])
        L += ["## A1: dHash vs pHash, test (both with the mirrored hash, thresholds from val)", "",
              "| type | pHash | dHash |", "|---|---|---|"]
        ph_types = {}
        if ph:
            ph_types = ph["operating_points"].get("fpr1_from_val", ph["operating_points"]["fpr1"])["recall_by_type"]
        for ty in sorted(f1["recall_by_type"]):
            L.append(f"| {ty} | {f3(ph_types.get(ty))} | {f3(f1['recall_by_type'][ty])} |")
        L += ["", f"dHash: muAP {f3(t['muap'])}, recall @ hard-neg FPR ≤ 1% {f3(f1['recall'])} "
              f"(actual FPR {f3(f1['hard_negative_fpr'].get('all'))}), AUC {f3(t['auc_copy_vs_hard_negative'])}, "
              f"{m['ms_per_image']:.1f} ms/image (two hashes)." + (f" pHash: muAP {f3(ph['muap'])}." if ph else ""), ""]
    if (d / "orb_metrics.json").exists():
        m = json.loads((d / "orb_metrics.json").read_text(encoding="utf-8"))
        L += ["## A3: ORB vs SIFT on the top-1 SSCD+norm candidate", "",
              f"Pairs: val {m['n_pairs']['val']}, test {m['n_pairs']['test']}. Threshold for ≤1% hard-negative FPR on val.", "",
              "| verifier | recall | actual FPR | crop | fragment | collage | screenshot |", "|---|---|---|---|---|---|---|"]
        for grp, rows in (("inliers only", m["inliers only"]), ("with SSCD+norm", m["SSCD+norm + verifier (LR on val)"])):
            for k, v in rows.items():
                L.append(f"| {k} ({grp}) | {f3(v['recall'])} | {f3(v['fpr'])} | {f3(v['crop'])} | {f3(v['fragment'])} | {f3(v['collage'])} | {f3(v['screenshot'])} |")
        L += ["", f"Median inliers on true copies: SIFT {m['median_inliers_true_copy']['SIFT']:.0f}, ORB {m['median_inliers_true_copy']['ORB']:.0f}. "
              f"Time per pair (extraction of both images + matching, with mirror; median of {m['timed_pairs']} pairs, this CPU): "
              f"SIFT {m['ms_per_pair_median']['SIFT']:.0f} ms, ORB {m['ms_per_pair_median']['ORB']:.0f} ms.", ""]
    if (d / "e7_metrics.json").exists():
        m = json.loads((d / "e7_metrics.json").read_text(encoding="utf-8"))
        if "fragsweep" in m:
            fs = m["fragsweep"]
            L += ["## E7: how small a fragment the keypoint check still finds (A3 alone, original among candidates)", "",
                  f"{fs['n_originals']} test originals; found = at least {fs['min_inliers']} inliers.", "",
                  "| fragment area | found | median inliers | false match on a same-artist work |", "|---|---|---|---|",
                  *(f"| {float(a):.0%} | {f3(v['found_share'])} | {v['median_inliers']:.0f} | {f3(v['false_match_share_hard_neg'])} |"
                    for a, v in fs["by_area"].items()), ""]
        if "kpstats" in m:
            ks = m["kpstats"]
            L += ["## E7: flat / minimalist works (few keypoints)", "",
                  "SIFT keypoints per test original, terciles: " + ", ".join(f"{t} {a}–{b}" for t, (a, b) in ks["terciles_sift_kp"].items())
                  + f"; correlation with edge density {ks['corr_kp_edge_density']:.2f}.", ""]
            if "fragsweep_by_kp_tercile" in m:
                areas = list(next(iter(m["fragsweep_by_kp_tercile"].values())))
                L += ["Fragment found (A3 alone) by keypoint tercile of the original:", "",
                      "| tercile | " + " | ".join(f"{float(a):.0%}" for a in areas) + " |", "|---|" + "---|" * len(areas),
                      *(f"| {t} | " + " | ".join(f3(v[a]) for a in areas) + " |" for t, v in m["fragsweep_by_kp_tercile"].items()), ""]
            if "fused_recall_by_kp_tercile" in m:
                L += ["Deployed model (val threshold for ≤1% FPR) on the real test queries, by keypoint tercile of the original:", "",
                      "| type | low | mid | high |", "|---|---|---|---|",
                      *(f"| {ty} | {f3(v.get('low'))} | {f3(v.get('mid'))} | {f3(v.get('high'))} |" for ty, v in m["fused_recall_by_kp_tercile"].items()), ""]
    (d / "summary.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    print(f"-> {d / 'summary.md'}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dataset", type=Path, default=Path("data/processed/artbench_v1"))
    ap.add_argument("--catalog", type=Path, default=Path("data/manifests/catalog.parquet"))
    ap.add_argument("--part", required=True, choices=["dhash", "orb", "kpstats", "fragsweep", "eval", "report"])
    ap.add_argument("--budget", type=float, default=1e9, help="seconds of work per call (resumable)")
    args = ap.parse_args()
    os.chdir(ROOT)
    cv2.setNumThreads(1)
    b = Budget(args.budget)
    if args.part == "dhash":
        part_dhash(args.dataset, args.catalog, b)
    elif args.part == "orb":
        part_orb(args.dataset, b)
    elif args.part == "kpstats":
        part_kpstats(args.dataset, b)
    elif args.part == "fragsweep":
        part_fragsweep(args.dataset, b)
    elif args.part == "eval":
        if (od(args.dataset) / "orb_pairs.parquet").exists():
            print(json.dumps(eval_orb(args.dataset), indent=1)[:1500])
        print(json.dumps(eval_e7(args.dataset), indent=1)[:3000])
    else:
        part_report(args.dataset)


if __name__ == "__main__":
    main()
