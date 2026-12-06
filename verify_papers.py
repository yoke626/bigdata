"""用固定语料评估论文检索，并实际验证三进程集群的故障恢复。"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
import platform
import subprocess
import sys
import time

import numpy as np

from vectorlab.common import ROOT, Config, Problem, rpc
from vectorlab.paper_vectors import PaperEncoder


def ids(response):
    return [row["id"] for row in response["rows"]]


def oracle(rows, matrix, query, filters):
    """在同一批数据上做一次独立全量扫描，得到用于校验的前五名。"""
    indices = np.asarray([i for i, row in enumerate(rows)
                          if all(row.get(key) == value for key, value in filters.items())], dtype=int)
    unit = matrix[indices].astype(np.float64)
    q = np.asarray(query, dtype=np.float64)
    cos = (unit @ q) / (np.linalg.norm(unit, axis=1) * np.linalg.norm(q))
    candidates = np.asarray([rows[i]["id"] for i in indices])
    order = np.lexsort((candidates, -cos))[:5]
    return [rows[i]["id"] for i in indices[order]]


def normal_rounds(request, encoded, options, label, repeats, clients, revision):
    def ask(item):
        params, truth, number = item
        t0 = time.perf_counter()
        resp = request("/api/search", {**params, **options})
        ms = (time.perf_counter() - t0) * 1000
        if resp["revision"] != revision or any(route["replica"] for route in resp["routes"]):
            raise RuntimeError("测量期间数据版本或分片路由发生变化，请重新运行。")
        found = ids(resp)
        return {
            "query_id": number, "expected_ids": truth, "actual_ids": found, "elapsed_ms": ms,
            "server_ms": resp["elapsed_ms"], "search_routes": resp["routes"],
            "scanned": sum(route["scanned"] for route in resp["routes"]),
            "recall": len(set(found).intersection(truth)) / len(truth),
            "ordered_match": found == truth,
        }

    timings, raw = [], []
    with ThreadPoolExecutor(max_workers=clients) as pool:
        for _ in range(repeats):
            t0 = time.perf_counter()
            raw.extend(pool.map(ask, encoded))
            timings.append(time.perf_counter() - t0)
    delays = [r["elapsed_ms"] for r in raw]
    if options.get("mode") == "exact" and not all(result["ordered_match"] for result in raw):
        raise AssertionError("Distributed exact diverged from an independent full-corpus scan")
    return {
        "label": label, "mode": options["mode"], "nprobe": options.get("nprobe"), "clients": clients,
        "qps": len(raw) / sum(timings), "p50_ms": float(np.quantile(delays, .50)),
        "p95_ms": float(np.quantile(delays, .95)), "mean_scanned": float(np.mean([r["scanned"] for r in raw])),
        "recall": float(np.mean([r["recall"] for r in raw])), "round_wall_seconds": timings,
        "underfilled": sum(len(r["actual_ids"]) < len(r["expected_ids"]) for r in raw),
        "samples": raw,
    }


def wait_for(request, predicate, duration=12):
    end = time.monotonic() + duration
    while time.monotonic() < end:
        try:
            state = request("/api/status")
            if predicate(state):
                return state
        except Problem:
            pass
        time.sleep(0.15)
    raise RuntimeError("Cluster state did not become ready")


def failover(cfg, request, entry):
    state = request("/api/status")
    before = request("/api/search", entry)
    revision = before["revision"]
    manage = [sys.executable, str(ROOT / "manage.py"), "--config", str(cfg.path)]
    try:
        request("/api/nodes/1/stop", {})
        down = wait_for(request, lambda s: not s["nodes"][0]["online"])
        during = request("/api/search", entry)
        assert ids(before) == ids(during) and during["revision"] == revision
        assert any(route["replica"] and route["shard"] == 0 and route["node"] == 2
                   for route in during["routes"])
        try:
            request("/api/records", {"id": 10001, "vector": entry["vector"], "metadata": {"title": "test"}})
        except Problem as exc:
            assert exc.status == 503
            blocked = {"status": exc.status, "error": str(exc)}
        else:
            raise AssertionError("A node outage unexpectedly accepted a write")
    finally:
        request("/api/nodes/1/start", {})
    up = wait_for(request, lambda s: all(node["ready"] for node in s["nodes"]))
    after = request("/api/search", entry)
    assert up["nodes"][0]["pid"] != state["nodes"][0]["pid"]
    assert ids(after) == ids(before) and not any(route["replica"] for route in after["routes"])
    subprocess.run(manage + ["stop", "coordinator"], check=True, capture_output=True)
    subprocess.run(manage + ["start", "coordinator"], check=True, capture_output=True)
    restarted = wait_for(request, lambda s: s["count"] == state["count"] and s["revision"] == revision)
    recovered = request("/api/search", entry)
    assert ids(recovered) == ids(before)
    return {
        "before": state, "node_down": down, "node_recovered": up, "coordinator_restarted": restarted,
        "before_routes": before["routes"], "failover_routes": during["routes"], "recovered_routes": after["routes"],
        "returned_ids": ids(before), "blocked_write": blocked,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / "paper-cluster.json")
    parser.add_argument("--queries", type=Path, default=ROOT / "data" / "queries.json")
    parser.add_argument("--output", type=Path, default=ROOT / "results" / "verification.json")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--performance-only", action="store_true", help="仅读取并测试检索性能，不停止或重启服务")
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("repeats should be positive")
    cfg = Config(args.config)
    query_set = json.loads(args.queries.read_text(encoding="utf-8"))
    folders = (cfg.paper_data, *cfg.paper_supplements)
    book = [json.loads(line) for folder in folders
            for line in (folder / "papers.jsonl").read_text(encoding="utf-8").splitlines()]
    index = {row["id"]: row for row in book}
    matrix = np.concatenate([np.load(folder / "vectors.npy", allow_pickle=False) for folder in folders])
    text = [entry["query"] for entry in query_set]

    def request(path, body=None):
        return rpc(cfg.port, path, body, timeout=20)

    status = wait_for(request, lambda data: data["count"] == len(book) and all(n["ready"] for n in data["nodes"])
                      and (data.get("warmup") or {}).get("state") not in ("waiting", "model", "index"), duration=120)
    vecs = PaperEncoder(cfg.paper_model).encode(text, query=True).tolist()
    raw = []
    for fixture, vec in zip(query_set, vecs):
        filters = fixture["filters"]
        expected = oracle(book, matrix, vec, filters)
        if len(expected) != 5:
            raise ValueError(f"Test query {fixture['id']} has fewer than five eligible papers")
        raw.append(({"vector": vec, "k": 5, "filters": filters, "metric": "cosine"}, expected, fixture["id"]))

    revision = status["revision"]
    paths = [("分布式精确", {"mode": "exact"})] + [
        (f"IVF · {probe}", {"mode": "ivf", "nprobe": probe}) for probe in (1, 4, 8, 16, 32)
    ]
    for _, opt in paths:
        for params, _, _ in raw:
            request("/api/search", {**params, **opt})
    search = []
    for name, params in paths:
        print(f"Measuring {name}...", flush=True)
        search.append(normal_rounds(request, raw, params, name, args.repeats, 1, revision))

    concurrency = []
    for clients in (1, 2, 4):
        print(f"Measuring {clients} client(s)...", flush=True)
        concurrency.append(normal_rounds(request, raw, {"mode": "exact"}, f"{clients} clients",
                                         args.repeats, clients, revision))

    report = {
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "environment": {"os": platform.platform(), "machine": platform.machine(), "python": platform.python_version()},
        "corpus_size": status["count"], "revision": revision, "shard_strategy": cfg.shard_strategy,
        "shards": [node["primary"] for node in status["nodes"]],
        "corpus_encoding": json.loads((cfg.paper_data / "encoding.json").read_text(encoding="utf-8")),
        "supplement_encodings": [json.loads((folder / "encoding.json").read_text(encoding="utf-8"))
                                 for folder in cfg.paper_supplements],
        "resource_limits": status.get("resources", {}),
        "query_count": len(raw), "repeats": args.repeats, "k": 5, "metric": "cosine",
        "method": ("向量提前编码。各检索模式预热后测量。延迟为 Python HTTP 客户端往返时长，"
                   "包含候选过滤、分片 RPC、合并和序列化。吞吐量为成功查询次数除以各轮总用时。"
                   "每条查询使用相同筛选条件，以独立 NumPy 全量余弦扫描为准。"),
        "retrieval": search, "concurrency": concurrency,
    }
    if not args.performance_only:
        print("Verifying text results and filter ingress...", flush=True)
        text_checks = []
        for fixture, (_, expected, _) in zip(query_set, raw):
            response = request("/api/papers/search", {"query": fixture["query"], "verify": True,
                                                      "filters": fixture["filters"]})
            # 批量编码和逐条编码可能有微小舍入差异。接口内的校验共用同一个向量和版本。
            assert response["verification"]["ordered_match"]
            assert all(all(r["metadata"].get(key) == value for key, value in fixture["filters"].items())
                       for r in response["rows"])
            text_checks.append({
                **fixture, "ordered_match": response["verification"]["ordered_match"],
                "oracle_ids_from_preencoded_batch": expected, "actual_ids": ids(response),
                "results": [{"id": ident, "title": index[ident]["title"], "url": index[ident]["url"]}
                            for ident in ids(response)],
                "encoding_ms": response["encoding_ms"], "search_ms": response["search_ms"],
            })
        print("Verifying node failure and restart...", flush=True)
        fault = failover(cfg, request, {**raw[0][0], "mode": "exact"})
        zero = request("/api/papers/search", {"query": text[0], "mode": "ivf", "nprobe": 4,
                                              "filters": {"year": 1900}, "verify": True})
        assert not zero["rows"] and zero["verification"]["recall"] is None
        report.update(text_checks=text_checks, failover=fault)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Saved {args.output}", flush=True)


if __name__ == "__main__":
    main()
