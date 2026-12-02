"""Перевірка SSCD на INRIA Copydays: коректність (Е1) і забування після донавчання.

Запуск:
    uv run python scripts/15_copydays_eval.py --download --distractors-artbench 2000 --weights ../models/v1/sscd_disc_mixup.torchscript.pt runs/finetune_artbench_v1/sscd_finetuned.torchscript.pt

Результати: runs/copydays/ (summary.md, <ваги>.json); дані — data/raw/copydays/
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
IMG = {".jpg", ".jpeg", ".png"}


ARCHIVES = {
    "copydays_original": ["http://pascal.inrialpes.fr/data2/holidays/copydays_original.tar.gz",
                          "https://dl.fbaipublicfiles.com/vissl/datasets/copydays_original.tar.gz"],
    "copydays_strong": ["http://pascal.inrialpes.fr/data2/holidays/copydays_strong.tar.gz",
                        "https://dl.fbaipublicfiles.com/vissl/datasets/copydays_strong.tar.gz"],
}


def download(out: Path) -> None:
    import tarfile
    import urllib.request

    out.mkdir(parents=True, exist_ok=True)
    for name, urls in ARCHIVES.items():
        folder = out / name
        if folder.exists() and any(folder.rglob("*.jpg")):
            print(f"{name}: already there")
            continue
        tgz = out / f"{name}.tar.gz"
        for url in urls:
            if tgz.exists():
                break
            try:
                print(f"downloading {url}")
                part = tgz.with_suffix(".part")
                urllib.request.urlretrieve(url, part)
                part.replace(tgz)
            except OSError as e:
                print(f"  failed: {e}")
        if not tgz.exists():
            raise SystemExit(f"could not download {name}: save it by hand as {tgz} (links: {', '.join(urls)})")
        folder.mkdir(exist_ok=True)
        with tarfile.open(tgz) as t:
            members = [m for m in t.getmembers() if m.isfile() and Path(m.name).suffix.lower() in IMG]
            for m in members:
                m.name = Path(m.name).name
                t.extract(m, folder)
        print(f"{name}: {len(members)} images")


def export_hf(repo: str, out: Path) -> None:
    from datasets import load_dataset

    ds = load_dataset(repo)
    for split_name, split in ds.items():
        cols = split.column_names
        img_col = next((c for c in cols if split.features[c].__class__.__name__ == "Image"), None)
        name_col = next((c for c in cols if any(k in c.lower() for k in ("file", "name", "path", "id"))), None)
        group_col = next((c for c in cols if any(k in c.lower() for k in ("type", "category", "attack", "split", "subset"))), None)
        if img_col is None or name_col is None:
            raise SystemExit(f"cannot map the HF columns {cols} of split {split_name}; export the images by hand")
        for row in split:
            group = str(row[group_col]) if group_col else split_name
            stem = Path(str(row[name_col])).stem
            folder = out / ("copydays_original" if "orig" in group.lower() else f"copydays_{group}")
            folder.mkdir(parents=True, exist_ok=True)
            row[img_col].convert("RGB").save(folder / f"{stem}.jpg", quality=95)
    print("exported to", out)


def collect(root: Path) -> tuple[list[Path], list[tuple[Path, str]]]:
    files = [p for p in root.rglob("*") if p.suffix.lower() in IMG]
    originals = [p for p in files if "original" in p.as_posix().lower()]
    queries = []
    for p in files:
        if p in originals:
            continue
        low = p.as_posix().lower()
        group = "strong" if "strong" in low else "crops" if "crop" in low else "jpeg" if "jpeg" in low else "other"
        queries.append((p, group))
    if not originals or not queries:
        raise SystemExit(f"no Copydays originals/queries under {root}")
    return originals, queries


def evaluate(q: np.ndarray, r: np.ndarray, gt: np.ndarray, groups: np.ndarray) -> dict:
    sim = q @ r.T
    order = np.argsort(-sim, axis=1)
    rank = np.argmax(order == gt[:, None], axis=1)
    ap = 1.0 / (rank + 1)
    res = {f"mAP_{g}": float(ap[groups == g].mean()) for g in np.unique(groups)}
    res["mAP_all"] = float(ap.mean())
    res["top1_all"] = float((rank == 0).mean())
    k = min(10, r.shape[0])
    top = order[:, :k]
    scores = np.take_along_axis(sim, top, axis=1).ravel()
    correct = (top == gt[:, None]).ravel()
    o = np.argsort(-scores, kind="stable")
    hits = correct[o]
    prec = np.cumsum(hits) / np.arange(1, len(hits) + 1)
    res["muAP_all"] = float((prec * hits).sum() / len(q))
    return res


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--copydays", type=Path, default=Path("data/raw/copydays"))
    ap.add_argument("--hf", help="Hugging Face dataset to export into --copydays first")
    ap.add_argument("--distractors", type=Path, help="folder of unrelated images added to the index")
    ap.add_argument("--max-distractors", type=int, default=10000)
    ap.add_argument("--distractors-artbench", type=int, default=0,
                    help="add N ArtBench catalog works that are not in the dataset as distractors")
    ap.add_argument("--download", action="store_true",
                    help="fetch copydays_original + copydays_strong (the archives the HF mirror's script uses)")
    ap.add_argument("--weights", type=Path, nargs="+", default=[Path("../models/v1/sscd_disc_mixup.torchscript.pt")])
    args = ap.parse_args()
    os.chdir(ROOT)
    if args.download:
        download(args.copydays)
    if args.hf:
        export_hf(args.hf, args.copydays)

    import importlib.util

    import torch

    spec = importlib.util.spec_from_file_location("ft", ROOT / "scripts" / "14_finetune_sscd.py")
    ft = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ft)

    originals, queries = collect(args.copydays)
    block = {p.stem[:4]: i for i, p in enumerate(sorted(originals))}
    originals = sorted(originals)
    keep = [(p, g) for p, g in queries if p.stem[:4] in block]
    gt = np.array([block[p.stem[:4]] for p, _ in keep])
    groups = np.array([g for _, g in keep])
    distractors = []
    if args.distractors:
        distractors = sorted(p for p in args.distractors.rglob("*") if p.suffix.lower() in IMG)[: args.max_distractors]
    if args.distractors_artbench:
        import pandas as pd

        from copydet.benchmark import Benchmark

        bench = Benchmark(Path("data/processed/artbench_v1"), Path("data/manifests/catalog.parquet"))
        cat = pd.read_parquet("data/manifests/catalog.parquet")
        cat = cat[~cat["image_id"].isin(bench.used_ids | set(bench.background["image_id"]))]
        picked = cat.sample(min(args.distractors_artbench, len(cat)), random_state=0)["path"].map(ft.rebase)
        distractors += [Path(p) for p in picked if Path(p).exists()]
    print(f"originals {len(originals)}, queries {len(keep)} ({ {str(g): int(n) for g, n in zip(*np.unique(groups, return_counts=True))} }), distractors {len(distractors)}")

    device = "cuda" if torch.cuda.is_available() else "cpu"
    out = ROOT / "runs" / "copydays"
    out.mkdir(parents=True, exist_ok=True)
    results = {}
    for w in args.weights:
        model = torch.jit.load(str(w), map_location=device).eval()
        r = ft.embed_paths(model, originals + distractors, device, device == "cuda")
        q = ft.embed_paths(model, [p for p, _ in keep], device, device == "cuda")
        res = evaluate(q, r, gt, groups)
        res.update(weights=str(w), n_index=len(r), n_queries=len(q))
        results[w.name] = res
        (out / f"{w.stem}.json").write_text(json.dumps(res, indent=2), encoding="utf-8")
        print(w.name, {k: round(v, 4) for k, v in res.items() if isinstance(v, float)})

    keys = sorted({k for r in results.values() for k in r if k.startswith(("mAP", "muAP", "top1"))})
    lines = ["# SSCD on INRIA Copydays (`15_copydays_eval.py`)", "",
             f"Index: {len(originals)} originals + {len(distractors)} distractors "
             "(ArtBench paintings when --distractors-artbench is used; the paper's CD10K uses 10k YFCC photos, "
             "so absolute numbers are only roughly comparable - the before/after difference is what matters). "
             "Compare the original weights with the published Copydays result of SSCD (E1) and the fine-tuned "
             "weights with the original ones (forgetting).", "",
             "| weights | " + " | ".join(keys) + " |", "|---|" + "---|" * len(keys),
             *(f"| {n} | " + " | ".join(f"{r[k]:.4f}" for k in keys) + " |" for n, r in results.items()), ""]
    (out / "summary.md").write_text("\n".join(lines), encoding="utf-8")
    print("->", out / "summary.md")


if __name__ == "__main__":
    main()
