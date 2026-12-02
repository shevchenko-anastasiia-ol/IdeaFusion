"""Більше кандидатів (K до 10) і LightGlue замість SIFT для перевірки ключових точок.

Потрібні картинки набору (data/processed/<dataset>/) і результат 08_pair_features.py.
Запуск (кожна частина продовжує з місця зупинки):
    uv run python scripts/24_k10_lightglue.py --part k10 --workers 6            # SIFT для кандидатів 6-10, ~20-40 хв
    uv run --with kornia python scripts/24_k10_lightglue.py --part lightglue    # LightGlue на складних типах, ~30-60 хв на CPU
    uv run python scripts/24_k10_lightglue.py --part report

Результати: runs/k10_lightglue_<dataset>/ (pairs_k10.parquet, ksweep10.json, lightglue_pairs.parquet, summary.md)
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import cv2
import joblib
import numpy as np
import pandas as pd
from PIL import Image, ImageOps

from copydet import descriptors as D
from copydet import keypoints as K
from copydet.benchmark import Benchmark
from copydet.evaluation import _threshold_at_fpr, normalize_with_background, search_cosine
from copydet.fusion import add_derived
from copydet.imageio import load_rgb

ROOT = Path(__file__).resolve().parents[1]
HARD = ("collage", "screenshot", "fragment")
KP_COLS = ["kp_good", "kp_inliers", "kp_inlier_ratio", "kp_q_cov", "kp_r_cov", "kp_r_center_cov", "kp_scale", "kp_mirrored"]


def _load_module(name: str, file: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / file)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def out_dir(ds: Path) -> Path:
    d = ROOT / "runs" / f"k10_lightglue_{ds.name}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def deployed_model():
    return joblib.load(ROOT.parent / "models" / "v1" / "fusion_model.joblib")


# ---------- K = 10 with SIFT ----------

_REF: dict[str, K.Features] = {}


def _ref_feat(path: str) -> K.Features:
    f = _REF.get(path)
    if f is None:
        if len(_REF) > 600:
            _REF.pop(next(iter(_REF)))
        f = _REF[path] = K.extract(load_rgb(path))
    return f


def _sift_job(job: tuple[str, list[str]]) -> list[dict]:
    q, refs = job
    qf = K.extract_with_mirror(load_rgb(q))
    return [K.match(qf, _ref_feat(r)) for r in refs]


def candidates_k(bench: Benchmark, split: str, k: int, sscd, sscd_bg, phash) -> pd.DataFrame:
    view = bench.split(split)
    q_s, r_s = sscd[view.query_rows], sscd[view.ref_rows]
    retr = search_cosine(q_s, r_s, k)
    norm = normalize_with_background(retr, q_s, sscd_bg)
    q_h, r_h = phash[view.query_rows], phash[view.ref_rows]
    n = retr.ref_idx.shape[0]
    qi, ri = np.repeat(np.arange(n), k), retr.ref_idx.ravel()
    ham = np.minimum(np.bitwise_count((q_h[qi, 0] ^ r_h[ri, 0]).view(np.uint64)),
                     np.bitwise_count((q_h[qi, 0] ^ r_h[ri, 1]).view(np.uint64)))
    q = view.queries
    return pd.DataFrame({
        "split": split,
        "query_id": q["query_id"].to_numpy()[qi],
        "aug_type": q["aug_type"].to_numpy()[qi],
        "is_negative": q["is_negative"].to_numpy()[qi],
        "query_path": q["path"].to_numpy()[qi],
        "ref_id": view.refs["image_id"].to_numpy()[ri],
        "ref_path": view.refs["path"].to_numpy()[ri],
        "rank": np.tile(np.arange(k), n),
        "label": ri == np.repeat(view.gt, k),
        "sscd_raw": retr.scores.ravel(),
        "sscd_norm": norm.scores.ravel(),
        "sscd_gap": np.repeat(retr.scores[:, 0] - retr.scores[:, 1], k),
        "phash_dist": ham.astype(np.int16),
    })


def part_k10(args) -> None:
    od = out_dir(args.dataset)
    bench = Benchmark(args.dataset, args.catalog, splits=("val", "test"))
    sscd, sscd_bg = bench.embed(D.SSCD(args.sscd_weights))
    phash, _ = bench.embed(D.PHash(), with_background=False)
    old = pd.read_parquet(ROOT / "runs" / f"fusion_{args.dataset.name}" / "pairs.parquet")
    cache = od / "sift_extra.parquet"
    done = pd.read_parquet(cache) if cache.exists() else pd.DataFrame(columns=["query_path", "ref_path", *KP_COLS])

    frames = []
    for split in ("val", "test"):
        f = candidates_k(bench, split, 10, sscd, sscd_bg, phash)
        known = old.loc[old["split"] == split, ["query_id", "ref_id", *KP_COLS]]
        f = f.merge(known, on=["query_id", "ref_id"], how="left")
        f = f.merge(done, on=["query_path", "ref_path"], how="left", suffixes=("", "_new"))
        for c in KP_COLS:
            f[c] = f[c].where(f[c].notna(), f[f"{c}_new"])
        f = f.drop(columns=[f"{c}_new" for c in KP_COLS])
        frames.append(f)
    pairs = pd.concat(frames, ignore_index=True)

    todo = pairs[pairs["kp_inliers"].isna()]
    print(f"pairs {len(pairs)}, SIFT already known {len(pairs) - len(todo)}, to compute {len(todo)}", flush=True)
    jobs = [(str(bench.dataset / qp), [str(bench.dataset / p) for p in g["ref_path"]], g["ref_path"].tolist())
            for qp, g in todo.groupby("query_path", sort=False)]
    t0, rows = time.time(), []
    with ProcessPoolExecutor(args.workers) as ex:
        for i, ((qp, _, rel), res) in enumerate(zip(jobs, ex.map(_sift_job, [(j[0], j[1]) for j in jobs], chunksize=4))):
            qrel = Path(qp).relative_to(bench.dataset).as_posix()
            rows += [{"query_path": qrel, "ref_path": r, **m} for r, m in zip(rel, res)]
            if len(rows) >= 2000 or i == len(jobs) - 1:
                done = pd.concat([done, pd.DataFrame(rows)], ignore_index=True)
                done.to_parquet(cache, index=False)
                rows = []
                print(f"  {i + 1}/{len(jobs)} queries, {time.time() - t0:.0f}s", flush=True)
            if args.budget and time.time() - t0 > args.budget:
                break
    if rows:
        done = pd.concat([done, pd.DataFrame(rows)], ignore_index=True)
        done.to_parquet(cache, index=False)
    pairs = pd.concat(frames, ignore_index=True)
    pairs = pairs.merge(done, on=["query_path", "ref_path"], how="left", suffixes=("", "_new"))
    for c in KP_COLS:
        pairs[c] = pairs[c].where(pairs[c].notna(), pairs[f"{c}_new"])
    pairs = pairs.drop(columns=[f"{c}_new" for c in KP_COLS])
    if pairs["kp_inliers"].isna().any():
        print(f"{int(pairs['kp_inliers'].isna().sum())} pairs still without SIFT - run the same command again")
        return
    pairs[KP_COLS[:-1]] = pairs[KP_COLS[:-1]].astype(float)
    pairs["kp_mirrored"] = pairs["kp_mirrored"].astype(bool)
    pairs.to_parquet(od / "pairs_k10.parquet", index=False)

    fa = _load_module("fa", "11_fusion_analysis.py")
    q = pd.read_parquet(args.dataset / "queries.parquet")
    o = pd.read_parquet(args.dataset / "originals.parquet")
    art = dict(zip(o["image_id"], o["artist"]))
    q["artist"] = np.where(q["is_negative"], q["related_artist"], q["original_id"].map(art))
    pairs = add_derived(pairs.merge(q[["query_id", "artist"]], on="query_id", how="left"))
    model = deployed_model()
    val, test = pairs[pairs["split"] == "val"], pairs[pairs["split"] == "test"]
    res = {}
    for k in range(1, 11):
        v_k, t_k = val[val["rank"] < k], test[test["rank"] < k]
        vq, tq = fa.qview(v_k, model.predict(v_k)), fa.qview(t_k, model.predict(t_k))
        m = fa.metrics_at(tq, fa.fpr1_threshold(vq), fa.qview(t_k, model.raw(t_k)))
        m["original_in_candidates"] = float(tq.loc[~tq["neg"], "in_cand"].mean())
        m["latency_ms_est"] = fa.LAT_DESCRIPTOR_MS + fa.LAT_SEARCH_MS + fa.LAT_VERIFY5_MS / 5 * k
        res[str(k)] = m
        print(k, {a: round(b, 3) for a, b in m.items()}, flush=True)
    (od / "ksweep10.json").write_text(json.dumps(res, indent=2), encoding="utf-8")
    print(f"-> {od}")


# ---------- LightGlue ----------

class LightGlueVerifier:
    def __init__(self, max_kp: int = 1024):
        import kornia.feature as KF
        import torch

        self.torch, self.KF, self.max_kp = torch, KF, max_kp
        self.disk = KF.DISK.from_pretrained("depth").eval()
        self.lg = KF.LightGlueMatcher("disk").eval()

    def extract(self, img: Image.Image) -> dict:
        t = self.torch
        scale = K.SIDE / max(img.size)
        w, h = max(16, round(img.width * scale)), max(16, round(img.height * scale))
        arr = np.asarray(img.convert("RGB").resize((w, h), Image.Resampling.BICUBIC), np.float32) / 255.0
        x = t.from_numpy(arr).permute(2, 0, 1)[None]
        with t.inference_mode():
            f = self.disk(x, self.max_kp, pad_if_not_divisible=True)[0]
        kps = f.keypoints
        lafs = self.KF.laf_from_center_scale_ori(kps[None], t.ones(1, len(kps), 1, 1))
        return {"kps": kps, "desc": f.descriptors, "lafs": lafs, "hw": t.tensor([h, w]), "size": (w, h)}

    def _one(self, q: dict, r: dict) -> dict:
        if len(q["kps"]) < 4 or len(r["kps"]) < 4:
            return dict(K.EMPTY)
        with self.torch.inference_mode():
            _, idx = self.lg(q["desc"], r["desc"], q["lafs"], r["lafs"], hw1=q["hw"], hw2=r["hw"])
        idx = idx.numpy()
        out = dict(K.EMPTY, kp_good=int(len(idx)))
        if len(idx) < 4:
            return out
        src, dst = q["kps"].numpy()[idx[:, 0]], r["kps"].numpy()[idx[:, 1]]
        model, mask = cv2.estimateAffinePartial2D(src, dst, method=cv2.RANSAC, ransacReprojThreshold=K.RANSAC_PX,
                                                  maxIters=2000, confidence=0.99)
        if model is None or mask is None:
            return out
        scale = float(np.hypot(model[0, 0], model[1, 0]))
        if not K.MIN_SCALE <= scale <= K.MAX_SCALE:
            return out
        inl = mask.ravel().astype(bool)
        q_cov, _ = K._coverage(src[inl], q["size"])
        r_cov, r_center = K._coverage(dst[inl], r["size"])
        out.update(kp_inliers=int(inl.sum()), kp_inlier_ratio=float(inl.mean()), kp_q_cov=q_cov, kp_r_cov=r_cov,
                   kp_r_center_cov=r_center, kp_scale=scale)
        return out

    def match(self, q: tuple[dict, dict], r: dict) -> dict:
        a, b = self._one(q[0], r), self._one(q[1], r)
        if b["kp_inliers"] > a["kp_inliers"]:
            b["kp_mirrored"] = True
            return b
        return a


def lightglue_subset(args) -> pd.DataFrame:
    p = pd.read_parquet(ROOT / "runs" / f"fusion_{args.dataset.name}" / "pairs.parquet")
    p = p[(p["split"] == "test") & (p["rank"] < args.k) & (p["is_negative"] | p["aug_type"].isin(HARD))]
    if args.limit:
        first = p.drop_duplicates("query_id")
        keep = pd.concat([first[first["is_negative"]]["query_id"],
                          first[~first["is_negative"]].groupby("aug_type").head(args.limit)["query_id"]])
        p = p[p["query_id"].isin(keep)]
    return p.reset_index(drop=True)


def part_lightglue(args) -> None:
    import torch

    torch.set_num_threads(args.workers)
    od = out_dir(args.dataset)
    pairs = lightglue_subset(args)
    cache = od / "lightglue_pairs.parquet"
    done = pd.read_parquet(cache) if cache.exists() else pd.DataFrame()
    seen = set(zip(done["query_id"], done["ref_id"])) if len(done) else set()
    v = LightGlueVerifier()
    refs: dict[str, dict] = {}
    rows, t0, n_q = [], time.time(), pairs["query_id"].nunique()
    for i, (qid, g) in enumerate(pairs.groupby("query_id", sort=False)):
        if all((qid, r) in seen for r in g["ref_id"]):
            continue
        img = load_rgb(args.dataset / g["query_path"].iloc[0])
        tq = time.perf_counter()
        qf = (v.extract(img), v.extract(ImageOps.mirror(img)))
        t_extract = time.perf_counter() - tq
        for _, r in g.iterrows():
            if r["ref_path"] not in refs:
                if len(refs) > 400:
                    refs.pop(next(iter(refs)))
                refs[r["ref_path"]] = v.extract(load_rgb(args.dataset / r["ref_path"]))
            tm = time.perf_counter()
            m = v.match(qf, refs[r["ref_path"]])
            rows.append({"query_id": qid, "ref_id": r["ref_id"], **{f"lg_{k}": val for k, val in m.items()},
                         "lg_match_ms": 1000 * (time.perf_counter() - tm), "lg_query_extract_ms": 1000 * t_extract})
        if len(rows) >= 500 or i == n_q - 1:
            done = pd.concat([done, pd.DataFrame(rows)], ignore_index=True)
            done.to_parquet(cache, index=False)
            rows = []
            print(f"  {i + 1}/{n_q} queries, {time.time() - t0:.0f}s", flush=True)
        if args.budget and time.time() - t0 > args.budget:
            break
    if rows:
        done = pd.concat([done, pd.DataFrame(rows)], ignore_index=True)
        done.to_parquet(cache, index=False)
    print(f"LightGlue pairs: {len(done)}/{len(pairs)} -> {cache}")


def verifier_metrics(p: pd.DataFrame, col: str) -> dict:
    best = p.sort_values(["query_id", col], ascending=[True, False]).groupby("query_id", sort=False).head(1)
    s, c, n = best[col].to_numpy(float), best["label"].to_numpy(bool), best["is_negative"].to_numpy(bool)
    thr = _threshold_at_fpr(s, n, 0.01)
    hit = (s >= thr) & c
    res = {"threshold_inliers": float(thr), "recall_fpr1": float(hit[~n].mean()), "queries": int(len(best)),
           "negatives": int(n.sum())}
    for t in HARD:
        mk = ~n & (best["aug_type"].to_numpy() == t)
        res[t] = float(hit[mk].mean()) if mk.any() else float("nan")
    res["neg_median_inliers"] = float(np.median(s[n])) if n.any() else float("nan")
    res["pos_median_inliers"] = float(np.median(s[~n & c])) if (~n & c).any() else float("nan")
    return res


def part_report(args) -> None:
    od = out_dir(args.dataset)
    L = ["# K up to 10 and LightGlue instead of SIFT (`24_k10_lightglue.py`)", ""]
    if (od / "ksweep10.json").exists():
        ks = json.loads((od / "ksweep10.json").read_text(encoding="utf-8"))
        L += ["## Number of verified candidates K = 1..10 (deployed fusion model, test)", "",
              "The deployed model was trained on K = 5 (ranks 0-4); for ranks 5-9 its `rank` feature is outside the "
              "training range, so K > 5 is applied as is, without retraining.", "",
              "| K | original among candidates | recall@FPR≤1% (val thr) | actual FPR | recall (oracle) | collage | screenshot | fragment | est. latency, ms |",
              "|---|---|---|---|---|---|---|---|---|"]
        for k, m in ks.items():
            L.append(f"| {k} | {m['original_in_candidates']:.3f} | {m['recall_val_thr']:.3f} | {m['fpr_val_thr']:.3f} | "
                     f"{m['recall_oracle']:.3f} | {m['recall_collage']:.3f} | {m['recall_screenshot']:.3f} | "
                     f"{m['recall_fragment']:.3f} | {m['latency_ms_est']:.0f} |")
        L.append("")
    cache = od / "lightglue_pairs.parquet"
    if cache.exists():
        lg = pd.read_parquet(cache)
        p = lightglue_subset(args).merge(lg, on=["query_id", "ref_id"], how="inner")
        full = p.groupby("query_id")["ref_id"].transform("size") == args.k
        p = p[full]
        sift, light = verifier_metrics(p, "kp_inliers"), verifier_metrics(p, "lg_kp_inliers")
        ms = p.drop_duplicates("query_id")["lg_query_extract_ms"].median() / 2, p["lg_match_ms"].median()
        L += ["## LightGlue (DISK + LightGlue, kornia) vs SIFT as the geometric verifier, test", "",
              f"Same queries and the same {args.k} SSCD candidates; score of a query = inliers of its best candidate, "
              "threshold at 1% of hard negatives. Only collage, screenshot, fragment and hard negatives "
              f"({sift['queries']} queries, {sift['negatives']} negatives).", "",
              "| verifier | recall@FPR≤1% | collage | screenshot | fragment | inliers threshold | median inliers, copies / negatives |",
              "|---|---|---|---|---|---|---|"]
        for name, m in (("SIFT + RANSAC (deployed)", sift), ("LightGlue + RANSAC", light)):
            L.append(f"| {name} | {m['recall_fpr1']:.3f} | {m['collage']:.3f} | {m['screenshot']:.3f} | {m['fragment']:.3f} | "
                     f"{m['threshold_inliers']:.0f} | {m['pos_median_inliers']:.0f} / {m['neg_median_inliers']:.0f} |")
        L += ["", f"LightGlue cost on this CPU: ~{ms[0]:.0f} ms per image for DISK features, ~{ms[1]:.0f} ms per pair "
                  "(with the mirrored query). SIFT for comparison: ~255 ms for 5 candidates in the service.", ""]
    (od / "summary.md").write_text("\n".join(L), encoding="utf-8")
    print((od / "summary.md").read_text(encoding="utf-8"))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--part", required=True, choices=["k10", "lightglue", "report"])
    ap.add_argument("--dataset", type=Path, default=Path("data/processed/artbench_v1"))
    ap.add_argument("--catalog", type=Path, default=Path("data/manifests/catalog.parquet"))
    ap.add_argument("--sscd-weights", type=Path, default=Path("data/weights/sscd_disc_mixup.torchscript.pt"))
    ap.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 1))
    ap.add_argument("--k", type=int, default=5, help="candidates verified by LightGlue")
    ap.add_argument("--limit", type=int, default=0, help="LightGlue: at most N copies per type, all hard negatives (0 = all)")
    ap.add_argument("--budget", type=float, default=0, help="stop after N seconds; run again to continue")
    args = ap.parse_args()
    os.chdir(ROOT)
    {"k10": part_k10, "lightglue": part_lightglue, "report": part_report}[args.part](args)


if __name__ == "__main__":
    main()
