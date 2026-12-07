"""数据节点把记录保存在 SQLite 中，并在指定分片上执行查询。"""
import json
import math
import os
from threading import Lock
from time import perf_counter_ns

import numpy as np

from .common import check, database, shard_for
from .ivf import InvertedFile, MAX_CLUSTERS, PROBE_BATCH_ROUNDS, PROBE_BATCH_SIZE
from .papers import matches_filters
from .ranking import matrix_of, top_k, top_k_blocks, top_k_matrix, unit_vector


IVF_PACK_MIN_ROWS = 4096


def read_rows(db, sql, params):
    """把 SQLite 查到的 JSON 文本还原为 Python 列表和字典。"""
    shard = params[1]
    return [
        {"id": ident, "vector": json.loads(vector), "metadata": json.loads(metadata), "shard": shard}
        for ident, vector, metadata in db.execute(sql, params)
    ]


def build_ivf_view(rows, matrix, norms, *, packed):
    index = InvertedFile(matrix)
    if packed and len(rows) >= IVF_PACK_MIN_ROWS:
        # 在建索引时重排一次。查询取得共享快照中的簇切片，不再逐次复制候选向量矩阵。
        order = index.pack_order()
        rows, matrix, norms = [rows[i] for i in order], matrix[order], norms[order]
        index.packed_ids = np.fromiter((row["id"] for row in rows), dtype=np.int64, count=len(rows))
    return rows, index, matrix, norms


