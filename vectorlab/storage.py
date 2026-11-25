import json
import math
import os
from threading import Lock

from .common import check, database, shard_for
from .ivf import InvertedFile
from .ranking import top_k, unit_vector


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
        """Cache at most one committed search snapshot per logical shard."""
        revision, shard = params
        with self.search_lock:
            latest, rows, index = self.search_cache.get(shard, (-1, None, None))
            if revision != latest:
                rows = [
                    {"id": ident, "vector": json.loads(vector), "metadata": json.loads(metadata), "shard": shard}
                    for ident, vector, metadata in db.execute(query + " ORDER BY v.id", params)
                ]
                for row in rows:
                    row["norm"] = math.hypot(*row["vector"])
                index = None
            if body.get("mode") == "ivf" and rows and index is None:
                index = InvertedFile([row["vector"] for row in rows])
            if revision >= latest:
                self.search_cache[shard] = (revision, rows, index)
        return rows, index

    def handle(self, method, path, body, headers):
        with database(self.path) as db:
            if (method, path) == ("POST", "/apply"):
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
            query = (
                "WITH latest AS (SELECT id, MAX(rev) AS rev FROM versions WHERE "
                + where
                + " GROUP BY id) SELECT v.id, v.vector, v.metadata FROM versions v "
                "JOIN latest USING(id,rev) WHERE v.vector IS NOT NULL"
            )
            if path == "/counts":
                return {
                    "count": db.execute("SELECT COUNT(*) FROM (" + query + ")", params).fetchone()[
                        0
                    ]
                }
            if path == "/feed":
                page = db.execute(query + " ORDER BY v.id DESC LIMIT ?", [*params, body["limit"]])
                return {"rows": [{"id": i, "metadata": json.loads(m)} for i, _, m in page]}
            if path == "/search":
                rows, index = self.search_view(db, query, params, body)
            else:
                return {"rows": [
                    {"id": i, "vector": json.loads(v), "metadata": json.loads(m), "shard": shard}
                    for i, v, m in db.execute(query, params)
                ]}

        target = body["vector"]
        cosine = body.get("metric") == "cosine"
        query_unit = unit_vector(target) if cosine else None

        stats = {"scanned": len(rows), "total": len(rows), "clusters": 0, "probed": 0}
        candidates = rows
        if body.get("mode") == "ivf" and index is not None:
            positions, probed = index.shortlist(query_unit if cosine else target, body["nprobe"], body["k"], cosine)
            candidates = [rows[position] for position in positions]
            stats.update(scanned=len(candidates), clusters=len(index.buckets), probed=probed)
        return {"rows": top_k(candidates, target, body["k"], query_unit), "search": stats}
