"""Журнал усіх експериментів: таблиця і MLflow.

Запуск:
    uv run python scripts/18_experiment_log.py
    uv run --with mlflow python scripts/18_experiment_log.py --mlflow
    uv run --with mlflow mlflow ui --backend-store-uri sqlite:///runs/mlruns/mlflow.db

Результати: runs/experiments.csv, runs/mlruns/
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]


def sha(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12] if path.exists() else None


def test_metrics(t: dict) -> dict:
    op = t.get("operating_points", {})
    v = op.get("fpr1_from_val", op.get("fpr1", {}))
    out = {"muap": t.get("muap"), "top1": t.get("top1"), "auc_copy_vs_hard_negative": t.get("auc_copy_vs_hard_negative"),
           "recall_fpr1_val_thr": v.get("recall"), "hard_neg_fpr_val_thr": (v.get("hard_negative_fpr") or {}).get("all"),
           "recall_fpr1_oracle": op.get("fpr1", {}).get("recall")}
    for ty, r in (v.get("recall_by_type") or {}).items():
        out[f"recall_{ty}"] = r
    return out


def collect() -> list[dict]:
    rows = []
    runs = ROOT / "runs"
    model_v = sha(ROOT.parent / "models" / "v1" / "manifest.json")
    for d in sorted(p for p in runs.iterdir() if p.is_dir() and p.name != "mlruns"):
        stage, _, dataset = d.name.partition("_")
        for multi in ("head_sweep", "k10_lightglue"):
            if d.name.startswith(multi + "_"):
                stage, dataset = multi, d.name[len(multi) + 1:]
        while dataset and not (ROOT / "data" / "processed" / dataset).exists() and "_" in dataset:
            dataset = dataset.rsplit("_", 1)[0]
        meta = ROOT / "data" / "processed" / dataset / "dataset_meta.json"
        base = {"stage": stage, "dataset": dataset, "dir": d.relative_to(ROOT).as_posix(), "data_version": sha(meta),
                "model_version": model_v}
        m = d / "metrics.json"
        if stage in ("baselines", "fusion") and m.exists():
            for method, r in json.loads(m.read_text(encoding="utf-8")).items():
                if isinstance(r, dict) and "test" in r:
                    rows.append({**base, "run": method, **test_metrics(r["test"])})
        elif stage == "head":
            for f in sorted(d.glob("*/seed*/metrics.json")):
                r = json.loads(f.read_text(encoding="utf-8"))
                variant, seed = f.parent.parent.name, f.parent.name.removeprefix("seed")
                rows.append({**base, "run": f"{variant}/seed{seed}", "variant": variant, "seed": int(seed), **test_metrics(r["test"])})
        elif stage == "finetune" and m.exists():
            r = json.loads(m.read_text(encoding="utf-8"))
            rows.append({**base, "run": "sscd_finetuned", **{f"param_{k}": v for k, v in r.get("args", {}).items()}, **test_metrics(r["test"])})
        elif stage == "dinov2" and (d / "baseline_metrics.json").exists():
            for method, r in json.loads((d / "baseline_metrics.json").read_text(encoding="utf-8")).items():
                rows.append({**base, "run": method, **test_metrics(r["test"])})
        elif stage == "analysis" and (d / "ablation.json").exists():
            for name, r in json.loads((d / "ablation.json").read_text(encoding="utf-8")).items():
                rows.append({**base, "run": f"ablation {name}", **{k: v for k, v in r.items() if not isinstance(v, list)}})
        elif stage == "ann" and m.exists():
            for n, r in json.loads(m.read_text(encoding="utf-8"))["sizes"].items():
                for idx, v in r.items():
                    if isinstance(v, dict) and "ms_per_query" in v:
                        rows.append({**base, "run": f"N={n} {idx}", **{k: x for k, x in v.items() if isinstance(x, (int, float))}})
        elif stage == "head_sweep" and (d / "runs.csv").exists():
            for _, r in pd.read_csv(d / "runs.csv").iterrows():
                rows.append({**base, "run": f"{r['config']}/seed{int(r['seed'])}", "variant": r["config"], "seed": int(r["seed"]),
                             **{k: float(v) for k, v in r.items() if k not in ("config", "seed")}})
        elif stage == "pgvector" and m.exists():
            for n, r in json.loads(m.read_text(encoding="utf-8"))["sizes"].items():
                for idx, v in r.items():
                    if isinstance(v, dict) and "ms_per_query" in v:
                        rows.append({**base, "run": f"N={n} {idx}", **{k: x for k, x in v.items() if isinstance(x, (int, float))}})
        elif stage == "k10_lightglue" and (d / "ksweep10.json").exists():
            for k, v in json.loads((d / "ksweep10.json").read_text(encoding="utf-8")).items():
                rows.append({**base, "run": f"K={k}", **{a: b for a, b in v.items() if isinstance(b, (int, float))}})
        elif stage == "copydays":
            for f in d.glob("*.json"):
                rows.append({**base, "stage": "copydays", "dataset": "copydays", "run": f.stem,
                             **{k: v for k, v in json.loads(f.read_text(encoding="utf-8")).items() if isinstance(v, (int, float))}})
        elif d.name.startswith("local_") and (d / "orb_metrics.json").exists():
            om = json.loads((d / "orb_metrics.json").read_text(encoding="utf-8"))
            for grp, items in (("inliers", om["inliers only"]), ("lr", om["SSCD+norm + verifier (LR on val)"])):
                for name, v in items.items():
                    rows.append({**base, "run": f"A3 {grp} {name}", **v})
    return rows


def log_mlflow(rows: list[dict]) -> None:
    import mlflow

    store = ROOT / "runs" / "mlruns"
    store.mkdir(parents=True, exist_ok=True)
    mlflow.set_tracking_uri("sqlite:///" + (store / "mlflow.db").resolve().as_posix())
    client = mlflow.MlflowClient()
    for r in rows:
        name = f"copydet/{r['stage']}"
        if client.get_experiment_by_name(name) is None:
            client.create_experiment(name, artifact_location=(store / "artifacts" / r["stage"]).resolve().as_uri())
        mlflow.set_experiment(name)
        key = f"{r['dir']}::{r['run']}"
        if mlflow.search_runs(filter_string=f"tags.key = '{key}'", output_format="list"):
            continue
        with mlflow.start_run(run_name=r["run"], tags={"key": key, "dataset": r["dataset"],
                                                       "data_version": str(r["data_version"]), "model_version": str(r["model_version"])}):
            params = {k: v for k, v in r.items() if k.startswith("param_") or k in ("variant", "seed")}
            if params:
                mlflow.log_params(params)
            mlflow.log_metrics({k: float(v) for k, v in r.items()
                                if isinstance(v, (int, float)) and not isinstance(v, bool) and k not in ("seed",) and v == v})
            d = ROOT / r["dir"]
            for hist in (d / r["run"] / "history.csv", d / "history.csv" if r["stage"] == "finetune" else None):
                if hist is not None and hist.exists():
                    for _, h in pd.read_csv(hist).iterrows():
                        for col in ("loss", "val", "val_score"):
                            if col in h and h[col] == h[col]:
                                mlflow.log_metric(f"curve_{col}", float(h[col]), step=int(h["epoch"]))
            if not hasattr(log_mlflow, "_logged"):
                log_mlflow._logged = set()
            for art in [d / "summary.md", *d.glob("*.png")]:
                if art.exists() and (r["dir"], art.name) not in log_mlflow._logged:
                    mlflow.log_artifact(str(art))
                    log_mlflow._logged.add((r["dir"], art.name))
    print("MLflow runs in", store / "mlflow.db")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mlflow", action="store_true")
    args = ap.parse_args()
    os.chdir(ROOT)
    rows = collect()
    df = pd.DataFrame(rows)
    df.to_csv(ROOT / "runs" / "experiments.csv", index=False)
    print(f"{len(df)} runs from {df['dir'].nunique()} folders -> runs/experiments.csv")
    if args.mlflow:
        log_mlflow(rows)


if __name__ == "__main__":
    main()