class DataNode:
    def __init__(self, cfg, index):
        self.index = index
        self.strategy = cfg.shard_strategy
        self.papers = cfg.papers
        self.resources = getattr(cfg, "resources", {})
        self.path = cfg.folder / f"node-{index + 1}.db"
        self.search_lock = Lock()
        self.search_cache = {}
        self.count_cache = {}
        with database(self.path) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(
                "CREATE TABLE IF NOT EXISTS versions "
                "(id INTEGER, rev INTEGER, vector TEXT, metadata TEXT, PRIMARY KEY(id,rev))"
            )
            db.execute("CREATE TABLE IF NOT EXISTS progress (id INTEGER PRIMARY KEY, rev INTEGER)")
            db.execute("INSERT OR IGNORE INTO progress VALUES (1,0)")

    def search_view(self, db, query, params, body):
        """取出指定分片的内存快照。这里的快照是某个版本的记录、矩阵和 IVF 索引。"""
        revision, shard = params[:2]
        with self.search_lock:
            latest, rows, index, matrix, norms = self.search_cache.get(
                shard, (-1, None, None, None, None))
            if revision != latest:
                rows = read_rows(db, query + " ORDER BY v.id", params)
                if not self.papers:
                    for row in rows:
                        row["norm"] = math.hypot(*row["vector"])
                matrix, norms = matrix_of(rows)
                index = None
            if body.get("mode") == "ivf" and rows and index is None:
                rows, index, matrix, norms = build_ivf_view(rows, matrix, norms, packed=self.papers)
            # 旧请求可以读取旧快照，但不能把已缓存的新版本盖掉。
            if revision >= latest:
                self.search_cache[shard] = (revision, rows, index, matrix, norms)
        return rows, index, matrix, norms

    def apply_revision(self, db, body):
        """按版本保存一批记录。记录和进度要在同一个 SQLite 事务内更新。"""
        db.execute("BEGIN IMMEDIATE")
        revision = body["rev"]
        applied = db.execute("SELECT rev FROM progress").fetchone()[0]
        # 协调节点重试时可能重发已经保存过的版本。
        if revision <= applied:
            return {"applied": applied}
        check(revision == applied + 1, "缺少前序版本", 409)

        values = []
        for row in body["rows"]:
            vector = row.get("vector")
            # 删除也写入一行。向量为 NULL 表示从这个版本开始，该 ID 不再可见。
            values.append((row["id"], revision, json.dumps(vector) if vector is not None else None,
                           json.dumps(row.get("metadata", {}), ensure_ascii=False)))
        db.executemany("INSERT INTO versions VALUES (?,?,?,?)", values)
        db.execute("UPDATE progress SET rev=?", (revision,))
        return {"applied": revision}

    def snapshot_query(self, db, path, body):
        """构造读快照的 SQL。每个 ID 只取截至指定版本的最后一条记录。"""
        params = [body["rev"], body["shard"]]
        if self.strategy == "hash":
            db.create_function("hash_shard", 1, lambda ident: shard_for(ident, self.strategy), deterministic=True)
            where = "rev <= ? AND hash_shard(id) = ?"
        else:
            where = "rev <= ? AND id % 2 = ?"
        if path == "/get":
            where += " AND id = ?"
            params.append(body["id"])
        if path == "/feed":
            where += " AND id < ?"
            params.append(body["before"])

        # 先找最新版本，再去掉删除标记。调换顺序会让被删除的旧记录重新出现。
        query = (
            f"WITH latest AS (SELECT id, MAX(rev) AS rev FROM versions WHERE {where} GROUP BY id) "
            "SELECT v.id, v.vector, v.metadata FROM versions v "
            "JOIN latest USING(id,rev) WHERE v.vector IS NOT NULL"
        )
        if self.papers and path != "/get":
            # 旧库中的图表保留在数据库。它们仍占用原 ID，因此内部按 ID 查重时可见。
            query += " AND COALESCE(json_extract(v.metadata, '$.atlas_collection'), 'paper') != 'figure'"
        return query, params

    def handle(self, method, path, body, headers):
        """处理协调节点发来的内部请求，分片编号和版本号都由协调节点指定。"""
        with database(self.path) as db:
            if (method, path) == ("POST", "/apply"):
                return self.apply_revision(db, body)
            applied = db.execute("SELECT rev FROM progress").fetchone()[0]
            if (method, path) == ("GET", "/health"):
                return {"applied": applied, "index": self.index, "pid": os.getpid(), "resources": self.resources}
            check(
                method == "POST" and path in ("/list", "/get", "/search", "/measure-probes", "/counts", "/feed"),
                "接口不存在",
                404,
            )
            rev, shard = body["rev"], body["shard"]
            # 本机缺少该版本时返回 503，协调节点就能尝试另一个节点上的同一分片。
            check(applied >= rev, "节点正在追赶已提交版本", 503)
            query, params = self.snapshot_query(db, path, body)
            if path == "/counts":
                # 同一已提交版本的记录数固定，避免页面轮询反复扫描 SQLite。
                cached = self.count_cache.get(shard)
                if cached and cached[0] == rev:
                    return cached[1]
                result = {"count": db.execute("SELECT COUNT(*) FROM (" + query + ")", params).fetchone()[0]}
                newest = self.count_cache.get(shard)
                if newest is None or rev >= newest[0]:
                    self.count_cache[shard] = (rev, result)
                return result
            if path == "/feed":
                page = db.execute(query + " ORDER BY v.id DESC LIMIT ?", [*params, body["limit"]])
                return {"rows": [{"id": i, "metadata": json.loads(m)} for i, _, m in page]}
            if path not in ("/search", "/measure-probes"):
                return {"rows": read_rows(db, query, params)}
            options = {**body, "mode": "ivf"} if path == "/measure-probes" else body
            view = self.search_view(db, query, params, options)

        # 此时已拿到内存数据，计算距离期间无需保持 SQLite 连接。
        if path == "/measure-probes":
            return self.measure_probes(view, body)
        started = perf_counter_ns()
        result = self.rank_view(view, body)
        result["search"]["compute_us"] = (perf_counter_ns() - started) / 1_000
        return result

    def measure_probes(self, view, body):
        """在同一内存快照上计时，不在每次计算之间进行 RPC。"""
        levels = body.get("levels")
        check(isinstance(levels, list) and 1 <= len(levels) <= 6 and all(
            n is None or type(n) is int and 1 <= n <= MAX_CLUSTERS for n in levels
        ) and len(set(levels)) == len(levels), "探测档位无效")
        options = {level: {**body, "mode": "exact" if level is None else "ivf", "nprobe": level} for level in levels}
        measurements = {level: {"nprobe": level, "samples_us": []} for level in levels}
        for repeat in range(PROBE_BATCH_ROUNDS):
            offset = repeat % len(levels)
            for level in levels[offset:] + levels[:offset]:
                mode = options[level]
                started = perf_counter_ns()
                for _ in range(PROBE_BATCH_SIZE):
                    result = self.rank_view(view, mode)
                average_us = (perf_counter_ns() - started) / (1_000 * PROBE_BATCH_SIZE)
                measurements[level]["samples_us"].append(average_us)
                measurements[level]["scanned"] = result["search"]["scanned"]
                measurements[level]["probed"] = result["search"]["probed"]
        return {"measurements": list(measurements.values())}

    def rank_view(self, view, body):
        """先定候选范围，再计算距离。返回当前分片的局部 Top-K。"""
        rows, index, matrix, norms = view
        target, k = body["vector"], body["k"]
        cosine = body.get("metric") == "cosine"
        query_unit = unit_vector(target) if cosine else None

        stats = {"total": len(rows), "clusters": 0, "probed": 0}
        filters = body.get("filters", {})
        eligible = {i for i, row in enumerate(rows) if matches_filters(row, filters)} if filters else None
        # positions 是零散候选的行号。大论文分片还可以用 blocks 引用连续的簇。
        ids = index.packed_ids if index is not None else None
        positions = blocks = None
        if body.get("mode") == "ivf" and index is not None:
            query = query_unit if cosine else target
            if self.papers and eligible is None and (ids is not None or len(index.buckets) == 1):
                buckets, probed = index.select_buckets(query, body["nprobe"], k, cosine)
                if probed < len(index.buckets):
                    blocks = buckets
                else:
                    # 所有簇都被选中时，直接用整张矩阵精排。
                    stats["full_scan"] = True
            else:
                positions, probed = index.shortlist(query, body["nprobe"], k, cosine, eligible=eligible)
            stats.update(clusters=len(index.buckets), probed=probed)
        elif eligible is not None:
            positions = sorted(eligible)
        if positions is not None:
            rows = [rows[position] for position in positions]
            matrix, norms = matrix[positions], norms[positions]
            if ids is not None:
                ids = ids[positions]
        stats["scanned"] = len(rows)
        if blocks is not None:
            stats["scanned"] = sum(map(len, blocks))
            ranked = top_k_blocks(rows, target, k, query_unit, matrix, norms, ids, blocks)
        elif not self.papers:
            ranked = top_k(rows, target, k, query_unit)
        else:
            ranked = top_k_matrix(rows, target, k, query_unit, matrix=matrix, norms=norms, ids=ids)
        return {"rows": ranked, "search": stats}
