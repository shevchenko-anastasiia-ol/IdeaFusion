"""Наближений пошук FAISS (HNSW, IVF, IVF-PQ) проти точного на індексі 10 тис. – 1 млн векторів.

Запуск:
    uv run python scripts/13_ann_scale.py --sizes 10000 100000 1000000 --threads 8
    uv run python scripts/13_ann_scale.py --sizes 1000000 --skip-hnsw      # лише IVF на 1 млн

Результати: runs/ann_<dataset>/ (summary.md, metrics.json)
"""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

import faiss
import numpy as np
import pandas as pd

from copydet.benchmark import collage_backgrounds

ROOT = Path(__file__).resolve().parents[1]


def l2n(x: np.ndarray) -> np.ndarray:
    return (x / np.linalg.norm(x, axis=1, keepdims=True)).astype(np.float32)


def load_real(ds: Path):
    z = np.load(ds.parents[1] / "embeddings" / ds.name / "sscd.npz")
    emb = dict(zip(z["keys"], z["emb"]))
    q = pd.read_parquet(ds / "queries.parquet")
    o = pd.read_parquet(ds / "originals.parquet")
    d = pd.read_parquet(ds / "distractors.parquet")
    qt = q[q["split"] == "test"].reset_index(drop=True)
    bg_ids = collage_backgrounds(qt)
    refs = pd.concat([o[o["split"] == "test"], d[~d["image_id"].isin(bg_ids)]], ignore_index=True)
    ref_vec = l2n(np.stack([emb["ds:" + p] for p in refs["path"]]))
    q_vec = l2n(np.stack([emb["ds:" + p] for p in qt["path"]]))
    gt = qt["original_id"].map({i: k for k, i in enumerate(refs["image_id"])}).fillna(-1).astype(int).to_numpy()

    pool = [emb["ds:" + p] for p in o.loc[o["split"] != "test", "path"]]
    pool += [emb["ds:" + p] for p in d.loc[d["image_id"].isin(bg_ids), "path"]]
    tr = ds.parents[1] / "embeddings" / ds.name / "train_sscd.npz"
    if tr.exists():
        pool += list(np.load(tr)["emb"][:, 0])
    bgf = ROOT.parent / "models" / "v1" / "background_sscd.npy"
    if bgf.exists():
        pool += list(np.load(bgf))
    pool = l2n(np.unique(np.stack(pool), axis=0))
    return q_vec, ref_vec, gt, pool, qt


def synthetic_into(out: np.ndarray, pool: np.ndarray, seed: int = 0) -> None:
    n = len(out)
    if n == 0:
        return
    rng = np.random.default_rng(seed)
    mu = pool.mean(0)
    xc = pool - mu
    _, s, vt = np.linalg.svd(xc, full_matrices=False)
    r = 128
    comp = (vt[:r] * (s[:r, None] / np.sqrt(len(pool) - 1))).astype(np.float32)
    resid = np.sqrt(np.maximum(xc.var(0) - (comp ** 2).sum(0), 1e-8)).astype(np.float32)
    for i in range(0, n, 50_000):
        m = min(50_000, n - i)
        x = mu + rng.standard_normal((m, r), dtype=np.float32) @ comp + rng.standard_normal((m, pool.shape[1]), dtype=np.float32) * resid
        out[i:i + m] = x / np.linalg.norm(x, axis=1, keepdims=True)


def knn(q: np.ndarray, base: np.ndarray, k: int, chunk: int = 100_000) -> tuple[np.ndarray, np.ndarray]:
    if len(base) <= chunk:
        return faiss.knn(q, base, k, metric=faiss.METRIC_INNER_PRODUCT)
    best_s = np.full((len(q), k), -np.inf, np.float32)
    best_i = np.full((len(q), k), -1, np.int64)
    for i in range(0, len(base), chunk):
        s, idx = faiss.knn(q, np.ascontiguousarray(base[i:i + chunk]), k, metric=faiss.METRIC_INNER_PRODUCT)
        s_all, i_all = np.concatenate([best_s, s], 1), np.concatenate([best_i, idx + i], 1)
        order = np.argsort(-s_all, axis=1)[:, :k]
        best_s, best_i = np.take_along_axis(s_all, order, 1), np.take_along_axis(i_all, order, 1)
    return best_s, best_i


def memory_mb(index) -> float:
    return len(faiss.serialize_index(index)) / 2 ** 20


def exact_per_query_ms(base: np.ndarray, q: np.ndarray, n: int = 100) -> float:
    t = []
    for i in range(min(n, len(q))):
        t0 = time.perf_counter()
        knn(q[i:i + 1], base, 10)
        t.append(1000 * (time.perf_counter() - t0))
    return float(np.median(t))


