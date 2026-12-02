"""DINOv2 як дескриптор копій, проєкційна голова над ним і Е3 (копія проти роботи того самого художника).

Запуск:
    uv run python scripts/16_dinov2_e3.py --part embed
    uv run python scripts/16_dinov2_e3.py --part baseline
    uv run python scripts/16_dinov2_e3.py --part trainviews
    uv run python scripts/16_dinov2_e3.py --part head
    uv run python scripts/16_dinov2_e3.py --part e3
    uv run python scripts/16_dinov2_e3.py --part report

Результати: runs/dinov2_<dataset>/
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
from pathlib import Path
from typing import Sequence

import numpy as np
import pandas as pd

from copydet.benchmark import Benchmark, thresholds_of
from copydet.descriptors import IMAGENET_MEAN, IMAGENET_STD, _l2, embed_cached
from copydet.evaluation import _threshold_at_fpr, _threshold_at_recall, normalize_with_background, search_cosine
from copydet.imageio import load_rgb

ROOT = Path(__file__).resolve().parents[1]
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


DESCRIPTORS = {"sscd": "SSCD", "clip_vitb32": "CLIP ViT-B/32", "dinov2_vits14": "DINOv2 ViT-S/14"}


class DINOv2:
    name = "dinov2_vits14"
    dtype = "float32"

    def __init__(self, batch_size: int = 32):
        import torch
        from torchvision import transforms

        self._torch = torch
        self.batch_size = batch_size
        try:
            self.model = torch.hub.load("facebookresearch/dinov2", "dinov2_vits14").eval()
            self._hf = False
        except Exception as e:
            print(f"torch.hub failed ({e!r}); trying transformers facebook/dinov2-small")
            from transformers import AutoModel

            self.model = AutoModel.from_pretrained("facebook/dinov2-small").eval()
            self._hf = True
        self.device = "cuda" if torch.cuda.is_available() else "cpu"
        self.model = self.model.to(self.device)
        self.transform = transforms.Compose([
            transforms.Resize(256, interpolation=transforms.InterpolationMode.BICUBIC),
            transforms.CenterCrop(224),
            transforms.ToTensor(),
            transforms.Normalize(IMAGENET_MEAN, IMAGENET_STD),
        ])

    def embed_images(self, images: Sequence) -> np.ndarray:
        with self._torch.inference_mode():
            x = self._torch.stack([self.transform(i) for i in images]).to(self.device)
            out = self.model(pixel_values=x).pooler_output if self._hf else self.model(x)
            return _l2(out.float().cpu().numpy())

    def embed(self, paths: Sequence[Path]) -> np.ndarray:
        from tqdm import tqdm

        chunks = [self.embed_images([load_rgb(p) for p in paths[i:i + self.batch_size]])
                  for i in tqdm(range(0, len(paths), self.batch_size), desc=self.name)]
        return np.concatenate(chunks)


def out_dir(ds: Path) -> Path:
    d = ROOT / "runs" / f"dinov2_{ds.name}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def cached(bench: Benchmark, name: str) -> tuple[np.ndarray, np.ndarray] | None:
    f = bench.cache_dir / f"{name}.npz"
    if not f.exists():
        return None
    with np.load(f) as z:
        c = dict(zip(z["keys"].tolist(), z["emb"]))
    if not all(k in c for k in bench.image_keys + bench.bg_keys):
        return None
    return np.stack([c[k] for k in bench.image_keys]), np.stack([c[k] for k in bench.bg_keys])


def part_embed(bench: Benchmark) -> None:
    bench.embed(DINOv2())
    print("cached:", bench.cache_dir / "dinov2_vits14.npz")


def part_baseline(bench: Benchmark, ds: Path) -> None:
    e = cached(bench, "dinov2_vits14")
    if e is None:
        raise SystemExit("run --part embed first")
    emb, bg = e
    val, test = bench.split("val"), bench.split("test")
    res = {}
    for norm in (False, True):
        key = "dinov2" + ("+norm" if norm else "")
        r_val, _ = bench.run(val, emb, bg, normalize=norm)
        r_test, _ = bench.run(test, emb, bg, normalize=norm, transfer_thresholds=thresholds_of(r_val))
        res[key] = {"val": r_val, "test": r_test}
        op = r_test["operating_points"]
        print(f"{key:12s} muAP {r_test['muap']:.3f}  recall@FPR1 (val thr) {op['fpr1_from_val']['recall']:.3f}  "
              f"oracle {op['fpr1']['recall']:.3f}  AUC {r_test['auc_copy_vs_hard_negative']:.3f}")
    (out_dir(ds) / "baseline_metrics.json").write_text(json.dumps(res, indent=2, default=float), encoding="utf-8")


def part_trainviews(bench: Benchmark, ds: Path, catalog: Path, seed: int = 7, views: int = 5) -> None:
    import importlib.util

    from tqdm import tqdm

    from copydet import augment

    spec = importlib.util.spec_from_file_location("embed_train", ROOT / "scripts" / "06_embed_train.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    pool = m.training_pool(bench, pd.read_parquet(catalog), 2000, 8, seed)
    pool["path"] = pool["path"].map(rebase)
    out = bench.cache_dir / "train_dinov2_vits14.npz"
    model = DINOv2()
    emb = np.zeros((len(pool), 1 + views, 384), np.float32)
    done = 0
    if out.exists():
        with np.load(out) as z:
            done = int(z["done"])
            emb[:done] = z["emb"][:done]
    trainable = list(augment.TRAINABLE_TYPES)
    for i in tqdm(range(done, len(pool)), initial=done, total=len(pool)):
        row = pool.iloc[i]
        img = load_rgb(row["path"])
        vs = [img]
        for j in range(views):
            rng = augment.rng_for(seed, f"train:{row['image_id']}:{j}")
            vs.append(augment.apply(trainable[int(rng.integers(len(trainable)))], img, rng)[0])
        emb[i] = model.embed_images(vs)
        if (i + 1) % 250 == 0 or i + 1 == len(pool):
            np.savez(out, emb=emb[:i + 1], artist=pool["artist"].to_numpy()[:i + 1].astype(str), done=i + 1)
    print("->", out)


def part_head(bench: Benchmark, ds: Path, seeds: Sequence[int]) -> None:
    import torch
    import yaml

    from copydet.head import HeadConfig, apply_head, train_head

    e = cached(bench, "dinov2_vits14")
    tv = bench.cache_dir / "train_dinov2_vits14.npz"
    if e is None or not tv.exists():
        raise SystemExit("run --part embed and --part trainviews first")
    emb, bg = e
    with np.load(tv) as z:
        views, artists = z["emb"], z["artist"]
    cfg = yaml.safe_load((ROOT / "configs" / "head.yaml").read_text(encoding="utf-8"))
    val, test = bench.split("val"), bench.split("test")

    def vscore(r):
        return r["operating_points"]["fpr1"]["recall"] + 0.1 * r["muap"]

    res = {}
    for name in ("infonce_artist", "triplet_artist"):
        hc = HeadConfig(**{**cfg["defaults"], **cfg["variants"][name]})
        for seed in seeds:
            def validate(head) -> float:
                r, _ = bench.run(val, apply_head(head, emb), apply_head(head, bg), normalize=True)
                return vscore(r)

            head, hist = train_head(views, artists, hc, seed, validate)
            r_val, _ = bench.run(val, apply_head(head, emb), apply_head(head, bg), normalize=True)
            r_test, _ = bench.run(test, apply_head(head, emb), apply_head(head, bg), normalize=True,
                                  transfer_thresholds=thresholds_of(r_val))
            res.setdefault(name, []).append({"seed": seed, "val": r_val, "test": r_test, "epochs": len(hist) - 1})
            d = out_dir(ds) / "head" / name / f"seed{seed}"
            d.mkdir(parents=True, exist_ok=True)
            torch.save({"state_dict": head.state_dict(), "config": hc.__dict__}, d / "head.pt")
            pd.DataFrame(hist).to_csv(d / "history.csv", index=False)
            print(f"{name} seed {seed}: oracle {r_test['operating_points']['fpr1']['recall']:.3f}")
    (out_dir(ds) / "head_metrics.json").write_text(json.dumps(res, indent=2, default=float), encoding="utf-8")


def _same_artist_confusion(bench: Benchmark, split: str, emb: np.ndarray, bg: np.ndarray, normalize: bool,
                           thr_val: dict | None) -> dict:
    view = bench.split(split)
    q, r = emb[view.query_rows], emb[view.ref_rows]
    retr = search_cosine(q, r, 1)
    if normalize:
        retr = normalize_with_background(retr, q, bg)
    o = bench.originals.set_index("image_id")["artist"]
    ref_artist = view.refs["image_id"].map(o).to_numpy()
    qa = np.where(view.queries["is_negative"], view.queries["related_artist"],
                  view.queries["original_id"].map(o)).astype(object)
    top = retr.ref_idx[:, 0]
    score = retr.scores[:, 0]
    pos = view.gt >= 0
    neg = ~pos
    correct = top == view.gt
    same_artist_wrong = (~correct) & (ref_artist[top] == qa)
    thr = (thr_val or {}).get("r80")
    if thr is None:
        thr = _threshold_at_recall(score, correct, pos, 0.80)
    return {
        "copies": int(pos.sum()),
        "top1_correct": float(correct[pos].mean()),
        "top1_same_artist_other_work": float(same_artist_wrong[pos].mean()),
        "top1_wrong_other": float((~correct & ~same_artist_wrong)[pos].mean()),
        "hard_negatives": int(neg.sum()),
        "hard_neg_top1_same_artist": float((ref_artist[top] == qa)[neg].mean()),
        "hard_neg_fpr_at_recall80": float((score[neg] >= thr).mean()) if math.isfinite(thr) else float("nan"),
        "threshold_r80": float(thr),
    }


def part_e3(bench: Benchmark, ds: Path) -> None:
    res = {}
    for name, label in DESCRIPTORS.items():
        e = cached(bench, name)
        if e is None:
            print(f"skip {name}: not cached")
            continue
        emb, bg = e
        for norm in (False, True):
            key = label + (" + norm" if norm else "")
            v = _same_artist_confusion(bench, "val", emb, bg, norm, None)
            t = _same_artist_confusion(bench, "test", emb, bg, norm, {"r80": v["threshold_r80"]})
            res[key] = t
            print(f"{key:24s} top-1 same-artist other work {t['top1_same_artist_other_work']:.3f}  "
                  f"hard-neg FPR @R80 {t['hard_neg_fpr_at_recall80']:.3f}")
    (out_dir(ds) / "e3_metrics.json").write_text(json.dumps(res, indent=2), encoding="utf-8")


def f3(x) -> str:
    return "—" if x is None or (isinstance(x, float) and not math.isfinite(x)) else f"{x:.3f}"


def part_report(ds: Path) -> None:
    d = out_dir(ds)
    L = ["# DINOv2 and the \"copy vs same style\" experiment (`16_dinov2_e3.py`)", ""]
    if (d / "e3_metrics.json").exists():
        e = json.loads((d / "e3_metrics.json").read_text(encoding="utf-8"))
        L += ["## E3: does the descriptor confuse a copy with another work of the same artist? (test)", "",
              "Threshold for the hard-negative column: the score that finds 80% of copies on val, transferred to test.", "",
              "| descriptor | top-1 correct | top-1 = other work of the same artist | top-1 = unrelated work | hard negatives: top-1 is the artist's work | hard-neg FPR @ recall 80% |",
              "|---|---|---|---|---|---|",
              *(f"| {k} | {f3(v['top1_correct'])} | {f3(v['top1_same_artist_other_work'])} | {f3(v['top1_wrong_other'])} | "
                f"{f3(v['hard_neg_top1_same_artist'])} | {f3(v['hard_neg_fpr_at_recall80'])} |" for k, v in e.items()), ""]
    if (d / "baseline_metrics.json").exists():
        b = json.loads((d / "baseline_metrics.json").read_text(encoding="utf-8"))
        L += ["## DINOv2 as a copy descriptor (protocol of 05_eval_baselines), test", "",
              "| method | muAP | recall @ FPR≤1% (val thr) | actual FPR | recall (oracle) | AUC |", "|---|---|---|---|---|---|"]
        for k, r in b.items():
            t = r["test"]
            op = t["operating_points"]
            L.append(f"| {k} | {f3(t['muap'])} | {f3(op['fpr1_from_val']['recall'])} | {f3(op['fpr1_from_val']['hard_negative_fpr'].get('all'))} | "
                     f"{f3(op['fpr1']['recall'])} | {f3(t['auc_copy_vs_hard_negative'])} |")
        L.append("")
    if (d / "head_metrics.json").exists():
        h = json.loads((d / "head_metrics.json").read_text(encoding="utf-8"))
        L += ["## Residual head over DINOv2 (mean ± std over seeds), test", "",
              "| variant | seeds | muAP | recall (oracle) | AUC |", "|---|---|---|---|---|"]
        for k, runs in h.items():
            mu = [r["test"]["muap"] for r in runs]
            orc = [r["test"]["operating_points"]["fpr1"]["recall"] for r in runs]
            auc = [r["test"]["auc_copy_vs_hard_negative"] for r in runs]
            L.append(f"| {k} | {len(runs)} | {np.mean(mu):.3f} ± {np.std(mu):.3f} | {np.mean(orc):.3f} ± {np.std(orc):.3f} | "
                     f"{np.mean(auc):.3f} ± {np.std(auc):.3f} |")
        L.append("")
    (d / "summary.md").write_text("\n".join(L), encoding="utf-8")
    print("->", d / "summary.md")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dataset", type=Path, default=Path("data/processed/artbench_v1"))
    ap.add_argument("--catalog", type=Path, default=Path("data/manifests/catalog.parquet"))
    ap.add_argument("--part", required=True, choices=["embed", "baseline", "trainviews", "head", "e3", "report"])
    ap.add_argument("--seeds", type=int, nargs="+", default=[0, 1, 2, 3, 4])
    args = ap.parse_args()
    os.chdir(ROOT)
    if args.part == "report":
        return part_report(args.dataset)
    bench = Benchmark(args.dataset, args.catalog)
    bench.background["path"] = bench.background["path"].map(rebase)
    {"embed": lambda: part_embed(bench),
     "baseline": lambda: part_baseline(bench, args.dataset),
     "trainviews": lambda: part_trainviews(bench, args.dataset, args.catalog),
     "head": lambda: part_head(bench, args.dataset, args.seeds),
     "e3": lambda: part_e3(bench, args.dataset)}[args.part]()


if __name__ == "__main__":
    main()
