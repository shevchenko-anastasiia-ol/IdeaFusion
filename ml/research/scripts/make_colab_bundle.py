"""Архів з кодом, даними й вагами для GPU-кроків у Colab.

Запуск:
    py scripts/make_colab_bundle.py

Результат: ../ml_colab_bundle.zip (поруч із папкою ml)
"""

from __future__ import annotations

import argparse
import zipfile
from pathlib import Path

ML = Path(__file__).resolve().parents[2]
INCLUDE = [
    "research/src", "research/scripts", "research/configs", "research/pyproject.toml",
    "research/data/processed/artbench_v1", "research/data/manifests", "research/data/embeddings/artbench_v1",
    "research/data/raw/artbench-pd/images",
    "models/v1/sscd_disc_mixup.torchscript.pt", "models/v1/manifest.json", "models/v1/thresholds.json",
    "models/v1/fusion_model.joblib", "models/v1/background_sscd.npy",
]
SKIP = {".venv", "__pycache__", ".pytest_cache"}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, default=ML.parent / "ml_colab_bundle.zip")
    ap.add_argument("--with-wikiart", action="store_true", help="add research/data/raw/wikiart (for 17)")
    ap.add_argument("--with-copydays", action="store_true", help="add research/data/raw/copydays (for 15)")
    args = ap.parse_args()
    items = INCLUDE + (["research/data/raw/wikiart"] if args.with_wikiart else []) + (["research/data/raw/copydays"] if args.with_copydays else [])
    n = 0
    with zipfile.ZipFile(args.out, "w", compression=zipfile.ZIP_STORED) as z:
        for item in items:
            p = ML / item
            if not p.exists():
                print("skip (missing):", item)
                continue
            files = [p] if p.is_file() else [f for f in p.rglob("*") if f.is_file() and not SKIP & set(f.parts)]
            for f in files:
                z.write(f, f.relative_to(ML).as_posix())
                n += 1
    print(f"{n} files -> {args.out} ({args.out.stat().st_size / 2 ** 20:.0f} MB)")


if __name__ == "__main__":
    main()
