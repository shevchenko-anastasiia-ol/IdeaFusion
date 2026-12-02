"""Зовнішня перевірка розгорнутої моделі на власних цифрових ілюстраціях (одна авторка).

Для кожної ілюстрації з data/raw/own_art генеруються 12 типів копій тим самим генератором,
що й для artbench_v1. Індекс = test-частина artbench_v1 (оригінали + дистрактори) + власні оригінали.
Позитиви: копії власних робіт. Складні негативи: кожна власна робота як запит проти індексу,
з якого вилучено саме її (тобто лише інші роботи тієї ж авторки) — сценарій «той самий художник».
Модель НЕ навчається на цих роботах.

Запуск (з ml/research):
    .\\.venv\\Scripts\\python.exe scripts\\25_own_art_eval.py

Результати: runs/own_art_<dataset>/ (summary.md, metrics.json, queries.csv)
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import joblib
import numpy as np
import pandas as pd

from copydet import augment
from copydet import keypoints as K
from copydet.benchmark import Benchmark
from copydet.descriptors import SSCD, embed_cached
from copydet.evaluation import _threshold_at_fpr
from copydet.fusion import add_derived, query_table, risk_zone
from copydet.hashing import hamming_matrix, phash64_with_mirror
from copydet.imageio import limit_side, load_rgb, save_jpeg

ROOT = Path(__file__).resolve().parents[1]
EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}


class _Cached:
    dtype = "float32"

    def __init__(self, name: str):
        self.name = name

    def embed(self, paths):
        raise SystemExit(f"{len(paths)} images missing from the {self.name} cache (run 05/08 first)")


def boot_ci(values_by_group: dict[str, np.ndarray], n: int, seed: int = 0) -> list[float]:
    keys = list(values_by_group)
    rng = np.random.default_rng(seed)
    stats = []
    for _ in range(n):
        pick = rng.choice(len(keys), len(keys), replace=True)
        v = np.concatenate([values_by_group[keys[i]] for i in pick])
        stats.append(v.mean())
    return [float(np.percentile(stats, 2.5)), float(np.percentile(stats, 97.5))]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--own", type=Path, default=Path("data/raw/own_art"))
    ap.add_argument("--dataset", type=Path, default=Path("data/processed/artbench_v1"))
    ap.add_argument("--catalog", type=Path, default=Path("data/manifests/catalog.parquet"))
    ap.add_argument("--model-dir", type=Path, default=Path("../models/v1"))
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--boot", type=int, default=2000)
    args = ap.parse_args()
    os.chdir(ROOT)
    out = ROOT / "runs" / f"own_art_{args.dataset.name}"
    (out / "originals").mkdir(parents=True, exist_ok=True)
    (out / "queries").mkdir(parents=True, exist_ok=True)

    files = sorted(p for p in args.own.iterdir() if p.suffix.lower() in EXTS)
    if not files:
        raise SystemExit(f"no images in {args.own}")
    own = []
    for i, f in enumerate(files):
        oid = f"own_{i:02d}"
        img = limit_side(load_rgb(f), 1024)
        p = out / "originals" / f"{oid}.jpg"
        save_jpeg(img, p, 95)
        own.append({"image_id": oid, "src": f.name, "path": str(p)})
    own = pd.DataFrame(own)
    print(f"own originals: {len(own)}")

    bench = Benchmark(args.dataset, args.catalog)
    ctx = augment.AugContext([bench.dataset / p for p in bench.distractors["path"]])
    qrows = []
    for o in own.itertuples():
        img = load_rgb(o.path)
        for t in augment.ALL_TYPES:
            qid = f"{o.image_id}__{t}"
            try:
                q, params = augment.apply(t, img, augment.rng_for(args.seed, qid), ctx)
            except Exception as exc:  # noqa: BLE001
                print("skip", qid, exc)
                continue
            qp = out / "queries" / f"{qid}.jpg"
            save_jpeg(q, qp, 95)
            qrows.append({"query_id": qid, "original_id": o.image_id, "aug_type": t, "is_negative": False, "path": str(qp),
                          "background": params.get("background") if t == "collage" else None})
    for o in own.itertuples():  # same-artist hard negatives: the work itself is removed from the index
        qrows.append({"query_id": f"{o.image_id}__self", "original_id": o.image_id, "aug_type": "none", "is_negative": True,
                      "path": o.path})
    queries = pd.DataFrame(qrows)
    print(f"queries: {int((~queries['is_negative']).sum())} copies, {int(queries['is_negative'].sum())} same-artist negatives")

    manifest = json.loads((args.model_dir / "manifest.json").read_text(encoding="utf-8"))
    cfg = json.loads((args.model_dir / "thresholds.json").read_text(encoding="utf-8"))
    sscd = SSCD(args.model_dir / manifest["sscd_weights"])
    fusion = joblib.load(args.model_dir / "fusion_model.joblib")
    zones = {k: (v if v is not None else float("inf")) for k, v in cfg["zones"].items()}
    k = int(cfg["candidates_k"])

    emb, bg = bench.embed(_Cached("sscd"))
    phash = embed_cached(_Cached("phash"), bench.image_keys, bench.image_paths(), bench.cache_dir)
    view = bench.split("test")
    # as in Benchmark.split: distractors used as collage backgrounds are not indexed (otherwise the top match of a
    # collage is its own background, which is also a genuine copy, and the query would count as a miss)
    bg_ids = set(queries["background"].dropna())
    keep = ~view.refs["image_id"].isin(bg_ids).to_numpy()
    refs = view.refs[keep].reset_index(drop=True)
    ref_rows = view.ref_rows[keep]
    refs = refs.assign(abs_path=[str(bench.dataset / p) for p in refs["path"]])
    own_imgs = [load_rgb(p) for p in own["path"]]
    own_emb = sscd.embed_images(own_imgs)
    own_hash = np.array([phash64_with_mirror(im) for im in own_imgs], dtype=np.int64)
    R_emb = np.vstack([emb[ref_rows], own_emb])
    R_hash = np.vstack([phash[ref_rows].astype(np.int64), own_hash])
    R_id = list(refs["image_id"]) + list(own["image_id"])
    R_path = list(refs["abs_path"]) + list(own["path"])
    print(f"index: {len(R_id)} works ({len(refs)} artbench test + {len(own)} own; {int((~keep).sum())} collage backgrounds excluded)")

    q_imgs = [load_rgb(p) for p in queries["path"]]
    q_emb = sscd.embed_images(q_imgs)
    q_bg = (q_emb @ bg.T).max(axis=1)
    s_all = q_emb @ R_emb.T
    for i, r in queries.iterrows():
        if r["is_negative"]:
            s_all[i, R_id.index(r["original_id"])] = -np.inf
    top = np.argsort(-s_all, axis=1)[:, :k]

    ref_feats: dict[str, K.Features] = {}
    pair_rows = []
    for i, img in enumerate(q_imgs):
        r = queries.iloc[i]
        qf = K.extract_with_mirror(img)
        qh = np.array([phash64_with_mirror(img)[0]], dtype=np.int64)
        s = s_all[i, top[i]]
        for rank, j in enumerate(top[i]):
            rp = R_path[j]
            if rp not in ref_feats:
                ref_feats[rp] = K.extract(load_rgb(rp))
            ham = int(min(hamming_matrix(qh, R_hash[j, :1])[0, 0], hamming_matrix(qh, R_hash[j, 1:])[0, 0]))
            pair_rows.append({"query_id": r["query_id"], "original_id": r["original_id"], "rank": rank,
                              "label": (not r["is_negative"]) and R_id[j] == r["original_id"],
                              "is_negative": bool(r["is_negative"]), "aug_type": r["aug_type"],
                              "negative_kind": "same_artist_own" if r["is_negative"] else "none",
                              "ref_id": R_id[j], "ref_is_own": R_id[j].startswith("own_"),
                              "sscd_raw": float(s[rank]), "sscd_norm": float(s[rank] - q_bg[i]), "sscd_bg": float(q_bg[i]),
                              "sscd_gap": float(s[0] - s[1]), "phash_dist": ham, **K.match(qf, ref_feats[rp])})
    pairs = add_derived(pd.DataFrame(pair_rows))
    pairs["p_copy"] = fusion.predict(pairs)
    best = pairs.sort_values(["query_id", "p_copy"], ascending=[True, False]).groupby("query_id").head(1).copy()
    best["zone"] = [risk_zone(p, zones) for p in best["p_copy"]]
    sn_best = pairs.sort_values(["query_id", "sscd_norm"], ascending=[True, False]).groupby("query_id").head(1)
    best = best.merge(sn_best[["query_id", "sscd_norm", "label"]].rename(columns={"sscd_norm": "sn_top", "label": "sn_label"}),
                      on="query_id")
    in_cand = pairs.groupby("query_id")["label"].any().rename("original_in_candidates")
    best = best.merge(in_cand, on="query_id")

    fp = add_derived(pd.read_parquet(ROOT / "runs" / f"fusion_{args.dataset.name}" / "pairs.parquet"))
    qv = query_table(fp[fp["split"] == "val"], fusion.predict(fp[fp["split"] == "val"]))
    thr = _threshold_at_fpr(qv["p_copy"].to_numpy(), qv["is_negative"].to_numpy(), 0.01)
    sn_thr = _threshold_at_fpr(qv["sscd_norm"].to_numpy(), qv["is_negative"].to_numpy(), 0.01)

    cp = best[~best["is_negative"]].copy()
    ng = best[best["is_negative"]].copy()
    cp["found"] = cp["label"] & (cp["p_copy"] >= thr)
    cp["found_red"] = cp["label"] & (cp["zone"] == "red")
    cp["found_sscd"] = cp["sn_label"] & (cp["sn_top"] >= sn_thr)
    grp = lambda col: {g: d[col].to_numpy(dtype=float) for g, d in cp.groupby("original_id")}

    res = {
        "n_originals": int(len(own)), "n_copies": int(len(cp)), "n_same_artist_negatives": int(len(ng)),
        "index_size": int(len(R_id)), "collage_backgrounds_excluded": int((~keep).sum()), "val_threshold": float(thr),
        "recall_val_thr": float(cp["found"].mean()), "recall_val_thr_ci95": boot_ci(grp("found"), args.boot),
        "recall_sscd_norm_val_thr": float(cp["found_sscd"].mean()),
        "recall_sscd_norm_ci95": boot_ci(grp("found_sscd"), args.boot),
        "copies_red": float(cp["found_red"].mean()),
        "copies_zone": cp["zone"].value_counts(normalize=True).round(4).to_dict(),
        "original_in_candidates": float(cp["original_in_candidates"].mean()),
        "recall_by_type": cp.groupby("aug_type")["found"].mean().round(3).to_dict(),
        "recall_sscd_by_type": cp.groupby("aug_type")["found_sscd"].mean().round(3).to_dict(),
        "negatives_above_val_thr": int((ng["p_copy"] >= thr).sum()),
        "negatives_zone_counts": ng["zone"].value_counts().to_dict(),
        "negatives_top_match_is_own": int(ng["ref_is_own"].sum()),
    }
    (out / "metrics.json").write_text(json.dumps(res, indent=2, ensure_ascii=False), encoding="utf-8")
    best.merge(queries[["query_id"]], on="query_id").merge(own[["image_id", "src"]], left_on="original_id", right_on="image_id") \
        .drop(columns=["image_id"]).to_csv(out / "queries.csv", index=False)
    lo, hi = res["recall_val_thr_ci95"]
    slo, shi = res["recall_sscd_norm_ci95"]
    L = ["# Власні цифрові ілюстрації (`25_own_art_eval.py`)", "",
         f"{res['n_originals']} робіт однієї авторки, {res['n_copies']} копій 12 типів; індекс {res['index_size']} робіт "
         f"(test artbench_v1 + власні). Поріг — з val artbench_v1 (≤ 1 % хибних).", "",
         "| Метрика | Значення |", "|---|---|",
         f"| Повнота, інтегральна оцінка (поріг з val) | {res['recall_val_thr']:.3f} [{lo:.3f}; {hi:.3f}] |",
         f"| Повнота, SSCD + норм. (поріг з val) | {res['recall_sscd_norm_val_thr']:.3f} [{slo:.3f}; {shi:.3f}] |",
         f"| Копії в червоній зоні | {res['copies_red']:.3f} |",
         f"| Оригінал серед K кандидатів | {res['original_in_candidates']:.3f} |",
         f"| Власні роботи (негативи) вище порогу | {res['negatives_above_val_thr']} з {res['n_same_artist_negatives']} |",
         f"| Зони негативів | {res['negatives_zone_counts']} |", "",
         "Повнота за типами (інтегральна / SSCD):", ""]
    L += [f"- {t}: {res['recall_by_type'][t]:.3f} / {res['recall_sscd_by_type'].get(t, float('nan')):.3f}" for t in res["recall_by_type"]]
    (out / "summary.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    print("\n".join(L))


if __name__ == "__main__":
    main()
