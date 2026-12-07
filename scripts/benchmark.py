"""用独立的全量检索作为基准，测量系统查询的端到端性能。"""

import argparse
import json
import math
import platform
import random
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from vectorlab.common import DEFAULT_CONFIG, Config, Problem, ROOT, rpc


def latency_percentiles(values):
    """三套新闻实验共用口径。P95 是升序样本中第 ceil(0.95 × N) 个。"""
    ordered = sorted(values)
    return {
        "p50_ms": statistics.median(ordered) if ordered else None,
        "p95_ms": ordered[math.ceil(len(ordered) * 0.95) - 1] if ordered else None,
    }


def run():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    parser.add_argument("--queries", type=int, default=30)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--k", type=int, default=5)
    parser.add_argument("--clients", nargs="+", type=int, default=[1, 4, 8])
    parser.add_argument("--output", type=Path, default=ROOT / "experiment-results")
    args = parser.parse_args()
    if min(args.queries, args.repeats, args.k, *args.clients) < 1 or args.k > 1000:
        parser.error("queries, repeats, K and client counts must be positive; K <= 1000")
    cfg = Config(args.config)
    snapshot = rpc(cfg.port, "/api/records", timeout=30)
    rows = snapshot["rows"]
    if len(rows) < args.k:
        parser.error("The dataset must contain at least K records")
    rng = random.Random(2026)
    queries = [[rng.random() for _ in range(cfg.dim)] for _ in range(args.queries)]
    # 客户端对所有向量逐一计算距离，独立得出用于校验的排名。
    truth = [
        [
            r["id"]
            for r in sorted(rows, key=lambda r: (math.dist(q, r["vector"]), r["id"]))[: args.k]
        ]
        for q in queries
    ]

    def query(i):
        started = time.perf_counter()
        try:
            result = rpc(cfg.port, "/api/search", {"vector": queries[i], "k": args.k}, timeout=20)
            if result["revision"] != snapshot["revision"]:
                raise Problem(409, "数据在压测中发生变化")
            ids = [r["id"] for r in result["rows"]]
            row = {"ids": ids, "recall": len(set(ids) & set(truth[i])) / args.k}
        except Problem as exc:
            row = {"error": str(exc)}
        row.update(query=i, ms=(time.perf_counter() - started) * 1000)
        return row

    report = {
        "started": datetime.now().astimezone().isoformat(),
        "platform": platform.platform(),
        "python": platform.python_version(),
        "dimension": cfg.dim,
        "records": len(rows),
        "k": args.k,
        "revision": snapshot["revision"],
        "nodes": rpc(cfg.port, "/api/status")["nodes"],
        "query_seed": 2026,
        "queries": queries,
        "expected": truth,
        "runs": [],
    }
    print("clients  run  Recall@K   P50(ms)   P95(ms)   QPS   errors")
    for clients in args.clients:
        for rep in range(1, args.repeats + 1):
            start = time.perf_counter()
            with ThreadPoolExecutor(max_workers=clients) as pool:
                raw = list(pool.map(query, range(len(queries))))
            elapsed = time.perf_counter() - start
            good = [r for r in raw if "error" not in r]
            summary = {
                "clients": clients,
                "repeat": rep,
                "errors": len(raw) - len(good),
                "recall": statistics.mean(r["recall"] for r in good) if good else None,
                **latency_percentiles(r["ms"] for r in good),
                "qps": len(good) / elapsed,
                "elapsed_seconds": elapsed,
            }
            report["runs"].append(dict(summary, raw=raw))
            print(
                clients,
                rep,
                *[
                    round(summary[k], 3) if summary[k] is not None else "-"
                    for k in ("recall", "p50_ms", "p95_ms", "qps", "errors")
                ],
                sep="     ",
            )
    args.output.mkdir(parents=True, exist_ok=True)
    path = args.output / ("benchmark-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".json")
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(path)


if __name__ == "__main__":
    run()
