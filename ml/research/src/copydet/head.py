"""Залишкова проєкційна голова над SSCD, InfoNCE / triplet loss, семплери батчів."""

from __future__ import annotations

import copy
import math
from dataclasses import dataclass
from typing import Callable

import numpy as np
import torch
import torch.nn.functional as F
from torch import nn


class ResidualHead(nn.Module):
    def __init__(self, dim: int = 512, hidden: int = 1024, dropout: float = 0.1):
        super().__init__()
        self.mlp = nn.Sequential(
            nn.Linear(dim, hidden),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Linear(hidden, dim),
        )
        nn.init.zeros_(self.mlp[-1].weight)
        nn.init.zeros_(self.mlp[-1].bias)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return F.normalize(x + self.mlp(x), dim=-1)


class ProjectedHead(ResidualHead):
    def __init__(self, dim: int, out_dim: int, init: np.ndarray, hidden: int = 1024, dropout: float = 0.1):
        super().__init__(dim, hidden, dropout)
        self.proj = nn.Linear(dim, out_dim, bias=False)
        with torch.no_grad():
            self.proj.weight.copy_(torch.from_numpy(init[:out_dim].astype(np.float32)))

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return F.normalize(self.proj(x + self.mlp(x)), dim=-1)


def pca_basis(views: np.ndarray) -> np.ndarray:
    x = views.reshape(-1, views.shape[-1]).astype(np.float64)
    _, _, vt = np.linalg.svd(x - x.mean(0), full_matrices=False)
    return vt


def info_nce(z1: torch.Tensor, z2: torch.Tensor, tau: float) -> torch.Tensor:
    z = torch.cat([z1, z2])
    sim = z @ z.T / tau
    sim.fill_diagonal_(-math.inf)
    b = z1.shape[0]
    target = torch.cat([torch.arange(b, 2 * b), torch.arange(0, b)]).to(z.device)
    return F.cross_entropy(sim, target)


def batch_hard_triplet(z1: torch.Tensor, z2: torch.Tensor, margin: float) -> torch.Tensor:
    sim = z1 @ z2.T
    pos = sim.diag()
    neg = sim.masked_fill(torch.eye(len(sim), dtype=torch.bool, device=sim.device), -math.inf)
    hardest = torch.maximum(neg.max(dim=1).values, neg.max(dim=0).values)
    return F.relu(hardest - pos + margin).mean()


class ArtistBatchSampler:

    def __init__(self, artists: np.ndarray, artists_per_batch: int, per_artist: int, rng: np.random.Generator):
        self.rng = rng
        self.artists_per_batch = artists_per_batch
        self.per_artist = per_artist
        self.groups = [np.flatnonzero(artists == a) for a in np.unique(artists)]
        self.n = len(artists)

    def __iter__(self):
        pools = [self.rng.permutation(g).tolist() for g in self.groups]
        active = [a for a, p in enumerate(pools) if len(p) >= 2]
        while len(active) >= 2:
            chosen = self.rng.choice(active, size=min(self.artists_per_batch, len(active)), replace=False)
            batch: list[int] = []
            for a in chosen:
                batch += pools[a][: self.per_artist]
                pools[a] = pools[a][self.per_artist :]
            active = [a for a in active if len(pools[a]) >= 2]
            yield np.array(batch)


class RandomBatchSampler:
    def __init__(self, n: int, batch_size: int, rng: np.random.Generator):
        self.n, self.batch_size, self.rng = n, batch_size, rng

    def __iter__(self):
        perm = self.rng.permutation(self.n)
        for i in range(0, self.n - 1, self.batch_size):
            if len(perm[i : i + self.batch_size]) > 1:
                yield perm[i : i + self.batch_size]


@dataclass
class HeadConfig:
    loss: str = "infonce"
    sampler: str = "artist"
    tau: float = 0.05
    margin: float = 0.2
    hidden: int = 1024
    dropout: float = 0.1
    lr: float = 1e-3
    weight_decay: float = 1e-4
    epochs: int = 30
    artists_per_batch: int = 32
    per_artist: int = 8
    batch_size: int = 256
    patience: int = 8
    out_dim: int | None = None


def apply_head(head: nn.Module | None, x: np.ndarray, batch: int = 8192) -> np.ndarray:
    if head is None:
        return x
    head.eval()
    with torch.inference_mode():
        return np.concatenate([head(torch.from_numpy(x[i : i + batch])).numpy() for i in range(0, len(x), batch)])


def train_head(
    views: np.ndarray,
    artists: np.ndarray,
    cfg: HeadConfig,
    seed: int,
    validate: Callable[[nn.Module], float],
) -> tuple[nn.Module, list[dict]]:
    torch.manual_seed(seed)
    rng = np.random.default_rng(seed)
    if cfg.out_dim and cfg.out_dim != views.shape[2]:
        head = ProjectedHead(views.shape[2], cfg.out_dim, pca_basis(views), cfg.hidden, cfg.dropout)
    else:
        head = ResidualHead(views.shape[2], cfg.hidden, cfg.dropout)
    opt = torch.optim.AdamW(head.parameters(), lr=cfg.lr, weight_decay=cfg.weight_decay)
    sampler = (
        ArtistBatchSampler(artists, cfg.artists_per_batch, cfg.per_artist, rng)
        if cfg.sampler == "artist"
        else RandomBatchSampler(len(views), cfg.batch_size, rng)
    )
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=cfg.epochs)
    data = torch.from_numpy(views)

    best_score, best_state, history, stale = validate(head), copy.deepcopy(head.state_dict()), [], 0
    history.append({"epoch": 0, "loss": float("nan"), "val": best_score})
    for epoch in range(1, cfg.epochs + 1):
        head.train()
        losses = []
        for idx in sampler:
            pick = torch.from_numpy(np.stack([rng.choice(views.shape[1], 2, replace=False) for _ in idx]))
            x = data[torch.from_numpy(idx)]
            z1 = head(x[torch.arange(len(idx)), pick[:, 0]])
            z2 = head(x[torch.arange(len(idx)), pick[:, 1]])
            loss = info_nce(z1, z2, cfg.tau) if cfg.loss == "infonce" else batch_hard_triplet(z1, z2, cfg.margin)
            opt.zero_grad()
            loss.backward()
            opt.step()
            losses.append(loss.item())
        sched.step()
        score = validate(head)
        history.append({"epoch": epoch, "loss": float(np.mean(losses)), "val": score})
        if score > best_score:
            best_score, best_state, stale = score, copy.deepcopy(head.state_dict()), 0
        else:
            stale += 1
            if stale >= cfg.patience:
                break
    head.load_state_dict(best_state)
    head.eval()
    return head, history
