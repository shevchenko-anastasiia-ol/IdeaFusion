"""Підбір гіперпараметрів проєкційної голови: tau InfoNCE, margin triplet, розмір виходу (PCA-ініціалізація).

Запуск:
    uv run python scripts/22_head_sweep.py                 # уся сітка, 3 seeds
    uv run python scripts/22_head_sweep.py --seeds 0 --epochs 3   # швидка перевірка

Результати: runs/head_sweep_<dataset>/ (runs.csv — кожен запуск, summary.csv і summary.md — середнє ± std, вибір за val)
"""

from __future__ import annotations

import argparse
import os
import time
from pathlib import Path

import numpy as np
import pandas as pd
import torch

from copydet.benchmark import Benchmark, thresholds_of
from copydet.descriptors import SSCD
from copydet.head import HeadConfig, apply_head, pca_basis, train_head

ROOT = Path(__file__).resolve().parents[1]

DEFAULTS = dict(hidden=1024, dropout=0.1, lr=1e-3, weight_decay=1e-4, epochs=30, patience=8,
                artists_per_batch=32, per_artist=8, batch_size=256, tau=0.05, margin=0.2)

GRID = {
    **{f"infonce_tau{t}": dict(loss="infonce", sampler="artist", tau=t) for t in (0.02, 0.05, 0.1, 0.2)},
    **{f"triplet_m{m}": dict(loss="triplet", sampler="artist", margin=m) for m in (0.05, 0.1, 0.2, 0.4)},
    **{f"infonce_d{d}": dict(loss="infonce", sampler="artist", tau=0.05, out_dim=d) for d in (64, 128, 256)},
}


def val_score(res: dict) -> float:
    return res["operating_points"]["fpr1"]["recall"] + 0.1 * res["muap"]


