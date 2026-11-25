import hashlib
import json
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
from .ranking import top_k, unit_vector


class Coordinator:
    """Publish a revision only after both nodes have durably applied it."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.encoder_lock = threading.Lock()
        self.encoder = None
        self.local_lock = threading.Lock()
        self.local_cache = (-1, {})
        self.experiments = NewsExperiments(self)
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
                        # The corpus builder has already encoded each validated row as JSON.
                        rows = "[" + ",".join(line.strip() for line in batch) + "]"
                        db.execute("INSERT INTO journal(rows,digest,committed) VALUES (?,'',0)", (rows,))
        self.stopping = threading.Event()
        self.worker = threading.Thread(target=self.maintenance, daemon=True)
        self.worker.start()

    def close(self):
        self.experiments.cancel.set()
        self.stopping.set()
        self.worker.join()
        self.pool.shutdown()

    def call(self, n, path, body=None):
        return rpc(self.cfg.nodes[n], path, body, token=self.cfg.token, timeout=self.cfg.timeout)

    def head(self):
        with database(self.path) as db:
            return db.execute(
                "SELECT COALESCE(MAX(rev),0) FROM journal WHERE committed=1"
            ).fetchone()[0]

    def synchronize(self):
        # Called under the writer lock. Replaying the same revision is idempotent.
        for n in range(2):
            progress = self.call(n, "/health")["applied"]
            with database(self.path) as db:
                for rev, rows in db.execute(
                    "SELECT rev, rows FROM journal WHERE rev>? ORDER BY rev", (progress,)
                ):
                    self.call(n, "/apply", {"rev": rev, "rows": json.loads(rows)})
        with database(self.path) as db:
            db.execute("UPDATE journal SET committed=1 WHERE committed=0")

    def maintenance(self):
        while not self.stopping.is_set():
            try:
                with self.lock:
                    self.synchronize()
            except Problem:
                pass
            self.stopping.wait(1.5)

    def read_shard(self, shard, path, payload):
        for n in (shard, 1 - shard):
            try:
                result = self.call(n, path, {**payload, "shard": shard})
                return result, {"shard": shard, "node": n + 1, "replica": n != shard}
            except Problem as exc:
                if exc.status != 503:
                    raise
        raise Problem(503, f"分片 {shard} 的两个副本均不可读取，请恢复节点后重试")

    def collect(self, path, payload):
        futures = [self.pool.submit(self.read_shard, shard, path, payload) for shard in range(2)]
        rows, routes = [], []
        for future in futures:
            result, route = future.result()
            rows.extend(result["rows"])
            if path == "/search":
                route.update(result["search"], candidates=len(result["rows"]))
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

    def search(self, vector, k, revision, options):
        if options["mode"] == "single":
            return self.local_search(self.local_view(revision), vector, k, options["metric"])
        if options["metric"] == "cosine":
            check(any(vector), "余弦距离的查询向量不能全为零")
        rows, routes = self.collect("/search", {"vector": vector, "k": k, "rev": revision, **options})
        rows.sort(key=lambda row: (row["distance"], row["id"]))
        return rows, routes

    def local_view(self, revision):
        """Replay the committed corpus locally and cache only the newest requested snapshot."""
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
                        else:
                            rows.pop(row["id"], None)
            for row in rows.values():
                row["norm"] = math.hypot(*row["vector"])
            if revision > newest:
                self.local_cache = (revision, rows)
            return rows

    @staticmethod
    def local_search(records, vector, k, metric, exclude=None):
        if metric == "cosine":
            check(any(vector), "余弦距离的查询向量不能全为零")
        unit = unit_vector(vector) if metric == "cosine" else None
        candidates = (row for ident, row in records.items() if ident != exclude)
        hits = top_k(candidates, vector, k, unit)
        count = len(records) - (exclude in records)
        return hits, [{"local": True, "scanned": count, "total": count, "candidates": len(hits)}]

    def related_at(self, ident, revision, options, k):
        started = time.perf_counter()
        if options["mode"] == "single":
            records = self.local_view(revision)
            original = records.get(ident)
            check(original is not None, "快讯不存在", 404)
            hits, routes = self.local_search(records, original["vector"], k, options["metric"], exclude=ident)
        else:
            shard = shard_for(ident, self.cfg.shard_strategy)
            record, _ = self.read_shard(shard, "/get", {"rev": revision, "id": ident})
            check(record["rows"], "快讯不存在", 404)
            original = record["rows"][0]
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

    def mutate(self, method, record_id, body, key, *, auto_id=False, merge_metadata=False):
        ident = None if auto_id else valid_id(record_id)
        row = {"id": ident}
        if method != "DELETE":
            row["vector"] = validate_vector(body.get("vector"), self.cfg.dim)
            row["metadata"] = body.get("metadata", {})
            check(
                isinstance(row["metadata"], dict) and len(encode(row["metadata"])) <= 16384,
                "元数据须为不超过 16 KB 的 JSON 对象",
            )
        canonical = json.dumps([method, row], sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(canonical.encode()).hexdigest()
        check(key is None or 1 <= len(key) <= 128, "请求标识长度须为 1–128")
        with self.lock:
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
                shard = shard_for(candidate, self.cfg.shard_strategy)
                found, _ = self.read_shard(shard, "/get", {"id": candidate, "rev": head})
                if not found["rows"]:
                    ident = candidate
                    break
            exists = bool(found["rows"])
            if method == "POST":
                check(not exists, "该 ID 已存在", 409)
            else:
                check(exists, "记录不存在", 404)
            row["id"] = ident
            if merge_metadata:
                row["metadata"] = {**found["rows"][0]["metadata"], **row["metadata"]}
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
                state.update(online=True, applied=applied, ready=applied >= head, pid=health["pid"])
                if state["ready"]:
                    for key, shard in (("primary", n), ("replica", 1 - n)):
                        state[key] = self.call(n, "/counts", {"shard": shard, "rev": head})["count"]
            except Problem:
                state.update(online=False, ready=False)
            return state

        nodes = list(self.pool.map(inspect, range(2)))
        ready = [n for n in nodes if n["ready"]]
        with database(self.path) as db:
            pending = db.execute("SELECT COUNT(*) FROM journal WHERE committed=0").fetchone()[0]
        return {
            "nodes": nodes,
            "dimension": self.cfg.dim,
            "shard_strategy": self.cfg.shard_strategy,
            "revision": head,
            "pending": pending,
            "port": self.cfg.port,
            "count": ready[0]["primary"] + ready[0]["replica"] if ready else None,
        }

    def control(self, number, action):
        n = number - 1
        with self.lock:
            if action == "stop":
                self.call(n, "/_stop", {})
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
        assets = {
            "/": "news.html",
            "/news.js": "news.js",
            "/news.css": "news.css",
            "/acceptance.js": "acceptance.js",
            "/acceptance-results.json": "acceptance-results.json",
            "/live-experiments.js": "live-experiments.js",
            "/favicon.svg": "favicon.svg",
        }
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
            rows, routes = self.search(vector, k, rev, options)
            return {
                "rows": rows[:k],
                "routes": routes,
                "revision": rev,
                **options,
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 3),
            }
        if (method, path) == ("GET", "/api/records"):
            rev = self.head()
            rows, routes = self.collect("/list", {"rev": rev})
            return {"rows": sorted(rows, key=lambda r: r["id"]), "revision": rev, "routes": routes}
        if (method, path) == ("POST", "/api/records"):
            return self.mutate(method, body.get("id"), body, headers.get("Idempotency-Key"))
        match = re.fullmatch(r"/api/records/([0-9]+)", path)
        if match:
            ident = valid_id(int(match[1]))
            if method == "GET":
                shard = shard_for(ident, self.cfg.shard_strategy)
                found, _ = self.read_shard(shard, "/get", {"rev": self.head(), "id": ident})
                check(found["rows"], "记录不存在", 404)
                return found["rows"][0]
            if method in ("PUT", "DELETE"):
                return self.mutate(method, ident, body, headers.get("Idempotency-Key"))
        match = re.fullmatch(r"/api/nodes/([12])/(start|stop)", path)
        if method == "POST" and match:
            return self.control(int(match[1]), match[2])
        raise Problem(404, "接口不存在")
