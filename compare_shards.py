"""Compare exact search on two clusters serving the same news corpus."""
import argparse
from collections import Counter
from datetime import datetime
import json
import math
from pathlib import Path
import random
import statistics
import time

from vectorlab.common import DEFAULT_CONFIG, ROOT, Config, rpc, shard_for
from verify_news import exact_top_five


def split_counts(ids, strategy):
    counts = Counter(shard_for(ident, strategy) for ident in ids)
    return [counts[0], counts[1]]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--parity-config", default=DEFAULT_CONFIG)
    parser.add_argument("--hash-config", default=ROOT / "news-hash-cluster.json")
    parser.add_argument("--queries", type=int, default=20)
    parser.add_argument("--repeats", type=int, default=2)
    parser.add_argument("--output", type=Path, default=ROOT / "experiment-results" / "sharding-comparison.json")
    args = parser.parse_args()
    clusters = {"parity": Config(args.parity_config), "hash": Config(args.hash_config)}
    seed = (clusters["parity"].folder / "news.jsonl").read_bytes()
    if seed != (clusters["hash"].folder / "news.jsonl").read_bytes():
        parser.error("Both clusters must have identical news.jsonl files")
    rows = (json.loads(line) for line in seed.splitlines() if line.strip())
    vectors = {row["id"]: row["vector"] for row in rows}
    if not 1 <= args.queries <= len(vectors) or args.repeats < 1 or len(vectors) < 6:
        parser.error("Use positive query and repeat counts and at least six news records")

    state = {}
    for strategy, cfg in clusters.items():
        status = rpc(cfg.port, "/api/status", timeout=30)
        if status["shard_strategy"] != strategy or status["count"] != len(vectors) or status["pending"]:
            parser.error("Both clusters must be online on the expected strategy with the full corpus loaded")
        if not all(node["ready"] for node in status["nodes"]):
            parser.error("All data nodes must be ready")
        state[strategy] = status

    rng = random.Random(42)
    queries = rng.sample(sorted(vectors), args.queries)
    expected = {ident: exact_top_five(vectors, ident) for ident in queries}
    trials = {strategy: [] for strategy in clusters}

    def run(strategy, ident):
        started = time.perf_counter()
        result = rpc(clusters[strategy].port, "/api/news/related", {"id": ident}, timeout=30)
        latency = (time.perf_counter() - started) * 1000
        ids = [row["id"] for row in result["rows"]]
        if result["revision"] != state[strategy]["revision"] or ids != expected[ident]:
            raise SystemExit(f"{strategy}: snapshot or top five mismatch for {ident}")
        scans = [route["scanned"] for route in result["routes"]]
        primary_counts = [node["primary"] for node in state[strategy]["nodes"]]
        if any(route["replica"] for route in result["routes"]) or scans != primary_counts:
            raise SystemExit(f"{strategy}: expected both primary shards to scan the full corpus")
        return {"id": ident, "ids": ids, "scanned": scans, "ms": latency}

    for strategy in clusters:
        run(strategy, queries[0])
    for repeat in range(1, args.repeats + 1):
        for ident in queries:
            for strategy in rng.sample(list(clusters), len(clusters)):
                trials[strategy].append(dict(run(strategy, ident), repeat=repeat))

    summary = {}
    for strategy in clusters:
        times = sorted(row["ms"] for row in trials[strategy])
        summary[strategy] = {
            "primary_records": [node["primary"] for node in state[strategy]["nodes"]],
            "even_id_simulation": split_counts(range(2, 2 * len(vectors) + 1, 2), strategy),
            "recall_at_5": 1.0,
            "p50_ms": statistics.median(times),
            "p95_ms": times[math.ceil(len(times) * 0.95) - 1],
        }
        print(strategy, summary[strategy])
    report = {"date": datetime.now().astimezone().isoformat(), "nodes": state, "query_count": len(queries),
              "repeats": args.repeats, "seed": 42, "expected": expected, "summary": summary, "trials": trials}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
