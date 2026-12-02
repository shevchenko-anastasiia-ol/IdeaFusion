"""Розбір помилок розгорнутої моделі на test з картинками (протокол 2.3, п. 7).

Запуск:
    uv run python scripts/21_error_analysis.py --part select
    uv run python scripts/21_error_analysis.py --part render

Результати: runs/errors_<dataset>/ (errors.csv, meta.json, page_*.png)
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]


def out_dir(ds: Path) -> Path:
    d = ROOT / "runs" / f"errors_{ds.name}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def part_select(ds: Path, n_collage: int, n_screenshot: int, seed: int) -> None:
    import joblib

    from copydet.evaluation import _threshold_at_fpr
    from copydet.fusion import add_derived, query_table

    model = joblib.load(ROOT.parent / "models" / "v1" / "fusion_model.joblib")
    zones = json.loads((ROOT.parent / "models" / "v1" / "thresholds.json").read_text(encoding="utf-8"))["zones"]
    pairs = add_derived(pd.read_parquet(ROOT / "runs" / f"fusion_{ds.name}" / "pairs.parquet"))
    pairs["p_copy"] = model.predict(pairs)
    val, test = pairs[pairs["split"] == "val"], pairs[pairs["split"] == "test"]
    qv = query_table(val.drop(columns="p_copy"), val["p_copy"].to_numpy())
    thr = _threshold_at_fpr(qv["p_copy"].to_numpy(), qv["is_negative"].to_numpy(), 0.01)
    qt = query_table(test.drop(columns="p_copy"), test["p_copy"].to_numpy())
    q = pd.read_parquet(ds / "queries.parquet").set_index("query_id")
    orig = pd.read_parquet(ds / "originals.parquet").set_index("image_id")

    def zone(p):
        return "red" if p >= zones["red"] else "yellow" if p >= zones["yellow"] else "green"

    rows = []
    fp = qt[qt["is_negative"] & (qt["p_copy"] >= zones["yellow"])].sort_values("p_copy", ascending=False)
    for r in fp.itertuples():
        rows.append({"kind": "FP", "query_id": r.query_id, "aug_type": "same-artist work", "query_path": r.query_path,
                     "cand_path": r.ref_path, "orig_path": None, "p_copy": r.p_copy, "zone": zone(r.p_copy),
                     "above_threshold": bool(r.p_copy >= thr), "sscd_norm": r.sscd_norm, "phash_dist": int(r.phash_dist),
                     "kp_inliers": int(r.kp_inliers), "kp_r_center_cov": r.kp_r_center_cov, "kp_scale": r.kp_scale,
                     "artist": q.loc[r.query_id, "related_artist"], "params": None})

    pos = qt[~qt["is_negative"]]
    missed = pos[~((pos["p_copy"] >= thr) & pos["label"])]
    rng = np.random.default_rng(seed)
    picks = [missed[missed["aug_type"] == "fragment"]]
    for ty, n in (("collage", n_collage), ("screenshot", n_screenshot)):
        g = missed[missed["aug_type"] == ty]
        for in_cand in (False, True):
            h = g[g["original_in_candidates"] == in_cand]
            k = min(len(h), n // 2 + (n % 2 if in_cand else 0))
            picks.append(h.iloc[rng.choice(len(h), k, replace=False)] if k else h.iloc[:0])
    for r in pd.concat(picks).itertuples():
        oid = q.loc[r.query_id, "original_id"]
        true_pair = test[(test["query_id"] == r.query_id) & test["label"]]
        rows.append({"kind": "FN", "query_id": r.query_id, "aug_type": r.aug_type, "query_path": r.query_path,
                     "cand_path": r.ref_path, "orig_path": orig.loc[oid, "path"], "p_copy": r.p_copy, "zone": zone(r.p_copy),
                     "above_threshold": bool(r.p_copy >= thr), "sscd_norm": r.sscd_norm, "phash_dist": int(r.phash_dist),
                     "kp_inliers": int(r.kp_inliers), "kp_r_center_cov": r.kp_r_center_cov, "kp_scale": r.kp_scale,
                     "original_in_candidates": bool(r.original_in_candidates), "top1_is_original": bool(r.label),
                     "p_copy_of_original": float(true_pair["p_copy"].max()) if len(true_pair) else None,
                     "original_rank": int(true_pair["rank"].min()) if len(true_pair) else None,
                     "inliers_with_original": int(true_pair["kp_inliers"].max()) if len(true_pair) else None,
                     "artist": orig.loc[oid, "artist"], "params": q.loc[r.query_id, "params"]})

    sty = ROOT / "runs" / f"style_negatives_{ds.name}" / "negatives.parquet"
    if sty.exists():
        refs = pd.concat([pd.read_parquet(ds / "originals.parquet"), pd.read_parquet(ds / "distractors.parquet")]).set_index("image_id")
        s = pd.read_parquet(sty)
        for r in s[s["zone"] != "green"].sort_values("p_copy", ascending=False).itertuples():
            rows.append({"kind": "STY", "query_id": r.query_id, "aug_type": f"same style ({r.style})", "query_path": r.path,
                         "cand_path": refs.loc[r.ref_id, "path"], "orig_path": None, "p_copy": r.p_copy, "zone": r.zone,
                         "above_threshold": bool(r.p_copy >= thr), "sscd_norm": r.sscd_norm, "phash_dist": None,
                         "kp_inliers": int(r.kp_inliers), "kp_r_center_cov": None, "kp_scale": None,
                         "artist": f"{r.artist} vs {r.related_artist}", "params": None})

    err = pd.DataFrame(rows)
    err.insert(0, "id", [f"{k}{i + 1:02d}" for k, i in zip(err["kind"], err.groupby("kind").cumcount())])
    err["cause_auto"] = [auto_cause(r) for r in err.itertuples()]
    err.to_csv(out_dir(ds) / "errors.csv", index=False, encoding="utf-8")
    meta = {"threshold_val": thr, "zones": zones, "n_fp_yellow_or_red": int(len(fp)), "n_fp_above_threshold": int((fp["p_copy"] >= thr).sum()),
            "n_missed_total": int(len(missed)), "missed_by_type": missed["aug_type"].value_counts().to_dict(),
            "missed_retrieval": int((~missed["original_in_candidates"]).sum()), "n_selected": int(len(err))}
    (out_dir(ds) / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    print(json.dumps(meta, indent=1))
    print(err.groupby(["kind", "cause_auto"]).size().to_string())


def auto_cause(r) -> str:
    if r.kind == "FN":
        if not r.original_in_candidates:
            return "retrieval: original not in top-5"
        if (r.inliers_with_original or 0) < 15:
            return "verification: few keypoint matches with the original"
        return "fusion: geometry found, P(copy) too low"
    if (r.kp_inliers or 0) >= 15 and (r.kp_r_center_cov or 0) < 0.25:
        return "matches only on the border/frame"
    if (r.kp_inliers or 0) >= 15:
        return "real shared content (series, duplicate, same motif)"
    return "no geometric evidence: descriptor similarity only"


def part_render(ds: Path, per_page: int) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from PIL import Image

    from copydet import keypoints as K
    from copydet.imageio import load_rgb

    od = out_dir(ds)
    err = pd.read_csv(od / "errors.csv")

    def path(p):
        p = str(p)
        if Path(p).exists():
            return p
        parts = re.split(r"[\\/]", p)
        if "research" in parts:
            return str(ROOT.joinpath(*parts[len(parts) - parts[::-1].index("research"):]))
        return str(ds / p)

    def scaled(img):
        s = K.SIDE / max(img.size)
        return img.resize((max(1, round(img.width * s)), max(1, round(img.height * s))))

    def pair_panel(ax, qp, rp, title):
        qi, ri = load_rgb(path(qp)), load_rgb(path(rp))
        m = K.match(K.extract_with_mirror(qi), K.extract(ri), with_points=True)
        qs, rs = scaled(qi), scaled(ri)
        if m.get("kp_mirrored"):
            qs = qs.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        canvas = Image.new("RGB", (qs.width + rs.width + 20, max(qs.height, rs.height)), "white")
        canvas.paste(qs, (0, 0))
        canvas.paste(rs, (qs.width + 20, 0))
        ax.imshow(canvas)
        if "_src" in m:
            step = max(1, len(m["_src"]) // 50)
            for (x1, y1), (x2, y2) in zip(m["_src"][::step], m["_dst"][::step]):
                ax.plot([x1, x2 + qs.width + 20], [y1, y2], lw=0.5, color="#1f9e89", alpha=0.8)
        ax.set_title(f"{title} — inliers {m['kp_inliers']}", fontsize=7)
        ax.axis("off")

    pages = math.ceil(len(err) / per_page)
    for pg in range(pages):
        part = err.iloc[pg * per_page:(pg + 1) * per_page]
        fig, axes = plt.subplots(len(part), 2, figsize=(11, 2.9 * len(part)), squeeze=False,
                                 gridspec_kw={"width_ratios": [1, 1]})
        for (ax1, ax2), r in zip(axes, part.itertuples()):
            head = (f"{r.id} [{r.kind}] {r.aug_type}: P={r.p_copy:.2f} ({r.zone}), sscd_norm={r.sscd_norm:.3f}, "
                    f"inliers={r.kp_inliers}")
            pair_panel(ax1, r.query_path, r.cand_path, head + " | upload vs top candidate")
            if isinstance(r.orig_path, str):
                pair_panel(ax2, r.query_path, r.orig_path,
                           f"{r.id}: upload vs TRUE original (rank {r.original_rank}, P={r.p_copy_of_original})")
            else:
                ax2.axis("off")
                ax2.text(0, 0.5, f"{r.id}\nartist: {r.artist}\nauto: {r.cause_auto}", fontsize=8, va="center")
        fig.tight_layout()
        fig.savefig(od / f"page_{pg + 1:02d}.png", dpi=90)
        plt.close(fig)
        print(f"page {pg + 1}/{pages}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dataset", type=Path, default=Path("data/processed/artbench_v1"))
    ap.add_argument("--part", required=True, choices=["select", "render"])
    ap.add_argument("--collage", type=int, default=10)
    ap.add_argument("--screenshot", type=int, default=10)
    ap.add_argument("--per-page", type=int, default=6)
    ap.add_argument("--seed", type=int, default=0)
    args = ap.parse_args()
    os.chdir(ROOT)
    if args.part == "select":
        part_select(args.dataset, args.collage, args.screenshot, args.seed)
    else:
        part_render(args.dataset, args.per_page)


if __name__ == "__main__":
    main()