def summary_of(res: dict) -> dict:
    ops = res["operating_points"]
    by_type = ops.get("fpr1_from_val", ops["fpr1"])["recall_by_type"]
    return {
        "muap": res["muap"],
        "recall_oracle": ops["fpr1"]["recall"],
        "recall_valthr": ops.get("fpr1_from_val", ops["fpr1"])["recall"],
        "fpr_valthr": ops.get("fpr1_from_val", ops["fpr1"])["hard_negative_fpr"].get("all", np.nan),
        "auc": res["auc_copy_vs_hard_negative"],
        "collage": by_type.get("collage", np.nan),
        "screenshot": by_type.get("screenshot", np.nan),
        "fragment": by_type.get("fragment", np.nan),
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dataset", type=Path, default=Path("data/processed/artbench_v1"))
    ap.add_argument("--catalog", type=Path, default=Path("data/manifests/catalog.parquet"))
    ap.add_argument("--sscd-weights", type=Path, default=Path("data/weights/sscd_disc_mixup.torchscript.pt"))
    ap.add_argument("--seeds", nargs="*", type=int, default=[0, 1, 2])
    ap.add_argument("--epochs", type=int)
    ap.add_argument("--only", nargs="*", help="subset of grid names")
    args = ap.parse_args()
    os.chdir(ROOT)
    torch.set_num_threads(max(1, (os.cpu_count() or 2) - 1))

    bench = Benchmark(args.dataset, args.catalog)
    emb, bg = bench.embed(SSCD(args.sscd_weights))
    val, test = bench.split("val"), bench.split("test")
    with np.load(bench.cache_dir / "train_sscd.npz", allow_pickle=False) as z:
        views, artists = z["emb"], z["artist"]

    out_dir = ROOT / "runs" / f"head_sweep_{bench.dataset.name}"
    out_dir.mkdir(parents=True, exist_ok=True)
    runs_file = out_dir / "runs.csv"
    done = pd.read_csv(runs_file) if runs_file.exists() else pd.DataFrame()
    rows = done.to_dict("records")

    def evaluate(e: np.ndarray, b: np.ndarray) -> tuple[dict, dict]:
        r_val, _ = bench.run(val, e, b, normalize=True)
        r_test, _ = bench.run(test, e, b, normalize=True, transfer_thresholds=thresholds_of(r_val))
        return r_val, r_test

    def add(name: str, seed: int, r_val: dict, r_test: dict, extra: dict) -> None:
        rows.append({"config": name, "seed": seed, "val_score": val_score(r_val), **summary_of(r_test), **extra})
        pd.DataFrame(rows).to_csv(runs_file, index=False)

    def seen(name: str, seed: int) -> bool:
        return any(r["config"] == name and r["seed"] == seed for r in rows)

    if not seen("sscd", 0):
        add("sscd", 0, *evaluate(emb, bg), {"epochs_run": 0, "seconds": 0})
    basis = pca_basis(views)
    for d in (64, 128, 256):
        if not seen(f"pca_d{d}", 0):
            p = lambda x: (x @ basis[:d].T) / np.linalg.norm(x @ basis[:d].T, axis=1, keepdims=True)
            add(f"pca_d{d}", 0, *evaluate(p(emb).astype(np.float32), p(bg).astype(np.float32)), {"epochs_run": 0, "seconds": 0})

    for name, over in GRID.items():
        if args.only and name not in args.only:
            continue
        cfg = HeadConfig(**{**DEFAULTS, **over, **({"epochs": args.epochs} if args.epochs else {})})
        for seed in args.seeds:
            if seen(name, seed):
                continue
            t0 = time.perf_counter()
            head, history = train_head(
                views, artists, cfg, seed,
                lambda h: val_score(bench.run(val, apply_head(h, emb), apply_head(h, bg), normalize=True)[0]),
            )
            r_val, r_test = evaluate(apply_head(head, emb), apply_head(head, bg))
            add(name, seed, r_val, r_test, {"epochs_run": len(history) - 1, "seconds": round(time.perf_counter() - t0)})
            print(f"{name:18s} seed {seed}  val {val_score(r_val):.4f}  test oracle {summary_of(r_test)['recall_oracle']:.3f}"
                  f"  muAP {r_test['muap']:.3f}  {time.perf_counter() - t0:.0f}s", flush=True)

    write_summary(pd.DataFrame(rows), out_dir)
    print(f"-> {out_dir}")


def write_summary(df: pd.DataFrame, out_dir: Path) -> None:
    cols = ["val_score", "recall_oracle", "muap", "recall_valthr", "fpr_valthr", "auc", "collage", "screenshot", "fragment"]
    g = df.groupby("config", sort=False)
    summ = g[cols].mean().add_suffix("_mean").join(g[cols].std().add_suffix("_std")).join(g.size().rename("runs"))
    summ.to_csv(out_dir / "summary.csv")
    base = summ.loc["sscd"]
    trained = summ.drop(index=[c for c in summ.index if c == "sscd" or c.startswith("pca_")])
    best = trained["val_score_mean"].idxmax() if len(trained) else None

    def cell(r: pd.Series, c: str) -> str:
        m, s = r[f"{c}_mean"], r[f"{c}_std"]
        return f"{m:.3f}" if r["runs"] == 1 or np.isnan(s) else f"{m:.3f} ± {s:.3f}"

    lines = [
        "# Head sweep: tau, margin, output size (SSCD + norm, split `test`)",
        "",
        "Recall at hard-negative FPR ≤ 1% (oracle threshold on test) and val score used for selection.",
        f"Best trained config on val: `{best}`.",
        "",
        "| config | runs | val score | recall (oracle) | muAP | collage | screenshot | fragment |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for name, r in summ.iterrows():
        lines.append(f"| {name} | {int(r['runs'])} | " + " | ".join(cell(r, c) for c in
                     ["val_score", "recall_oracle", "muap", "collage", "screenshot", "fragment"]) + " |")
    if best:
        b = summ.loc[best]
        lines += ["", f"Best vs SSCD: recall {b['recall_oracle_mean']:.3f} vs {base['recall_oracle_mean']:.3f} "
                      f"({b['recall_oracle_mean'] - base['recall_oracle_mean']:+.3f})."]
    (out_dir / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
