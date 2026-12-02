"""pgvector (як у сервісі: HNSW vector_ip_ops + фільтр виключень) проти точного пошуку FAISS на 10 тис. – 1 млн векторів.

Потрібен Postgres з розширенням vector (той самий, що для сервісу, або локальний).
Запуск:
    uv run --with "psycopg[binary]" --with pgvector python scripts/23_pgvector_bench.py --dsn postgresql://postgres@localhost:5432/postgres
    uv run ... python scripts/23_pgvector_bench.py --dsn ... --sizes 10000 100000 1000000 --hnsw-max 100000

Результати: runs/pgvector_<dataset>/ (summary.md, metrics.json)
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import time
from pathlib import Path

import faiss
import numpy as np
import psycopg
from pgvector.psycopg import register_vector

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("ann", ROOT / "scripts" / "13_ann_scale.py")
ann = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ann)


def build_base(refs: np.ndarray, pool: np.ndarray, n_total: int) -> np.ndarray:
    n_real = min(len(pool), max(0, n_total - len(refs)))
    base = np.empty((max(n_total, len(refs)), refs.shape[1]), np.float32)
    base[:len(refs)] = refs
    base[len(refs):len(refs) + n_real] = pool[:n_real]
    ann.synthetic_into(base[len(refs) + n_real:], pool)
    return base


def load_table(conn, base: np.ndarray, owners: np.ndarray) -> float:
    t0 = time.time()
    conn.execute("DROP TABLE IF EXISTS bench_fp")
    conn.execute("CREATE TABLE bench_fp (id integer PRIMARY KEY, owner_user_id text NOT NULL, team_id text, embedding vector(512) NOT NULL)")
    with conn.cursor().copy("COPY bench_fp (id, owner_user_id, team_id, embedding) FROM STDIN WITH (FORMAT BINARY)") as cp:
        cp.set_types(["int4", "text", "text", "vector"])
        for i in range(len(base)):
            cp.write_row((i, f"u{owners[i]}", None, base[i]))
    conn.execute("ANALYZE bench_fp")
    return time.time() - t0


def query_all(conn, q: np.ndarray, k: int, filtered: bool, timed: int = 300) -> tuple[np.ndarray, float]:
    sql_f = ("SELECT id FROM bench_fp WHERE NOT (owner_user_id = ANY(%s)) AND (team_id IS NULL OR NOT (team_id = ANY(%s))) "
             "ORDER BY embedding <#> %s LIMIT %s")
    sql_p = "SELECT id FROM bench_fp ORDER BY embedding <#> %s LIMIT %s"
    out = np.full((len(q), k), -1, np.int64)
    times = []
    qowners = np.random.default_rng(1).integers(0, 5000, len(q))
    for i, v in enumerate(q):
        t0 = time.perf_counter()
        rows = conn.execute(sql_f, ([f"u{qowners[i]}"], ["t-none"], v, k)).fetchall() if filtered else conn.execute(sql_p, (v, k)).fetchall()
        if i < timed:
            times.append(1000 * (time.perf_counter() - t0))
        ids = [r[0] for r in rows]
        out[i, :len(ids)] = ids
    return out, float(np.median(times))


def score(i: np.ndarray, i_ex: np.ndarray, gt: np.ndarray, ms: float) -> dict:
    return {
        "recall_at_10_vs_exact": float(np.mean([len(set(a) & set(b)) / 10 for a, b in zip(i, i_ex)])),
        "returned_full_k": float((i >= 0).all(1).mean()),
        "top1_is_original": float((i[gt >= 0, 0] == gt[gt >= 0]).mean()),
        "original_in_top5": float((i[gt >= 0, :5] == gt[gt >= 0, None]).any(1).mean()),
        "ms_per_query": ms,
    }


def run_size(conn, q, refs, gt, pool, n: int, hnsw_max: int, ivf_max: int) -> dict:
    base = build_base(refs, pool, n)
    owners = np.random.default_rng(0).integers(0, 5000, len(base))
    _, i_ex = faiss.knn(q, base, 10, metric=faiss.METRIC_INNER_PRODUCT)
    res = {"n": int(len(base)), "load_s": load_table(conn, base, owners)}
    res["exact_faiss"] = score(i_ex, i_ex, gt, ann.exact_per_query_ms(base, q))
    del base
    print(f"N={n}: loaded in {res['load_s']:.0f}s", flush=True)

    conn.execute("SET enable_seqscan = off")
    if n <= hnsw_max:
        t0 = time.time()
        conn.execute("CREATE INDEX bench_hnsw ON bench_fp USING hnsw (embedding vector_ip_ops) WITH (m = 16, ef_construction = 64)")
        build = time.time() - t0
        size = conn.execute("SELECT pg_relation_size('bench_hnsw')").fetchone()[0] / 2 ** 20
        for ef in (40, 100, 200, 400):
            conn.execute(f"SET hnsw.ef_search = {ef}")
            for filtered in (False, True):
                name = f"pgvector HNSW m=16 ef_search={ef}" + (" + exclusion filter (service query)" if filtered else "")
                i, ms = query_all(conn, q, 10, filtered)
                res[name] = {**score(i, i_ex, gt, ms), "build_s": build, "index_mb": size}
                print(f"  {name:58s} R@10 {res[name]['recall_at_10_vs_exact']:.4f} top5-orig {res[name]['original_in_top5']:.4f} "
                      f"full-k {res[name]['returned_full_k']:.3f} {ms:.2f} ms", flush=True)
        conn.execute("DROP INDEX bench_hnsw")
    if n <= ivf_max:
        lists = max(10, int(np.sqrt(n)))
        t0 = time.time()
        conn.execute(f"CREATE INDEX bench_ivf ON bench_fp USING ivfflat (embedding vector_ip_ops) WITH (lists = {lists})")
        build = time.time() - t0
        size = conn.execute("SELECT pg_relation_size('bench_ivf')").fetchone()[0] / 2 ** 20
        for probes in (1, 10, 40, 100):
            conn.execute(f"SET ivfflat.probes = {probes}")
            name = f"pgvector IVFFlat lists={lists} probes={probes}"
            i, ms = query_all(conn, q, 10, False)
            res[name] = {**score(i, i_ex, gt, ms), "build_s": build, "index_mb": size}
            print(f"  {name:58s} R@10 {res[name]['recall_at_10_vs_exact']:.4f} top5-orig {res[name]['original_in_top5']:.4f} {ms:.2f} ms", flush=True)
        conn.execute("DROP INDEX bench_ivf")
    conn.execute("RESET enable_seqscan")
    return res


def write_summary(res: dict, out: Path) -> None:
    L = ["# pgvector at scale (`23_pgvector_bench.py`, E6)", "",
         f"Postgres {res['server']}, pgvector {res['pgvector']}. Same index contents and queries as `13_ann_scale.py` "
         f"({res['n_queries']} real test queries; background = real SSCD vectors, then synthetic). Latency = one query at a "
         "time through psycopg, median of 300, includes the client round trip. The service query adds an owner/team "
         "exclusion filter; HNSW applies it after the index scan, so `returned full k` shows whether 10 rows still come back.", ""]
    for n, r in res["sizes"].items():
        L += [f"## N = {int(n):,}".replace(",", " "), "",
              "| index | recall@10 vs exact | original is top-1 | original in top-5 (candidates) | returned full k | ms/query | index, MB | build, s |",
              "|---|---|---|---|---|---|---|---|"]
        for k, v in r.items():
            if isinstance(v, dict):
                L.append(f"| {k} | {v['recall_at_10_vs_exact']:.4f} | {v['top1_is_original']:.4f} | {v['original_in_top5']:.4f} | "
                         f"{v['returned_full_k']:.3f} | {v['ms_per_query']:.2f} | {v.get('index_mb', 0):.0f} | {v.get('build_s', 0):.0f} |")
        L.append("")
    (out / "summary.md").write_text("\n".join(L), encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dsn", required=True)
    ap.add_argument("--dataset", type=Path, default=Path("data/processed/artbench_v1"))
    ap.add_argument("--sizes", type=int, nargs="+", default=[10_000, 100_000])
    ap.add_argument("--hnsw-max", type=int, default=1_000_000, help="skip the HNSW build above this size")
    ap.add_argument("--ivf-max", type=int, default=1_000_000)
    args = ap.parse_args()
    os.chdir(ROOT)
    q, refs, gt, pool, _ = ann.load_real(args.dataset)
    out = ROOT / "runs" / f"pgvector_{args.dataset.name}"
    out.mkdir(parents=True, exist_ok=True)
    path = out / "metrics.json"
    res = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"sizes": {}}
    with psycopg.connect(args.dsn, autocommit=True) as conn:
        conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        register_vector(conn)
        res.update(n_queries=int(len(q)), server=conn.execute("SHOW server_version").fetchone()[0],
                   pgvector=conn.execute("SELECT extversion FROM pg_extension WHERE extname='vector'").fetchone()[0])
        for n in args.sizes:
            res["sizes"][str(n)] = run_size(conn, q, refs, gt, pool, n, args.hnsw_max, args.ivf_max)
            path.write_text(json.dumps(res, indent=2), encoding="utf-8")
            write_summary(res, out)
        conn.execute("DROP TABLE IF EXISTS bench_fp")
    print(f"-> {out}")


if __name__ == "__main__":
    main()
