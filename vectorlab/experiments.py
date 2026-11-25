"""Run bounded, read-only comparisons on the live news cluster."""
import hashlib
import json
import math
import random
import statistics
import threading
import time
import traceback
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from .common import ROOT, Problem, check, encode, news_k, rpc, shard_for


class NewsExperiments:
    def __init__(self, coordinator):
        self.app = coordinator
        self.lock = threading.Lock()
        self.cancel = threading.Event()
        self.job = None

    def start(self, body):
        kind = body.get("kind")
        choices = body.get("clients", [1, 2, 4]) if kind == "concurrency" else [1]
        queries, repeats = body.get("queries", 6), body.get("repeats", 1)
        metric, k = body.get("metric", "l2"), news_k(body.get("k", 5))
        check(kind in ("concurrency", "shards", "ivf"), "实验类型无效")
        check(metric in ("l2", "cosine"), "距离度量无效")
        check(type(queries) is int and 1 <= queries <= 20, "查询样本数须为 1–20 的整数")
        check(type(repeats) is int and 1 <= repeats <= 3, "重复轮次须为 1–3 的整数")
        check(isinstance(choices, list) and 1 <= len(choices) <= 4 and
              all(type(value) is int and 1 <= value <= 8 for value in choices) and len(set(choices)) == len(choices),
              "请填写 1–4 个互不重复的并发数，每个数在 1–8 之间")
        check(queries >= max(choices), "查询样本数须不少于最大并发数")
        job_id = uuid.uuid4().hex
        with self.lock:
            check(not self.job or self.job["state"] != "running", "当前集群已有实验正在运行", 409)
            self.job = {"id": job_id, "state": "running", "done": 0, "total": 0}
        threading.Thread(target=self.run, args=(kind, metric, k, queries, repeats, choices), daemon=True).start()
        return {"id": job_id}

    def progress(self, ident):
        with self.lock:
            check(self.job and self.job["id"] == ident, "实验结果已被下一次运行替换", 404)
            return self.job.copy()

    def update(self, **fields):
        with self.lock:
            self.job.update(fields)

    def snapshot(self):
        status = self.app.status()
        check(all(node["ready"] for node in status["nodes"]) and not status["pending"],
              "运行实验需要集群的两个数据节点均已就绪", 503)
        records = self.app.local_view(status["revision"])
        digest = hashlib.sha256()
        for ident in sorted(records):
            row = records[ident]
            digest.update(encode([ident, row["vector"], row["metadata"]]) + b"\n")
        check(status["count"] == len(records), "协调节点快照与数据节点的记录数不一致", 409)
        return {"port": status["port"], "strategy": status["shard_strategy"], "revision": status["revision"],
                "count": len(records), "counts": [node["primary"] for node in status["nodes"]],
                "fingerprint": digest.hexdigest()}

    def stages(self, kind, snapshot, clients):
        if kind == "concurrency":
            return [(f"{n} 并发", snapshot, {"mode": "exact"}, n) for n in clients]
        if kind == "ivf":
            return [("分布式暴力检索", snapshot, {"mode": "exact"}, 1)] + [
                (f"IVF · {n} 簇", snapshot, {"mode": "ivf", "nprobe": n}, 1) for n in (1, 4, 8)
            ]
        name = "news-hash-cluster.json" if snapshot["strategy"] == "parity" else "news-cluster.json"
        port = json.loads((ROOT / name).read_text(encoding="utf-8-sig"))["coordinator"]
        try:
            peer = rpc(port, "/api/news/experiments/snapshot", timeout=15)
        except Problem as exc:
            raise Problem(503, f"分片对照需要另一套本机集群也在线（端口 {port}），并且两个数据节点已就绪") from exc
        check(peer["port"] == port and {snapshot["strategy"], peer["strategy"]} == {"parity", "hash"},
              "没有找到另一种分片策略的集群", 409)
        check(snapshot["fingerprint"] == peer["fingerprint"], "两套集群的当前快讯数据不同，无法进行同语料对照", 409)
        cluster_views = {view["strategy"]: view for view in (snapshot, peer)}
        return [(label, cluster_views[strategy], {"mode": "exact"}, 1)
                for strategy, label in (("parity", "奇偶分片"), ("hash", "BLAKE2b 哈希分片"))]

    def run(self, kind, metric, k, queries, repeats, clients):
        try:
            report = self.measure(kind, metric, k, queries, repeats, clients)
            self.update(state="done", result=report)
        except Problem as exc:
            self.update(state="error", error=str(exc))
        except Exception:
            traceback.print_exc()
            self.update(state="error", error="实验执行失败，请查看协调节点日志")

    def measure(self, kind, metric, k, queries, repeats, clients):
        deadline = time.monotonic() + 105
        snapshot = self.snapshot()
        stages = self.stages(kind, snapshot, clients)
        records = self.app.local_view(snapshot["revision"])
        eligible = sorted(ident for ident, row in records.items() if metric != "cosine" or row["norm"])
        check(len(records) > 1 and len(eligible) >= queries, "可用的查询快讯不足，请减少查询样本数")
        rng = random.Random(42)
        ids = rng.sample(eligible, queries)
        truth = {}
        for ident in ids:
            check(not self.cancel.is_set(), "集群正在停止", 503)
            hits, _ = self.app.local_search(records, records[ident]["vector"], k, metric, exclude=ident)
            truth[ident] = [row["id"] for row in hits]

        def request(view, options, ident):
            check(not self.cancel.is_set(), "集群正在停止", 503)
            remaining = deadline - time.monotonic()
            check(remaining > 0, "实验超过时间限制，请减少样本数或重复轮次", 504)
            started = time.perf_counter()
            response = rpc(view["port"], "/api/news/related", {"id": ident, "metric": metric, "k": k, **options},
                           timeout=min(20, remaining))
            elapsed_ms = (time.perf_counter() - started) * 1000
            check(response["revision"] == view["revision"] and not any(route["replica"] for route in response["routes"]),
                  "实验期间数据版本或节点发生变化，请恢复集群后重试", 409)
            actual = [row["id"] for row in response["rows"]]
            return {"id": ident, "ids": actual, "ms": elapsed_ms,
                    "recall": len(set(actual) & set(truth[ident])) / len(truth[ident]),
                    "scanned": sum(route["scanned"] for route in response["routes"])}

        total = len(stages) * queries * repeats
        self.update(total=total)
        raw = [[] for _ in stages]
        durations = [0.0] * len(stages)
        for _, view, options, _ in stages:
            request(view, options, ids[0])
        for iteration in range(1, repeats + 1):
            for index in rng.sample(range(len(stages)), len(stages)):
                _, view, options, concurrency = stages[index]

                def measured(ident):
                    try:
                        return request(view, options, ident)
                    except Problem as exc:
                        if exc.status in (409, 504) or self.cancel.is_set():
                            raise
                        return {"id": ident, "error": str(exc)}

                started = time.perf_counter()
                with ThreadPoolExecutor(max_workers=concurrency) as pool:
                    for trial in pool.map(measured, ids):
                        raw[index].append(dict(trial, repeat=iteration))
                        self.update(done=sum(map(len, raw)))
                durations[index] += time.perf_counter() - started

        rows = []
        for index, (label, view, options, concurrency) in enumerate(stages):
            trials = raw[index]
            good = [trial for trial in trials if "error" not in trial]
            times = sorted(trial["ms"] for trial in good)
            row = {"label": label, "ok": len(good), "total": len(trials), "qps": len(good) / durations[index],
                   "p50_ms": statistics.median(times) if times else None,
                   "p95_ms": times[math.ceil(len(times) * .95) - 1] if times else None,
                   "recall": statistics.mean(trial["recall"] for trial in good) if good else None,
                   "scanned": statistics.mean(trial["scanned"] for trial in good) if good else None,
                   "revision": view["revision"], "concurrency": concurrency, "mode": options["mode"]}
            if kind == "shards":
                simulated = Counter(shard_for(ident, view["strategy"]) for ident in range(2, 2 * view["count"] + 1, 2))
                row.update(counts=view["counts"], simulated=[simulated[0], simulated[1]])
            rows.append(row)
        return {"kind": kind, "metric": metric, "k": k, "queries": queries, "repeats": repeats,
                "records": len(records), "seed": 42, "expected": truth, "rows": rows, "trials": raw}