def per_query_ms(index, q: np.ndarray, k: int = 10, n: int = 300) -> float:
    t = []
    for i in range(min(n, len(q))):
        t0 = time.perf_counter()
        index.search(q[i:i + 1], k)
        t.append(1000 * (time.perf_counter() - t0))
    return float(np.median(t))


def run_size(q, refs, gt, pool, n_total: int, threads: int, skip_hnsw: bool = False) -> dict:
    n_real = min(len(pool), max(0, n_total - len(refs)))
    n_syn = max(0, n_total - len(refs) - n_real)
    d = refs.shape[1]
    shape = (len(refs) + n_real + n_syn, d)
    if shape[0] >= 500_000:
        mm = ROOT / "runs" / "_ann_base.f32"
        base = np.memmap(mm, np.float32, "w+", shape=shape)
    else:
        base = np.empty(shape, np.float32)
    base[:len(refs)] = refs
    base[len(refs):len(refs) + n_real] = pool[:n_real]
    synthetic_into(base[len(refs) + n_real:], pool)
    res = {"n": int(len(base)), "real_background": int(n_real), "synthetic_background": int(n_syn)}

    t0 = time.time()
    s_ex, i_ex = knn(q, base, 10)
    res["exact"] = {
        "batch_s": time.time() - t0,
        "ms_per_query": exact_per_query_ms(base, q),
        "memory_mb": base.nbytes / 2 ** 20,
        "top1_is_original": float((i_ex[gt >= 0, 0] == gt[gt >= 0]).mean()),
        "original_in_top5": float((i_ex[gt >= 0, :5] == gt[gt >= 0, None]).any(1).mean()),
    }
    if len(base) > len(refs):
        res["bg_similarity_top1_median"] = float(np.median(knn(q[:1000], base[len(refs):], 1)[0]))
    if n_real and n_syn:
        for name, part in (("real", base[len(refs):len(refs) + n_real]),
                           ("synthetic", base[len(refs) + n_real:len(refs) + n_real + min(n_syn, n_real)])):
            res[f"bg_similarity_top1_median_{name}_only"] = float(np.median(knn(q[:1000], part, 1)[0]))

    def score(index, name: str, build_s: float) -> None:
        s, i = index.search(q, 10)
        rec10 = np.mean([len(set(a) & set(b)) / 10 for a, b in zip(i, i_ex)])
        res[name] = {
            "recall_at_10_vs_exact": float(rec10),
            "top1_agreement": float((i[:, 0] == i_ex[:, 0]).mean()),
            "top1_is_original": float((i[gt >= 0, 0] == gt[gt >= 0]).mean()),
            "original_in_top5": float((i[gt >= 0, :5] == gt[gt >= 0, None]).any(1).mean()),
            "ms_per_query": per_query_ms(index, q),
            "memory_mb": memory_mb(index),
            "build_s": build_s,
        }
        print(f"  {name:28s} R@10 {rec10:.4f} top1-orig {res[name]['top1_is_original']:.4f} "
              f"{res[name]['ms_per_query']:.2f} ms {res[name]['memory_mb']:.0f} MB build {build_s:.0f}s", flush=True)

    sq = len(base) >= 500_000
    t0 = time.time()
    if skip_hnsw:
        pass
    elif sq:
        hnsw = faiss.IndexHNSWSQ(d, faiss.ScalarQuantizer.QT_8bit, 32, faiss.METRIC_INNER_PRODUCT)
        hnsw.train(base[np.random.default_rng(2).choice(len(base), 100_000, replace=False)])
    else:
        hnsw = faiss.IndexHNSWFlat(d, 32, faiss.METRIC_INNER_PRODUCT)
    if not skip_hnsw:
        hnsw.hnsw.efConstruction = 64 if sq else 100
        hnsw.add(base)
        b = time.time() - t0
        for ef in (32, 64, 128, 256, 512):
            hnsw.hnsw.efSearch = ef
            score(hnsw, f"HNSW{'-SQ8' if sq else ''} M=32 ef={ef}", b)
        del hnsw

    nlist = int(4 * np.sqrt(len(base)))
    t0 = time.time()
    if sq:
        ivf = faiss.IndexIVFScalarQuantizer(faiss.IndexFlatIP(d), d, nlist, faiss.ScalarQuantizer.QT_8bit, faiss.METRIC_INNER_PRODUCT)
    else:
        ivf = faiss.IndexIVFFlat(faiss.IndexFlatIP(d), d, nlist, faiss.METRIC_INNER_PRODUCT)
    ivf.train(base[np.random.default_rng(0).choice(len(base), min(len(base), 50 * nlist), replace=False)])
    for i in range(0, len(base), 100_000):
        ivf.add(np.ascontiguousarray(base[i:i + 100_000]))
    b = time.time() - t0
    for nprobe in (4, 16, 64, 256):
        ivf.nprobe = nprobe
        score(ivf, f"IVF-{'SQ8' if sq else 'Flat'} nlist={nlist} nprobe={nprobe}", b)
    del ivf

    if len(base) >= 100_000:
        t0 = time.time()
        pq = faiss.IndexIVFPQ(faiss.IndexFlatIP(d), d, nlist, 64, 8, faiss.METRIC_INNER_PRODUCT)
        pq.train(base[np.random.default_rng(1).choice(len(base), min(len(base), 100_000), replace=False)])
        for i in range(0, len(base), 100_000):
            pq.add(np.ascontiguousarray(base[i:i + 100_000]))
        pq.nprobe = 32
        score(pq, f"IVF-PQ64 nlist={nlist} nprobe=32", time.time() - t0)
    return res


