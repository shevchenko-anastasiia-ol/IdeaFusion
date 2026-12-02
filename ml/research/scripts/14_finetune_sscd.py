"""Донавчання SSCD на ілюстраціях (layer3-4 і проєкція, InfoNCE + KoLeo), потрібен GPU.

Запуск:
    python scripts/14_finetune_sscd.py --epochs 6 --workers 2
    python scripts/14_finetune_sscd.py --smoke        # швидка перевірка коду на CPU

Результати: runs/finetune_<dataset>/ (sscd_finetuned.torchscript.pt, history.csv, metrics.json, summary.md),
вектори — data/embeddings/<dataset>/sscd_ft.npz
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import re
import time
from pathlib import Path

import numpy as np
import pandas as pd
import torch
import torch.nn.functional as F
from torchvision import transforms

from copydet import augment
from copydet.benchmark import Benchmark, thresholds_of
from copydet.descriptors import IMAGENET_MEAN, IMAGENET_STD
from copydet.head import ArtistBatchSampler, info_nce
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


TRAIN_FROM = {"layer1": "backbone.blocks.0", "layer2": "backbone.blocks.1", "layer3": "backbone.blocks.2",
              "layer4": "backbone.blocks.3", "projection": "embeddings"}


def koleo(z: torch.Tensor, eps: float = 1e-8) -> torch.Tensor:
    with torch.no_grad():
        d = torch.cdist(z, z)
        d.fill_diagonal_(math.inf)
        nn_idx = d.argmin(dim=1)
    return -torch.log((z - z[nn_idx]).norm(dim=1) + eps).mean()


class PairViews(torch.utils.data.Dataset):
    def __init__(self, paths: list[str], seed: int, size: int = 256):
        self.paths, self.seed = paths, seed
        self.types = list(augment.TRAINABLE_TYPES)
        self.tf = transforms.Compose([transforms.Resize((size, size)), transforms.ToTensor(),
                                      transforms.Normalize(IMAGENET_MEAN, IMAGENET_STD)])
        self.epoch = 0

    def __len__(self) -> int:
        return len(self.paths)

    def _view(self, img, rng):
        if rng.random() < 0.2:
            return img
        t = self.types[int(rng.integers(len(self.types)))]
        try:
            return augment.apply(t, img, rng)[0]
        except Exception:
            return img

    def __getitem__(self, i: int):
        img = load_rgb(self.paths[i])
        rng = np.random.default_rng([self.seed, self.epoch, i])
        return self.tf(self._view(img, rng)), self.tf(self._view(img, rng))


def set_trainable(model, train_from: str) -> list[str]:
    prefix = TRAIN_FROM[train_from]
    names = [n for n, _ in model.named_parameters()]
    start = next(i for i, n in enumerate(names) if n.startswith(prefix))
    trainable = []
    for i, (n, p) in enumerate(model.named_parameters()):
        p.requires_grad_(i >= start)
        if i >= start:
            trainable.append(n)
    return trainable


def freeze_bn(model) -> None:
    model.train()
    for _, m in model.named_modules():
        if getattr(m, "original_name", type(m).__name__).startswith("BatchNorm"):
            m.eval()


@torch.inference_mode()
def embed_paths(model, paths: list[Path], device: str, amp: bool) -> np.ndarray:
    tf = transforms.Compose([transforms.Resize(288), transforms.ToTensor(), transforms.Normalize(IMAGENET_MEAN, IMAGENET_STD)])
    model.eval()
    out = np.empty((len(paths), 512), np.float32)
    for i, p in enumerate(paths):
        x = tf(load_rgb(p)).unsqueeze(0).to(device)
        with torch.autocast(device_type=device.split(":")[0], enabled=amp):
            out[i] = model(x).float().cpu().numpy()[0]
    return out / np.maximum(np.linalg.norm(out, axis=1, keepdims=True), 1e-12)


def score(bench: Benchmark, model, device: str, amp: bool, split: str, thresholds: dict | None = None,
          bg: np.ndarray | None = None) -> tuple[dict, np.ndarray, np.ndarray]:
    view = bench.split(split)
    rows = np.unique(np.concatenate([view.query_rows, view.ref_rows]))
    paths = bench.image_paths()
    emb = np.zeros((len(bench.image_keys), 512), np.float32)
    emb[rows] = embed_paths(model, [paths[i] for i in rows], device, amp)
    if bg is None:
        bg = embed_paths(model, bench.bg_paths(), device, amp)
    res, _ = bench.run(view, emb, bg, normalize=True, transfer_thresholds=thresholds)
    return res, emb, bg


def val_score(r: dict) -> float:
    return r["operating_points"]["fpr1"]["recall"] + 0.1 * r["muap"]


def training_pool(bench: Benchmark, catalog: Path, extra: int, seed: int) -> pd.DataFrame:
    spec = importlib.util.spec_from_file_location("embed_train", ROOT / "scripts" / "06_embed_train.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    pool = m.training_pool(bench, pd.read_parquet(catalog), extra, 8, seed)
    pool["path"] = pool["path"].map(rebase)
    return pool


def smoke() -> None:
    weights = ROOT.parent / "models" / "v1" / "sscd_disc_mixup.torchscript.pt"
    model = torch.jit.load(str(weights), map_location="cpu")
    names = set_trainable(model, "layer3")
    freeze_bn(model)
    params = [p for p in model.parameters() if p.requires_grad]
    opt = torch.optim.AdamW(params, lr=1e-5)
    before = {n: p.detach().clone() for n, p in model.named_parameters()}
    for _ in range(2):
        x1, x2 = torch.randn(8, 3, 160, 160), torch.randn(8, 3, 160, 160)
        z1, z2 = F.normalize(model(x1), dim=-1), F.normalize(model(x2), dim=-1)
        loss = info_nce(z1, z2, 0.05) + 30 * 0.5 * (koleo(z1) + koleo(z2))
        opt.zero_grad()
        loss.backward()
        opt.step()
    changed = [n for n, p in model.named_parameters() if not torch.equal(before[n], p.detach())]
    frozen_changed = [n for n in changed if n not in names]
    out = ROOT / "runs" / "finetune_smoke"
    out.mkdir(parents=True, exist_ok=True)
    torch.jit.save(model, str(out / "smoke.torchscript.pt"))
    reloaded = torch.jit.load(str(out / "smoke.torchscript.pt")).eval()
    with torch.inference_mode():
        y = reloaded(torch.randn(1, 3, 288, 300))
    print(f"trainable tensors {len(names)} of {len(before)}; changed {len(changed)}; frozen that changed {len(frozen_changed)}; "
          f"loss {loss.item():.3f}; reloaded output {tuple(y.shape)}")
    assert not frozen_changed and changed, "freezing does not work as intended"
    print("smoke test OK")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dataset", type=Path, default=Path("data/processed/artbench_v1"))
    ap.add_argument("--catalog", type=Path, default=Path("data/manifests/catalog.parquet"))
    ap.add_argument("--weights", type=Path, default=Path("../models/v1/sscd_disc_mixup.torchscript.pt"))
    ap.add_argument("--train-from", default="layer3", choices=list(TRAIN_FROM))
    ap.add_argument("--epochs", type=int, default=4)
    ap.add_argument("--lr", type=float, default=1e-5)
    ap.add_argument("--lr-proj", type=float, default=1e-4)
    ap.add_argument("--tau", type=float, default=0.05)
    ap.add_argument("--koleo", type=float, default=30.0, help="weight of the KoLeo entropy term (SSCD training used 30); try 3-10 if val drops")
    ap.add_argument("--artists-per-batch", type=int, default=16)
    ap.add_argument("--per-artist", type=int, default=4)
    ap.add_argument("--extra", type=int, default=2000, help="extra catalog works by train-only artists (as 06)")
    ap.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 1))
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--smoke", action="store_true")
    args = ap.parse_args()
    os.chdir(ROOT)
    if args.smoke:
        return smoke()

    device = "cuda" if torch.cuda.is_available() else "cpu"
    amp = device == "cuda"
    if device == "cpu":
        print("WARNING: no GPU - this will take many hours; use Colab/Kaggle (notebooks/finetune_sscd_colab.ipynb)")
    torch.manual_seed(args.seed)
    out = ROOT / "runs" / f"finetune_{args.dataset.name}"
    out.mkdir(parents=True, exist_ok=True)

    bench = Benchmark(args.dataset, args.catalog)
    bench.background["path"] = bench.background["path"].map(rebase)
    pool = training_pool(bench, args.catalog, args.extra, 7)
    print(pool.groupby("origin").size().to_string(), f"\nartists {pool['artist'].nunique()}")
    data = PairViews(pool["path"].tolist(), args.seed)
    rng = np.random.default_rng(args.seed)
    sampler = ArtistBatchSampler(pool["artist"].to_numpy(), args.artists_per_batch, args.per_artist, rng)

    model = torch.jit.load(str(args.weights), map_location=device)
    trainable = set_trainable(model, args.train_from)
    proj = [p for n, p in model.named_parameters() if p.requires_grad and n.startswith("embeddings")]
    body = [p for n, p in model.named_parameters() if p.requires_grad and not n.startswith("embeddings")]
    opt = torch.optim.AdamW([{"params": body, "lr": args.lr}, {"params": proj, "lr": args.lr_proj}], weight_decay=1e-4)
    steps_per_epoch = sum(1 for _ in ArtistBatchSampler(pool["artist"].to_numpy(), args.artists_per_batch, args.per_artist,
                                                         np.random.default_rng(0)))
    total_steps = max(1, args.epochs * steps_per_epoch)
    warmup = max(1, int(0.1 * total_steps))

    def lr_factor(step: int) -> float:
        if step < warmup:
            return (step + 1) / warmup
        progress = min(1.0, (step - warmup) / max(1, total_steps - warmup))
        return 0.02 + 0.98 * 0.5 * (1 + math.cos(math.pi * progress))

    sched = torch.optim.lr_scheduler.LambdaLR(opt, lr_factor)
    scaler = torch.amp.GradScaler(enabled=amp)
    print(f"trainable tensors: {len(trainable)} (from {trainable[0]}), steps/epoch {steps_per_epoch}, device {device}")

    t0 = time.time()
    base_val, _, _ = score(bench, model, device, amp, "val")
    history = [{"epoch": 0, "loss": float("nan"), "val_score": val_score(base_val), "minutes": (time.time() - t0) / 60}]
    best, best_state = val_score(base_val), {k: v.detach().clone() for k, v in model.state_dict().items()}
    print(f"epoch 0 (original SSCD): val score {best:.4f}")
    for epoch in range(1, args.epochs + 1):
        data.epoch = epoch
        loader = torch.utils.data.DataLoader(data, batch_sampler=list(sampler), num_workers=args.workers, pin_memory=amp,
                                             persistent_workers=False)
        freeze_bn(model)
        losses = []
        for x1, x2 in loader:
            x1, x2 = x1.to(device, non_blocking=True), x2.to(device, non_blocking=True)
            with torch.autocast(device_type=device, enabled=amp):
                z1 = F.normalize(model(x1).float(), dim=-1)
                z2 = F.normalize(model(x2).float(), dim=-1)
                loss = info_nce(z1, z2, args.tau) + args.koleo * 0.5 * (koleo(z1) + koleo(z2))
            opt.zero_grad(set_to_none=True)
            scaler.scale(loss).backward()
            scaler.step(opt)
            scaler.update()
            sched.step()
            losses.append(loss.item())
        r_val, _, _ = score(bench, model, device, amp, "val")
        s = val_score(r_val)
        history.append({"epoch": epoch, "loss": float(np.mean(losses)), "val_score": s, "minutes": (time.time() - t0) / 60})
        print(f"epoch {epoch}: loss {np.mean(losses):.4f}  val score {s:.4f}  ({(time.time() - t0) / 60:.0f} min)", flush=True)
        pd.DataFrame(history).to_csv(out / "history.csv", index=False)
        if s > best:
            best, best_state = s, {k: v.detach().clone() for k, v in model.state_dict().items()}

    model.load_state_dict(best_state)
    model.eval()
    torch.jit.save(model.cpu(), str(out / "sscd_finetuned.torchscript.pt"))
    model.to(device)
    r_val, emb_val, bg = score(bench, model, device, amp, "val")
    r_test, emb_test, _ = score(bench, model, device, amp, "test", thresholds_of(r_val), bg)
    emb = np.where(np.abs(emb_test).sum(1, keepdims=True) > 0, emb_test, emb_val)
    done = np.abs(emb).sum(1) > 0
    keys = np.array(bench.image_keys)[done].tolist() + bench.bg_keys
    np.savez(bench.cache_dir / "sscd_ft.npz", keys=np.array(keys), emb=np.concatenate([emb[done], bg]))

    metrics = {"args": {k: str(v) for k, v in vars(args).items()}, "best_val_score": best, "history": history,
               "val": r_val, "test": r_test}
    (out / "metrics.json").write_text(json.dumps(metrics, indent=2, default=float), encoding="utf-8")
    write_summary(out, r_test)
    print(f"-> {out}")


def write_summary(out: Path, r_test: dict) -> None:
    def row(name: str, t: dict) -> str:
        op = t["operating_points"]
        v = op.get("fpr1_from_val", op["fpr1"])
        return (f"| {name} | {t['muap']:.3f} | {v['recall']:.3f} | {v['hard_negative_fpr'].get('all', float('nan')):.3f} | "
                f"{op['fpr1']['recall']:.3f} | {t['auc_copy_vs_hard_negative']:.3f} |")

    lines = ["# SSCD fine-tuned on illustrations, split `test`", "",
             "| descriptor | muAP | recall @ FPR≤1% (val thr) | actual FPR | recall (oracle) | AUC |", "|---|---|---|---|---|---|"]
    base = ROOT / "runs" / out.name.replace("finetune_", "baselines_") / "metrics.json"
    if base.exists():
        lines.append(row("SSCD+norm, out of the box", json.loads(base.read_text(encoding="utf-8"))["sscd+norm"]["test"]))
    for suffix in ("_5seeds", ""):
        hd = ROOT / "runs" / (out.name.replace("finetune_", "head_") + suffix)
        best = None
        for f in hd.glob("*/seed*/metrics.json"):
            m = json.loads(f.read_text(encoding="utf-8"))
            if best is None or val_score(m["val"]) > val_score(best[1]["val"]):
                best = (f.parent.relative_to(hd).as_posix(), m)
        if best:
            lines.append(row(f"SSCD+norm + head (best on val: {best[0]})", best[1]["test"]))
            break
    lines.append(row("SSCD fine-tuned (+norm)", r_test))
    v = r_test["operating_points"].get("fpr1_from_val", r_test["operating_points"]["fpr1"])
    lines += ["", "Recall by modification type (val threshold): " +
              ", ".join(f"{t} {x:.2f}" for t, x in sorted(v["recall_by_type"].items())), "",
              "Forgetting check: `15_copydays_eval.py --weights ../models/v1/sscd_disc_mixup.torchscript.pt "
              f"runs/{out.name}/sscd_finetuned.torchscript.pt`.", ""]
    (out / "summary.md").write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    main()
