"""协调节点接收客户端请求，把查询和写入转发给两个数据节点。"""
import hashlib
import json
import logging
import math
import mimetypes
import re
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from .common import ROOT, Problem, check, database, encode, news_k, rpc, shard_for, valid_id, validate_vector
from .experiments import NewsExperiments
from .ivf import DEFAULT_PROBES, MAX_CLUSTERS
from .news_vectors import NewsEncoder
from .papers import (ASSET_NAME, PaperSearch, collection_of, matches_filters, paper_filters,
                     seed_figures, seed_paper_supplements, seed_papers)
from .ranking import top_k, top_k_matrix, unit_vector
from .system_checks import SystemChecks

LOG = logging.getLogger(__name__)

PAPER_FILES = {
    "/": "papers.html", "/papers.js": "papers.js", "/papers.css": "papers.css",
    "/operations": "operations.html", "/operations.js": "operations.js", "/operations.css": "operations.css",
    "/topology.js": "topology.js",
    "/vendor/three/three.module.min.js": "vendor/three/three.module.min.js",
    "/vendor/three/three.core.min.js": "vendor/three/three.core.min.js",
}
NEWS_FILES = {
    "/": "news.html",
    "/news.js": "news.js",
    "/news.css": "news.css",
    "/acceptance.js": "acceptance.js",
    "/acceptance-results.json": "acceptance-results.json",
    "/live-experiments.js": "live-experiments.js",
    "/favicon.svg": "favicon.svg",
}