def write_summary(res: dict, out: Path) -> None:
    L = ["# Approximate search at scale (`13_ann_scale.py`, E6)", "",
         f"Real test queries: {res['n_queries']} (copies and hard negatives); background: real SSCD vectors of other works "
         f"({res['real_pool']}) then synthetic (Gaussian fitted to them). CPU threads: {res['threads']}. Latency = one query at a time, median.", ""]
    for n, r in res["sizes"].items():
        L += [f"## N = {int(n):,} (real background {r['real_background']:,}, synthetic {r['synthetic_background']:,})".replace(",", " "), ""]
        if "bg_similarity_top1_median_real_only" in r:
            L += [f"Median similarity of a query to its nearest background vector: real {r['bg_similarity_top1_median_real_only']:.3f}, "
                  f"synthetic {r['bg_similarity_top1_median_synthetic_only']:.3f}.", ""]
        L += ["| index | recall@10 vs exact | top-1 agreement | original is top-1 | original in top-5 (candidates) | ms/query | memory, MB | build, s |",
              "|---|---|---|---|---|---|---|---|",
              f"| exact (FlatIP) | 1.000 | 1.000 | {r['exact']['top1_is_original']:.4f} | {r['exact']['original_in_top5']:.4f} | {r['exact']['ms_per_query']:.2f} | {r['exact']['memory_mb']:.0f} | 0 |"]
        for k, v in r.items():
            if isinstance(v, dict) and "recall_at_10_vs_exact" in v:
                L.append(f"| {k} | {v['recall_at_10_vs_exact']:.4f} | {v['top1_agreement']:.4f} | {v['top1_is_original']:.4f} | {v['original_in_top5']:.4f} | "
                         f"{v['ms_per_query']:.2f} | {v['memory_mb']:.0f} | {v['build_s']:.0f} |")
        L.append("")
    L += ["`recall@10 vs exact` counts all ten neighbours, most of which are unrelated works at similar low similarity, so it "
          "understates what matters for the pipeline: whether the original reaches the 5 candidates that are verified.", "",
          "The methodology's target: approximate search loses no more than 1-2% recall. End-to-end latency of a check = "
          "descriptor (~124 ms) + search (this table) + verification of 5 candidates (~255 ms), see `service/benchmarks/latency.md`.", ""]
    (out / "summary.md").write_text("\n".join(L), encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dataset", type=Path, default=Path("data/processed/artbench_v1"))
    ap.add_argument("--sizes", type=int, nargs="+", default=[10_000, 100_000, 1_000_000])
    ap.add_argument("--threads", type=int, default=2)
    ap.add_argument("--skip-hnsw", action="store_true", help="only exact, IVF-Flat and IVF-PQ (HNSW at this size already measured)")
    args = ap.parse_args()
    os.chdir(ROOT)
    faiss.omp_set_num_threads(args.threads)
    out = ROOT / "runs" / f"ann_{args.dataset.name}"
    out.mkdir(parents=True, exist_ok=True)
    q, refs, gt, pool, qt = load_real(args.dataset)
    path = out / "metrics.json"
    res = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"sizes": {}}
    res.update(n_queries=int(len(q)), real_pool=int(len(pool)), threads=args.threads)
    for n in args.sizes:
        print(f"N = {n}", flush=True)
        res["sizes"][str(n)] = run_size(q, refs, gt, pool, n, args.threads, args.skip_hnsw)
        path.write_text(json.dumps(res, indent=2), encoding="utf-8")
        write_summary(res, out)
    print(f"-> {out}")


if __name__ == "__main__":
    main()
