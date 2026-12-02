"""数据节点把记录保存在 SQLite 中，并在指定分片上执行查询。"""
import json
import math
import os
from threading import Lock

from .common import check, database, shard_for
from .ivf import InvertedFile
from .papers import matches_filters
from .ranking import matrix_of, top_k, top_k_matrix, unit_vector


def read_rows(db, sql, params):
    """把 SQLite 查到的 JSON 文本还原为 Python 列表和字典。"""
    shard = params[1]
    return [
        {"id": ident, "vector": json.loads(vector), "metadata": json.loads(metadata), "shard": shard}
        for ident, vector, metadata in db.execute(sql, params)
    ]


class DataNode:
    def __init__(self, cfg, index):
        self.index = index
        self.strategy = cfg.shard_strategy
        self.path = cfg.folder / f"node-{index + 1}.db"
        self.search_lock = Lock()
        self.search_cache = {}
        with database(self.path) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(
                "CREATE TABLE IF NOT EXISTS versions "
                "(id INTEGER, rev INTEGER, vector TEXT, metadata TEXT, PRIMARY KEY(id,rev))"
            )
            db.execute("CREATE TABLE IF NOT EXISTS progress (id INTEGER PRIMARY KEY, rev INTEGER)")
            db.execute("INSERT OR IGNORE INTO progress VALUES (1,0)")

    def search_view(self, db, query, params, body):
        """同一分片和集合的查询共用一份快照，减少重复读库和建索引。"""
        revision, shard = params[:2]
        key = (shard, body.get("collection"))
        with self.search_lock:
            latest, rows, index, matrix, norms = self.search_cache.get(
                key, (-1, None, None, None, None))
            if revision != latest:
                rows = read_rows(db, query + " ORDER BY v.id", params)
                if body.get("collection") is None:
                    for row in rows:
                        row["norm"] = math.hypot(*row["vector"])
                matrix, norms = matrix_of(rows)
                index = None
            if body.get("mode") == "ivf" and rows and index is None:
                index = InvertedFile(matrix)
            if revision >= latest:
                self.search_cache[key] = (revision, rows, index, matrix, norms)
        return rows, index, matrix, norms

    def handle(self, method, path, body, headers):
        with database(self.path) as db:
            if (method, path) == ("POST", "/apply"):
                # 保存数据和更新进度使用同一事务，成功时一起提交。
                db.execute("BEGIN IMMEDIATE")
                rev = body["rev"]
                previous = db.execute("SELECT rev FROM progress").fetchone()[0]
                if rev <= previous:
                    return {"applied": previous}
                check(rev == previous + 1, "缺少前序版本", 409)
                for row in body["rows"]:
                    vector = row.get("vector")
                    db.execute(
                        "INSERT INTO versions VALUES (?,?,?,?)",
                        (
                            row["id"],
                            rev,
                            json.dumps(vector) if vector is not None else None,
                            json.dumps(row.get("metadata", {}), ensure_ascii=False),
                        ),
                    )
                db.execute("UPDATE progress SET rev=?", (rev,))
                return {"applied": rev}
            applied = db.execute("SELECT rev FROM progress").fetchone()[0]
            if (method, path) == ("GET", "/health"):
                return {"applied": applied, "index": self.index, "pid": os.getpid()}
            check(
                method == "POST" and path in ("/list", "/get", "/search", "/counts", "/feed"),
                "接口不存在",
                404,
            )
            rev, shard = body["rev"], body["shard"]
            check(applied >= rev, "节点正在追赶已提交版本", 503)
            params = [rev, shard]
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
            # 每个 ID 只看截至该版本的最新记录。向量为空表示这条记录已删除。
            query = (
                "WITH latest AS (SELECT id, MAX(rev) AS rev FROM versions WHERE "
                + where
                + " GROUP BY id) SELECT v.id, v.vector, v.metadata FROM versions v "
                "JOIN latest USING(id,rev) WHERE v.vector IS NOT NULL"
            )
            collection = body.get("collection")
            if collection is not None:
                # 早期论文没有集合字段，按论文处理。这样旧数据可以直接继续使用。
                operator = "=" if collection == "figure" else "!="
                query += f" AND COALESCE(json_extract(v.metadata, '$.atlas_collection'), 'paper') {operator} 'figure'"
            if path == "/counts":
                if body.get("count_collections"):
                    count, figures = db.execute(
                        "SELECT COUNT(*), COUNT(CASE WHEN json_extract(metadata, '$.atlas_collection')"
                        " = 'figure' THEN 1 END) FROM (" + query + ")", params,
                    ).fetchone()
                    return {"count": count, "figures": figures}
                return {
                    "count": db.execute("SELECT COUNT(*) FROM (" + query + ")", params).fetchone()[
                        0
                    ]
                }
            if path == "/feed":
                page = db.execute(query + " ORDER BY v.id DESC LIMIT ?", [*params, body["limit"]])
                return {"rows": [{"id": i, "metadata": json.loads(m)} for i, _, m in page]}
            if path != "/search":
                return {"rows": read_rows(db, query, params)}
            rows, index, matrix, norms = self.search_view(db, query, params, body)

        target = body["vector"]
        cosine = body.get("metric") == "cosine"
        query_unit = unit_vector(target) if cosine else None

        stats = {"total": len(rows), "clusters": 0, "probed": 0}
        filters = body.get("filters", {})
        eligible = {i for i, row in enumerate(rows) if matches_filters(row, filters)} if filters else None
        # 先确定允许参与排名的行，再一次计算这些行与查询的距离。
        positions = None
        if body.get("mode") == "ivf" and index is not None:
            positions, probed = index.shortlist(query_unit if cosine else target, body["nprobe"], body["k"],
                                                cosine, eligible=eligible)
            stats.update(clusters=len(index.buckets), probed=probed)
        elif eligible is not None:
            positions = sorted(eligible)
        if positions is not None:
            rows = [rows[position] for position in positions]
            matrix, norms = matrix[positions], norms[positions]
        stats["scanned"] = len(rows)
        if collection is None:
            ranked = top_k(rows, target, body["k"], query_unit)
        else:
            ranked = top_k_matrix(rows, target, body["k"], query_unit, matrix=matrix, norms=norms)
        return {"rows": ranked, "search": stats}