class Coordinator:
    """等两个节点都保存了写入，才把相应版本开放给查询。"""

    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.encoder_lock = threading.Lock()
        self.encoder = None
        self.local_lock = threading.Lock()
        self.local_cache = (-1, {})
        self.experiments = NewsExperiments(self) if cfg.news else None
        self.papers = PaperSearch(self) if cfg.papers else None
        self.system_checks = SystemChecks(cfg.folder) if self.papers else None
        self.warmup = {"state": "waiting"} if self.papers else None
        self.pool = ThreadPoolExecutor(max_workers=16)
        self.path = cfg.folder / "coordinator.db"
        with database(self.path) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(
                "CREATE TABLE IF NOT EXISTS journal (rev INTEGER PRIMARY KEY, rows TEXT, "
                "request_id TEXT UNIQUE, digest TEXT, committed INTEGER)"
            )
            if cfg.news and not db.execute("SELECT 1 FROM journal LIMIT 1").fetchone():
                from itertools import islice
                with (cfg.folder / "news.jsonl").open(encoding="utf-8") as corpus:
                    while batch := list(islice(corpus, 200)):
                        # 新闻语料准备程序已把每条记录写成一行 JSON。
                        rows = "[" + ",".join(line.strip() for line in batch) + "]"
                        db.execute("INSERT INTO journal(rows,digest,committed) VALUES (?,'',0)", (rows,))
            if cfg.papers:
                # 首次启动导入论文。图表可能后续加入，导入函数会判断清单是否已处理。
                if not db.execute("SELECT 1 FROM journal LIMIT 1").fetchone():
                    seed_papers(db, cfg)
                seed_figures(db, cfg)
                seed_paper_supplements(db, cfg)
        self.stopping = threading.Event()
        self.worker = threading.Thread(target=self.maintenance, daemon=True)
        self.worker.start()

    def close(self):
        if self.experiments:
            self.experiments.cancel.set()
        self.stopping.set()
        self.worker.join()
        self.pool.shutdown()

    def call(self, n, path, body=None):
        timeout = self.cfg.search_timeout if path in ("/search", "/measure-probes") else self.cfg.timeout
        return rpc(self.cfg.nodes[n], path, body, token=self.cfg.token, timeout=timeout)

    def head(self):
        """返回最新的已提交版本号。每次查询只取一次这个值。"""
        with database(self.path) as db:
            return db.execute(
                "SELECT COALESCE(MAX(rev),0) FROM journal WHERE committed=1"
            ).fetchone()[0]

    def synchronize(self):
        """按版本补给节点漏掉的写入。调用方已持有写锁。"""
        for n in range(2):
            progress = self.call(n, "/health")["applied"]
            with database(self.path) as db:
                for rev, rows in db.execute(
                    "SELECT rev, rows FROM journal WHERE rev>? ORDER BY rev", (progress,)
                ):
                    self.call(n, "/apply", {"rev": rev, "rows": json.loads(rows)})
        # 两个数据节点都成功接收后，才把待处理版本设为可读。
        with database(self.path) as db:
            db.execute("UPDATE journal SET committed=1 WHERE committed=0")

    def maintenance(self):
        while not self.stopping.is_set():
            try:
                with self.lock:
                    self.synchronize()
            except Problem:
                if self.warmup and self.warmup["state"] == "waiting":
                    self.warmup = {"state": "deferred"}
            else:
                if (self.warmup and self.warmup["state"] in ("waiting", "deferred")
                        and not self.stopping.is_set()):
                    try:
                        self.warm_paper_search()
                    except Exception:
                        self.warmup = {"state": "incomplete"}
                        LOG.exception("paper search warmup failed")
            self.stopping.wait(1.5)

    def warm_paper_search(self):
        """同步完成后预热文本模型、核验快照和两个分片的检索缓存。"""
        revision = self.head()
        if not revision:
            return
        started = time.perf_counter()
        self.warmup = {"state": "model", "revision": revision}
        try:
            vector = self.papers.encode("vector retrieval from paper titles and abstracts")
            if self.stopping.is_set():
                return
            self.warmup = {"state": "index", "revision": revision}
            rows = self.local_view(revision)
            collections = {collection_of(row) for row in rows.values()}
            options = {"mode": "ivf", "metric": "cosine", "nprobe": 1}
            for collection in sorted(collections):
                if self.stopping.is_set():
                    return
                self.search(vector, 1, revision, options, collection=collection)
        except Problem as exc:
            self.warmup = {"state": "incomplete", "revision": revision}
            LOG.warning("paper search warmup rev=%s: %s", revision, exc)
        else:
            self.warmup = {"state": "ready", "revision": revision,
                           "elapsed_ms": round((time.perf_counter() - started) * 1000)}

    def read_shard(self, shard, path, payload):
        """优先访问该分片的主节点。主节点暂不可用时，试另一个节点的副本。"""
        for n in (shard, 1 - shard):
            try:
                result = self.call(n, path, {**payload, "shard": shard})
                return result, {"shard": shard, "node": n + 1, "replica": n != shard}
            except Problem as exc:
                if exc.status != 503:
                    raise
                if path == "/search":
                    LOG.warning("search mode=%s nprobe=%s revision=%s shard=%s node=%s failed: %s",
                                payload.get("mode"), payload.get("nprobe"), payload.get("rev"), shard, n + 1, exc)
        raise Problem(503, f"分片 {shard} 的主副本均未能响应，请查看节点状态后重试")

    def read_record(self, ident, revision):
        """先用 ID 定位分片，再读取该版本中的一条记录。"""
        shard = shard_for(ident, self.cfg.shard_strategy)
        result, _ = self.read_shard(shard, "/get", {"id": ident, "rev": revision})
        rows = result["rows"]
        return rows[0] if rows else None

    def collect(self, path, payload):
        """同时查询两个分片，收集它们的结果和实际服务节点。"""
        futures = [self.pool.submit(self.read_shard, shard, path, payload) for shard in range(2)]
        rows, routes = [], []
        for future in futures:
            result, route = future.result()
            shard_rows = result["rows"]
            if path == "/search":
                # 将实际读取来源附在局部候选上，供全局合并后的每条结果展示。
                source = route.copy()
                rows.extend({**row, "source": source} for row in shard_rows)
                route.update(result["search"], candidates=len(shard_rows))
            else:
                rows.extend(shard_rows)
            routes.append(route)
        return rows, routes

    @staticmethod
    def search_options(body):
        mode = body.get("mode", "exact")
        check(mode in ("exact", "single", "ivf"), "检索模式须为 exact、single 或 ivf")
        metric = body.get("metric", "l2")
        check(metric in ("l2", "cosine"), "距离度量须为 l2 或 cosine")
        if mode != "ivf":
            return {"mode": mode, "metric": metric}
        probes = body.get("nprobe", DEFAULT_PROBES)
        check(type(probes) is int and 1 <= probes <= MAX_CLUSTERS,
              f"探测簇数须为 1–{MAX_CLUSTERS} 的整数")
        return {"mode": mode, "metric": metric, "nprobe": probes}

    def search(self, vector, k, revision, options, filters=None, *, collection=None):
        """单机模式扫描完整快照，分布式模式合并各分片的候选结果。"""
        filters = filters or {}
        if options["mode"] == "single":
            return self.local_search(self.local_view(revision), vector, k, options["metric"],
                                     filters=filters, collection=collection)
        if options["metric"] == "cosine":
            check(any(vector), "余弦距离的查询向量不能全为零")
        rows, routes = self.collect("/search", {"vector": vector, "k": k, "rev": revision,
                                                "filters": filters, "collection": collection, **options})
        # 距离一样时按 ID 排序，保证各分片结果的合并顺序稳定。
        rows.sort(key=lambda row: (row["distance"], row["id"]))
        return rows, routes

    def local_view(self, revision):
        """重放已提交的日志，得到该版本下能读到的全部记录。"""
        with self.local_lock:
            newest, cached = self.local_cache
            if revision == newest:
                return cached
            rows = {}
            with database(self.path) as db:
                for (changes,) in db.execute("SELECT rows FROM journal WHERE committed=1 AND rev<=? ORDER BY rev",
                                             (revision,)):
                    for row in json.loads(changes):
                        if "vector" in row:
                            rows[row["id"]] = row
                        else:  # 日志中只含 ID 的写入代表删除。
                            rows.pop(row["id"], None)
            if not self.papers:
                for row in rows.values():
                    row["norm"] = math.hypot(*row["vector"])
            if revision > newest:
                self.local_cache = (revision, rows)
            return rows

    @staticmethod
    def local_search(records, vector, k, metric, exclude=None, filters=None, collection=None):
        if metric == "cosine":
            check(any(vector), "余弦距离的查询向量不能全为零")
        unit = unit_vector(vector) if metric == "cosine" else None
        cohort = [row for ident, row in records.items() if ident != exclude
                  and (collection is None or collection_of(row) == collection)]
        candidates = [row for row in cohort if matches_filters(row, filters)] if filters else cohort
        rank = top_k if collection is None else top_k_matrix
        hits = rank(candidates, vector, k, unit)
        return hits, [{"local": True, "scanned": len(candidates), "total": len(cohort),
                       "candidates": len(hits)}]

    def related_at(self, ident, revision, options, k):
        started = time.perf_counter()
        if options["mode"] == "single":
            records = self.local_view(revision)
            original = records.get(ident)
            check(original is not None, "快讯不存在", 404)
            hits, routes = self.local_search(records, original["vector"], k, options["metric"], exclude=ident)
        else:
            original = self.read_record(ident, revision)
            check(original is not None, "快讯不存在", 404)
            rows, routes = self.search(original["vector"], k + 1, revision, options)
            hits = [row for row in rows if row["id"] != ident][:k]
        original_terms = set(self.news_terms(original))
        for row in hits:
            row.pop("vector")
            row["shared"] = [term for term in self.news_terms(row) if term in original_terms][:4]
        elapsed = round((time.perf_counter() - started) * 1000, 1)
        return {"rows": hits, "routes": routes, "revision": revision, "elapsed_ms": elapsed, "k": k, **options}

    def news_search(self, ident, options, verify, k):
        revision = self.head()
        if not verify:
            return self.related_at(ident, revision, options, k)
        baseline = self.related_at(ident, revision, {"mode": "single", "metric": options["metric"]}, k)
        distributed_options = {**options, "mode": "exact"} if options["mode"] == "single" else options
        comparison = self.related_at(ident, revision, distributed_options, k)
        expected = [row["id"] for row in baseline["rows"]]
        actual = [row["id"] for row in comparison["rows"]]
        return {"actual": actual, "expected": expected, "ident": ident,
                "rows_scanned": baseline["routes"][0]["scanned"],
                "recall": len(set(actual) & set(expected)) / len(expected) if expected else None,
                "same_order": actual == expected, "elapsed_ms": comparison["elapsed_ms"],
                "baseline_ms": baseline["elapsed_ms"], "routes": comparison["routes"],
                "revision": revision, "k": k, **distributed_options}

    @staticmethod
    def news_terms(row):
        terms = row["metadata"].get("terms")
        return [term for term in terms if isinstance(term, str)] if isinstance(terms, list) else []

    @staticmethod
    def timeout_demo():
        limit = 0.25
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            started = time.perf_counter()
            try:
                rpc(listener.getsockname()[1], "/health", timeout=limit)
            except Problem as error:
                elapsed = round((time.perf_counter() - started) * 1000, 1)
                return {"status": error.status, "elapsed_ms": elapsed, "timeout_ms": int(limit * 1000)}
        raise Problem(500, "超时校验未触发")

    def news_record(self, body):
        text = body.get("text")
        source = body.get("source", "")
        date = body.get("date")
        check(isinstance(text, str) and 4 <= len(text.strip()) <= 4000, "正文须为 4–4,000 个字符")
        check(isinstance(source, str) and len(source.strip()) <= 100, "来源须为不超过 100 个字符的文字")
        check(isinstance(date, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?", date),
              "请选择有效的发布时间")
        try:
            published = datetime.fromisoformat(date).isoformat(sep=" ", timespec="seconds")
        except ValueError as exc:
            raise Problem(400, "请选择有效的发布时间") from exc

        with self.encoder_lock:
            if self.encoder is None:
                try:
                    self.encoder = NewsEncoder(self.cfg.folder, self.cfg.dim)
                except (OSError, KeyError, ValueError, ImportError) as exc:
                    raise Problem(503, "当前语料的正文编码器不可用，请按 README 准备编码器") from exc
            vector, terms = self.encoder.encode(text.strip())
        check(any(vector), "正文中可识别的词太少，请补充更具体的中文快讯内容")
        return {"vector": vector, "metadata": {"text": text.strip(), "source": source.strip() or "手动录入",
                                               "date": published, "terms": terms}}

    def mutate(self, method, record_id, body, key, *, auto_id=False, merge_metadata=False, fingerprint=None):
        """校验一次新增、修改或删除，再把它写入版本日志并同步。"""
        ident = None if auto_id else valid_id(record_id)
        row = {"id": ident}
        if method != "DELETE":
            row["vector"] = validate_vector(body.get("vector"), self.cfg.dim)
            row["metadata"] = body.get("metadata", {})
            check(
                isinstance(row["metadata"], dict) and len(encode(row["metadata"])) <= 16384,
                "元数据须为不超过 16 KB 的 JSON 对象",
            )
            check(not self.papers or collection_of(row) == "paper", "当前接口仅接受论文记录")
        # 文本录入以用户实际提交的字段为准，避免推理产生的浮点差异影响重试。
        content = [method, row] if fingerprint is None else [method, "paper_text", ident, fingerprint]
        canonical = json.dumps(content, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(canonical.encode()).hexdigest()
        check(key is None or 1 <= len(key) <= 128, "请求标识长度须为 1–128")
        with self.lock:
            # 同一请求标识和内容代表重试，返回原来的写入结果。
            if key:
                with database(self.path) as db:
                    previous = db.execute(
                        "SELECT rev,digest,committed,rows FROM journal WHERE request_id=?", (key,)
                    ).fetchone()
                if previous:
                    check(previous[1] == digest, "请求标识已用于其他操作", 409)
                    if not previous[2]:
                        self.synchronize()
                    return {"id": json.loads(previous[3])[0]["id"], "revision": previous[0]}
            self.synchronize()
            head = self.head()
            if auto_id:
                ident = valid_id(time.time_ns() // 1000)
            for offset in range(32 if auto_id else 1):
                candidate = valid_id(ident + offset)
                previous_row = self.read_record(candidate, head)
                if previous_row is None:
                    ident = candidate
                    break
            if method == "POST":
                check(previous_row is None, "该 ID 已存在", 409)
            else:
                check(previous_row is not None and (not self.papers or collection_of(previous_row) == "paper"),
                      "记录不存在", 404)
            row["id"] = ident
            if merge_metadata:
                row["metadata"] = {**previous_row["metadata"], **row["metadata"]}
                check(len(encode(row["metadata"])) <= 16384, "元数据须为不超过 16 KB 的 JSON 对象")
            rev = head + 1
            with database(self.path) as db:
                db.execute(
                    "INSERT INTO journal VALUES (?,?,?,?,0)",
                    (rev, encode([row]).decode(), key, digest),
                )
            try:
                self.synchronize()
            except Problem as exc:
                raise Problem(503, "写入已登记，等待副本恢复后提交；请用同一请求标识重试") from exc
            return {"id": ident, "revision": rev}

    def status(self):
        head = self.head()

        def inspect(n):
            state = {"node": n + 1, "port": self.cfg.nodes[n], "shard": n}
            try:
                health = self.call(n, "/health")
                applied = health["applied"]
                state.update(online=True, applied=applied, ready=applied >= head, pid=health["pid"],
                             resources=health.get("resources", {}))
                if state["ready"]:
                    for key, shard in (("primary", n), ("replica", 1 - n)):
                        counts = self.call(n, "/counts", {"shard": shard, "rev": head,
                                                        "count_collections": self.cfg.papers})
                        state[key] = counts["count"]
                        if self.cfg.papers:
                            state["figure_" + key] = counts["figures"]
                            state[key] -= counts["figures"]
            except Problem:
                state.update(online=False, ready=False)
            return state

        nodes = list(self.pool.map(inspect, range(2)))
        ready = [n for n in nodes if n["ready"]]
        with database(self.path) as db:
            pending = db.execute("SELECT COUNT(*) FROM journal WHERE committed=0").fetchone()[0]
        result = {
            "nodes": nodes,
            "dimension": self.cfg.dim,
            "shard_strategy": self.cfg.shard_strategy,
            "revision": head,
            "pending": pending,
            "port": self.cfg.port,
            "resources": getattr(self.cfg, "resources", {}),
            "count": ready[0]["primary"] + ready[0]["replica"] if ready else None,
        }
        if self.cfg.papers:
            result["figure_count"] = ready[0]["figure_primary"] + ready[0]["figure_replica"] if ready else None
            result["warmup"] = self.warmup
        return result

    def control(self, number, action):
        n = number - 1
        with self.lock:
            if action == "stop":
                try:
                    self.call(n, "/_stop", {})
                except Problem as exc:
                    # 连接先断开时，前端会继续轮询节点状态。
                    if exc.status != 503:
                        raise
            else:
                try:
                    self.call(n, "/health")
                except Problem:
                    child = self.cfg.launch(f"node{number}")
                    for _ in range(35):
                        time.sleep(0.1)
                        try:
                            self.call(n, "/health")
                            break
                        except Problem:
                            if child.poll() is not None:
                                break
                    self.call(n, "/health")
                try:
                    self.synchronize()
                except Problem:
                    pass
        return {"action": action, "node": number}

    def handle(self, method, path, body, headers):
        """根据请求的方法和路径选择要执行的操作。"""
        assets = PAPER_FILES if self.papers else NEWS_FILES
        if self.papers:
            if path == "/api/system-checks":
                if method == "POST":
                    return self.system_checks.start()
                if method == "GET":
                    return self.system_checks.status()
            if (method, path) == ("POST", "/api/papers/translate"):
                return self.papers.translation.handle(body)
            if (method, path) == ("POST", "/api/papers/records"):
                record = self.papers.paper_record(body, new=True)
                return self.mutate(method, None, record, headers.get("Idempotency-Key"),
                                   auto_id=True, fingerprint=record["metadata"])
            edit_paper = re.fullmatch(r"/api/papers/records/([0-9]+)", path)
            if method == "PUT" and edit_paper:
                ident = valid_id(int(edit_paper[1]))
                record = self.papers.paper_record(body)
                return self.mutate(method, ident, record, headers.get("Idempotency-Key"),
                                   merge_metadata=True, fingerprint=record["metadata"])
            # 论文和图表使用同一套查询代码，集合参数决定在哪个索引里搜。
            for resource, collection in (("papers", "paper"), ("figures", "figure")):
                if (method, path) == ("GET", f"/api/{resource}/catalog"):
                    return self.papers.catalog(collection)
                if (method, path) == ("POST", f"/api/{resource}/search"):
                    return self.papers.search(body, collection)
                if (method, path) == ("POST", f"/api/{resource}/compare-probes"):
                    return self.papers.compare_probes(body, collection)
            if method == "GET" and path.startswith("/figures/"):
                name = path.removeprefix("/figures/")
                check(ASSET_NAME.fullmatch(name), "图表资源不存在", 404)
                image = self.cfg.paper_data / "figures" / name
                check(image.is_file(), "图表资源不存在", 404)
                return "image/png", image.read_bytes()
            if (method, path) == ("GET", "/api/papers/benchmark"):
                results = ROOT / "results" / "verification.json"
                check(results.is_file(), "请先运行论文数据集验收", 404)
                return "application/json; charset=utf-8", results.read_bytes()
        if self.cfg.news:
            if (method, path) == ("POST", "/api/news/feed"):
                before = valid_id(body.get("before", 9007199254740991))
                rows, _ = self.collect("/feed", {"rev": self.head(), "before": before, "limit": 21})
                rows.sort(key=lambda row: row["id"], reverse=True)
                return {"rows": rows[:20], "more": len(rows) > 20}
            if method == "POST" and path in ("/api/news/related", "/api/news/verify"):
                return self.news_search(valid_id(body.get("id")), self.search_options(body),
                                        path.endswith("/verify"), news_k(body.get("k", 5)))
            if (method, path) == ("POST", "/api/news/experiments"):
                return self.experiments.start(body)
            if (method, path) == ("GET", "/api/news/experiments/snapshot"):
                return self.experiments.snapshot()
            task = re.fullmatch(r"/api/news/experiments/([a-f0-9]{32})", path)
            if method == "GET" and task:
                return self.experiments.progress(task[1])
            if (method, path) == ("POST", "/api/news/records"):
                return self.mutate(method, None, self.news_record(body), headers.get("Idempotency-Key"), auto_id=True)
            match = re.fullmatch(r"/api/news/records/([0-9]+)", path)
            if method == "PUT" and match:
                ident = valid_id(int(match[1]))
                return self.mutate(method, ident, self.news_record(body), headers.get("Idempotency-Key"), merge_metadata=True)
            if (method, path) == ("POST", "/api/demo/timeout"):
                return self.timeout_demo()
        if method == "GET" and path in assets:
            file = ROOT / "web" / assets[path]
            return mimetypes.guess_type(file.name)[
                0
            ] or "application/octet-stream", file.read_bytes()
        if (method, path) == ("GET", "/api/status"):
            return self.status()
        if (method, path) == ("POST", "/api/search"):
            started = time.perf_counter()
            vector = validate_vector(body.get("vector"), self.cfg.dim)
            k = body.get("k")
            check(type(k) is int and 1 <= k <= 1000, "K 必须是 1–1000 的整数")
            options = self.search_options(body)
            rev = self.head()
            collection = body.get("collection", "paper") if self.papers else None
            check(collection in (None, "paper", "figure") and not (self.papers and collection is None), "无效的检索集合")
            filters = paper_filters(body, collection) if self.papers else {}
            rows, routes = self.search(vector, k, rev, options, filters, collection=collection)
            return {
                "rows": rows[:k],
                "routes": routes,
                "revision": rev,
                **options,
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 3),
            }
        if (method, path) == ("GET", "/api/records"):
            rev = self.head()
            rows, routes = self.collect("/list", {"rev": rev, "collection": "paper" if self.papers else None})
            return {"rows": sorted(rows, key=lambda r: r["id"]), "revision": rev, "routes": routes}
        if (method, path) == ("POST", "/api/records"):
            return self.mutate(method, body.get("id"), body, headers.get("Idempotency-Key"))
        match = re.fullmatch(r"/api/records/([0-9]+)", path)
        if match:
            ident = valid_id(int(match[1]))
            if method == "GET":
                record = self.read_record(ident, self.head())
                check(record is not None and (not self.papers or collection_of(record) == "paper"),
                      "记录不存在", 404)
                return record
            if method in ("PUT", "DELETE"):
                return self.mutate(method, ident, body, headers.get("Idempotency-Key"))
        match = re.fullmatch(r"/api/nodes/([12])/(start|stop)", path)
        if method == "POST" and match:
            return self.control(int(match[1]), match[2])
        raise Problem(404, "接口不存在")
