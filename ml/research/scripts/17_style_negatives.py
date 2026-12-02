"""Складні негативи «той самий стиль, інший художник» з WikiArt, перевірені розгорнутою моделлю.

Запуск:
    uv run python scripts/01_download.py wikiart --max-shards 5
    uv run python scripts/17_style_negatives.py

Результати: runs/style_negatives_<dataset>/ (summary.md, metrics.json, negatives.parquet)
"""

from __future__ import annotations

import argparse
import json
import os
import re
from collections import Counter
from pathlib import Path

import joblib
import numpy as np
import pandas as pd

from copydet import keypoints as K
from copydet.benchmark import Benchmark
from copydet.descriptors import CLIP, SSCD, embed_cached
from copydet.evaluation import _threshold_at_fpr
from copydet.fusion import add_derived, query_table, risk_zone
from copydet.hashing import hamming_matrix, phash64_with_mirror
from copydet.imageio import load_rgb

ROOT = Path(__file__).resolve().parents[1]
NEAR_DUP_HAMMING = 6


def rebase(path: str | Path) -> str:
    p = str(path)
    if Path(p).exists():
        return p
    parts = re.split(r"[\\/]", p)
    if "research" in parts:
        cand = ROOT.joinpath(*parts[len(parts) - parts[::-1].index("research"):])
        if cand.exists():
            return str(cand)
    return p


def norm_name(s: str) -> str:
    return re.sub(r"[^a-z]", "", str(s).lower())


class _Cached:
    dtype = "float32"

    def __init__(self, name: str):
        self.name = name

    def embed(self, paths):
        raise SystemExit(f"{len(paths)} images missing from the {self.name} cache (run 05/08 first)")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dataset", type=Path, default=Path("data/processed/artbench_v1"))
    ap.add_argument("--catalog", type=Path, default=Path("data/manifests/catalog.parquet"))
    ap.add_argument("--wikiart", type=Path, default=Path("data/raw/wikiart/catalog.parquet"))
    ap.add_argument("--model-dir", type=Path, default=Path("../models/v1"))
    ap.add_argument("--per-artist", type=int, default=5)
    ap.add_argument("--knn", type=int, default=15)
    args = ap.parse_args()
    os.chdir(ROOT)
    out = ROOT / "runs" / f"style_negatives_{args.dataset.name}"
    out.mkdir(parents=True, exist_ok=True)

    if not args.wikiart.exists():
        raise SystemExit("no WikiArt: run  uv run python scripts/01_download.py wikiart --max-shards 5")
    wiki = pd.read_parquet(args.wikiart)
    wiki["path"] = wiki["path"].map(rebase)
    wiki = wiki[wiki["style"].notna() & wiki["path"].map(lambda p: Path(p).exists())].reset_index(drop=True)
    bench = Benchmark(args.dataset, args.catalog)
    o = bench.originals
    dist = bench.distractors
    index_artists = set(map(norm_name, o.loc[o["split"] == "test", "artist"]))
    if "artist" in dist:
        index_artists |= set(map(norm_name, dist["artist"]))
    print(f"WikiArt works with style: {len(wiki)} ({wiki['style'].nunique()} styles, {wiki['artist'].nunique()} artists)")

    clip = CLIP()
    w_emb = embed_cached(clip, ["wiki:" + i for i in wiki["image_id"]], [Path(p) for p in wiki["path"]], out)
    emb_c, _ = bench.embed(_Cached("clip_vitb32"))
    view = bench.split("test")
    test_o = view.refs[view.refs["kind"] == "original"].reset_index(drop=True)
    o_emb = emb_c[[bench.key_pos["ds:" + p] for p in test_o["path"]]]
    sim = o_emb @ w_emb.T
    nn = np.argsort(-sim, axis=1)[:, : args.knn]
    styles = wiki["style"].to_numpy()
    votes = [Counter(styles[row]).most_common(1)[0] for row in nn]
    test_o["style"] = [s for s, _ in votes]
    test_o["style_conf"] = [c / args.knn for _, c in votes]

    eligible = ~wiki["artist"].map(norm_name).isin(index_artists).to_numpy()
    phash = embed_cached(_Cached("phash"), bench.image_keys, bench.image_paths(), bench.cache_dir)
    r_hash_all = phash[view.ref_rows].astype(np.int64)
    near_dup_skipped = 0

    def is_near_duplicate(path: str) -> bool:
        h = np.array(phash64_with_mirror(load_rgb(path)), dtype=np.int64)
        d = np.minimum.reduce([hamming_matrix(h[:1], r_hash_all[:, 0]), hamming_matrix(h[:1], r_hash_all[:, 1]),
                               hamming_matrix(h[1:], r_hash_all[:, 0])])
        return bool(d.min() <= NEAR_DUP_HAMMING)

    used, rows = set(), []
    for artist, g in test_o.groupby("artist"):
        style = g["style"].value_counts().index[0]
        cand = np.nonzero(eligible & (styles == style))[0]
        if not len(cand):
            continue
        best = sim[g.index][:, cand].max(axis=0)
        taken = 0
        for pos in np.argsort(-best):
            j = int(cand[pos])
            if j in used:
                continue
            used.add(j)
            if is_near_duplicate(wiki["path"][j]):
                near_dup_skipped += 1
                continue
            rows.append({"query_id": wiki["image_id"][j], "path": wiki["path"][j], "related_artist": artist, "style": style,
                         "artist": wiki["artist"][j], "clip_to_artist": float(best[pos])})
            taken += 1
            if taken >= args.per_artist:
                break
    neg = pd.DataFrame(rows)
    print(f"style negatives: {len(neg)} works, {neg['style'].nunique()} styles, for {neg['related_artist'].nunique()} test artists "
          f"({near_dup_skipped} near-duplicates of indexed works skipped)")

    manifest = json.loads((args.model_dir / "manifest.json").read_text(encoding="utf-8"))
    cfg = json.loads((args.model_dir / "thresholds.json").read_text(encoding="utf-8"))
    sscd = SSCD(args.model_dir / manifest["sscd_weights"])
    fusion = joblib.load(args.model_dir / "fusion_model.joblib")
    emb, bg = bench.embed(_Cached("sscd"))
    refs, r_emb, r_hash = view.refs, emb[view.ref_rows], phash[view.ref_rows]
    imgs = [load_rgb(p) for p in neg["path"]]
    q_emb = sscd.embed_images(imgs)
    k = int(cfg["candidates_k"])
    s_all = q_emb @ r_emb.T
    top = np.argsort(-s_all, axis=1)[:, :k]
    q_bg = (q_emb @ bg.T).max(axis=1)
    ref_feats: dict[str, K.Features] = {}
    pair_rows = []
    for i, img in enumerate(imgs):
        qf = K.extract_with_mirror(img)
        qh = np.array([phash64_with_mirror(img)[0]], dtype=np.int64)
        s = s_all[i, top[i]]
        for rank, j in enumerate(top[i]):
            rp = str(bench.dataset / refs["path"].iloc[j])
            if rp not in ref_feats:
                ref_feats[rp] = K.extract(load_rgb(rp))
            ham = int(min(hamming_matrix(qh, r_hash[j, :1])[0, 0], hamming_matrix(qh, r_hash[j, 1:])[0, 0]))
            pair_rows.append({"query_id": neg["query_id"].iloc[i], "rank": rank, "label": False, "is_negative": True,
                              "aug_type": "none", "negative_kind": "same_style", "ref_id": refs["image_id"].iloc[j],
                              "sscd_raw": float(s[rank]), "sscd_norm": float(s[rank] - q_bg[i]), "sscd_bg": float(q_bg[i]),
                              "sscd_gap": float(s[0] - s[1]), "phash_dist": ham, **K.match(qf, ref_feats[rp])})
    pairs = add_derived(pd.DataFrame(pair_rows))
    pairs["p_copy"] = fusion.predict(pairs)
    best = pairs.sort_values(["query_id", "p_copy"], ascending=[True, False]).groupby("query_id").head(1)
    zones = {kk: (v if v is not None else float("inf")) for kk, v in cfg["zones"].items()}
    best["zone"] = [risk_zone(p, zones) for p in best["p_copy"]]
    neg = neg.merge(best[["query_id", "p_copy", "zone", "sscd_raw", "sscd_norm", "kp_inliers", "ref_id"]], on="query_id")
    neg.to_parquet(out / "negatives.parquet", index=False)

    fp = add_derived(pd.read_parquet(ROOT / "runs" / f"fusion_{args.dataset.name}" / "pairs.parquet"))
    qv = query_table(fp[fp["split"] == "val"], fusion.predict(fp[fp["split"] == "val"]))
    qt = query_table(fp[fp["split"] == "test"], fusion.predict(fp[fp["split"] == "test"]))
    thr = _threshold_at_fpr(qv["p_copy"].to_numpy(), qv["is_negative"].to_numpy(), 0.01)
    sn_thr = _threshold_at_fpr(qv["sscd_norm"].to_numpy(), qv["is_negative"].to_numpy(), 0.01)
    sa = qt[qt["is_negative"]]
    sa_zone = np.array([risk_zone(p, zones) for p in sa["p_copy"]])

    res = {
        "n_same_style": int(len(neg)), "n_same_artist": int(len(sa)), "styles": neg["style"].value_counts().to_dict(),
        "test_artists_covered": int(neg["related_artist"].nunique()),
        "near_duplicates_skipped": int(near_dup_skipped),
        "style_vote_confidence_median": float(test_o["style_conf"].median()),
        "fused_fpr_val_threshold": {"same_style": float((neg["p_copy"] >= thr).mean()), "same_artist": float((sa["p_copy"] >= thr).mean())},
        "red": {"same_style": float((neg["zone"] == "red").mean()), "same_artist": float((sa_zone == "red").mean())},
        "yellow": {"same_style": float((neg["zone"] == "yellow").mean()), "same_artist": float((sa_zone == "yellow").mean())},
        "sscd_norm_fpr_val_threshold": {"same_style": float((neg["sscd_norm"] >= sn_thr).mean()),
                                        "same_artist": float((sa["sscd_norm"] >= sn_thr).mean())},
    }
    (out / "metrics.json").write_text(json.dumps(res, indent=2, ensure_ascii=False), encoding="utf-8")
    L = ["# Hard negatives \"same style, other artist\" (`17_style_negatives.py`)", "",
         f"{res['n_same_style']} WikiArt works ({len(res['styles'])} styles) by artists whose works are not in the test index, the most CLIP-similar "
         f"works of the predicted style of {res['test_artists_covered']} test artists (median style-vote agreement "
         f"{res['style_vote_confidence_median']:.2f}); compared with the {res['n_same_artist']} same-artist negatives of test.", "",
         "| false accusation | same style | same artist |", "|---|---|---|",
         f"| deployed model, val threshold for ≤1% FPR | {res['fused_fpr_val_threshold']['same_style']:.3f} | {res['fused_fpr_val_threshold']['same_artist']:.3f} |",
         f"| red zone | {res['red']['same_style']:.3f} | {res['red']['same_artist']:.3f} |",
         f"| yellow zone | {res['yellow']['same_style']:.3f} | {res['yellow']['same_artist']:.3f} |",
         f"| SSCD+norm alone, val threshold | {res['sscd_norm_fpr_val_threshold']['same_style']:.3f} | {res['sscd_norm_fpr_val_threshold']['same_artist']:.3f} |",
         "", "Styles: " + ", ".join(f"{s} {n}" for s, n in res["styles"].items()), ""]
    (out / "summary.md").write_text("\n".join(L), encoding="utf-8")
    print("\n".join(L))


if __name__ == "__main__":
    main()
