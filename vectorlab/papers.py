"""导入论文和图表。把网页上的文字问题交给向量检索。"""
import hashlib
import json
import re
import time

import numpy as np

from .common import Problem, check, encode, valid_id
from .paper_vectors import PaperEncoder


ASSET_NAME = re.compile(r"[a-z0-9-]+\.png")


def corpus_data(text_path, vector_path, manifest, text_hash_key, dimension):
    """校验记录和向量来自同一次生成，然后按行读取。"""
    text_data = text_path.read_bytes()
    if (hashlib.sha256(text_data).hexdigest() != manifest[text_hash_key] or
            hashlib.sha256(vector_path.read_bytes()).hexdigest() != manifest["vectors_sha256"]):
        raise ValueError(f"{text_path.name} 与向量清单不一致")
    records = [json.loads(line) for line in text_data.splitlines() if line.strip()]
    matrix = np.load(vector_path, allow_pickle=False)
    if (not records or matrix.shape != (len(records), dimension) or
            len({valid_id(row["id"]) for row in records}) != len(records) or not np.isfinite(matrix).all()):
        raise ValueError(f"{text_path.name} 的语料格式无效")
    return records, matrix


def append_corpus(db, records, matrix):
    """把语料分批登记在日志中，由协调节点随后同步。"""
    for start in range(0, len(records), 100):
        rows = [
            {"id": record["id"], "metadata": {k: v for k, v in record.items() if k != "id"},
             "vector": vector.tolist()}
            for record, vector in zip(records[start:start + 100], matrix[start:start + 100])
        ]
        db.execute("INSERT INTO journal(rows,digest,committed) VALUES (?,'',0)", (encode(rows).decode(),))


def seed_papers(db, cfg):
    marker = json.loads((cfg.paper_data / "encoding.json").read_text())
    rows = corpus_data(cfg.paper_data / "papers.jsonl", cfg.paper_data / "vectors.npy",
                       marker, "papers_sha256", cfg.dim)
    append_corpus(db, *rows)


def seed_figures(db, cfg):
    """用清单指纹识别已导入的图表，避免重启时重复写入。"""
    manifest_path = cfg.paper_data / "figure-encoding.json"
    if not manifest_path.exists():
        return
    manifest = json.loads(manifest_path.read_text())
    db.execute("CREATE TABLE IF NOT EXISTS figure_imports (digest TEXT PRIMARY KEY)")
    digest = manifest["figures_sha256"] + ":" + manifest["vectors_sha256"]
    if db.execute("SELECT 1 FROM figure_imports WHERE digest=?", (digest,)).fetchone():
        return
    rows, matrix = corpus_data(cfg.paper_data / "figures.jsonl", cfg.paper_data / "figure-vectors.npy",
                               manifest, "figures_sha256", cfg.dim)
    for row in rows:
        name = row["image"]
        if (row["atlas_collection"] != "figure" or not ASSET_NAME.fullmatch(name)
                or not (cfg.paper_data / "figures" / name).is_file()):
            raise ValueError(f"无效的图表资源 {name}")
    incoming = {row["id"] for row in rows}
    for (changes,) in db.execute("SELECT rows FROM journal"):
        for item in json.loads(changes):
            if item["id"] in incoming and "vector" in item and collection_of(item) != "figure":
                raise ValueError("图表 ID 与既有论文记录冲突")
    append_corpus(db, rows, matrix)
    db.execute("INSERT INTO figure_imports VALUES (?)", (digest,))


def collection_of(row):
    return "figure" if row["metadata"].get("atlas_collection") == "figure" else "paper"


def paper_filters(body, collection="paper"):
    """验证筛选条件。方向、年份和会刊名属于描述记录的元数据。"""
    value = body.get("filters", {})
    allowed = {"year", "venue", "field"}
    if collection == "figure":
        allowed.add("figure_type")
    check(isinstance(value, dict) and set(value) <= allowed, "筛选字段无效")
    for key, term in value.items():
        if key == "year":
            check(type(term) is int and 1900 <= term <= 2100, "年份须为有效整数")
        elif key == "figure_type":
            check(term in ("figure", "table"), "图表类型须为 figure 或 table")
        else:
            check(isinstance(term, str) and 1 <= len(term) <= 80, "筛选文本长度须为 1–80")
    return value


def matches_filters(row, filters):
    return all(row["metadata"].get(key) == value for key, value in filters.items())


class PaperSearch:
    """连接文本模型、筛选目录和协调节点的向量检索接口。"""
    def __init__(self, coordinator):
        self.coordinator = coordinator
        self.model = None
        self.catalog_cache = {}

    def encode(self, query):
        check(isinstance(query, str) and 2 <= len(query.strip()) <= 300, "请输入 2–300 个字符的查询")
        # 首次查询才加载模型。同一时间只允许一个请求使用编码器。
        with self.coordinator.encoder_lock:
            if self.model is None:
                try:
                    self.model = PaperEncoder(self.coordinator.cfg.paper_model)
                except (OSError, ImportError, ValueError, RuntimeError) as exc:
                    raise Problem(503, "文本模型不可用，请按 README 安装依赖与模型") from exc
            return self.model.encode([query.strip()], query=True)[0].tolist()

    def catalog(self, collection="paper"):
        """统计当前版本的记录数，并返回可供网页选择的筛选项。"""
        revision = self.coordinator.head()
        cached = self.catalog_cache.get(collection)
        if cached and cached["revision"] == revision:
            return cached
        records = self.coordinator.local_view(revision)
        metadata = [r["metadata"] for r in records.values() if collection_of(r) == collection]
        venues = {r["venue"]: r.get("venue_name") or r["venue"] for r in metadata
                  if isinstance(r.get("venue"), str)}
        years = sorted({r["year"] for r in metadata if type(r.get("year")) is int}, reverse=True)
        fields = sorted({r["field"] for r in metadata if isinstance(r.get("field"), str)})
        result = {"venues": dict(sorted(venues.items())), "years": years, "fields": fields,
                  "count": len(metadata), "revision": revision}
        if collection == "figure":
            result["source_count"] = len({row["paper_key"] for row in metadata
                                          if isinstance(row.get("paper_key"), str)})
        self.catalog_cache[collection] = result
        return result

    def search(self, body, collection="paper"):
        """先编码问题，再检索。校验模式还会用同一版本做一次全量扫描。"""
        coordinator = self.coordinator
        k = body.get("k", 5)
        check(type(k) is int and 1 <= k <= 50, "K 须为 1–50 的整数")
        options = coordinator.search_options({"metric": "cosine", **body})
        filters = paper_filters(body, collection)
        verify = body.get("verify", False)
        check(type(verify) is bool, "verify 须为布尔值")
        started = time.perf_counter()
        vector = self.encode(body.get("query"))
        encoded = time.perf_counter()
        rev = coordinator.head()
        rows, routes = coordinator.search(vector, k, rev, options, filters, collection=collection)
        elapsed = time.perf_counter()
        displayed = [
            {key: value for key, value in row.items() if key != "vector"}
            for row in rows[:k]
        ]
        result = {
            "rows": displayed, "routes": routes, "revision": rev, **options,
            "filters": filters, "encoding_ms": round((encoded - started) * 1000, 3),
            "search_ms": round((elapsed - encoded) * 1000, 3),
        }
        if verify:
            expected, _ = coordinator.search(vector, k, rev, {"mode": "single", "metric": options["metric"]},
                                             filters, collection=collection)
            oracle = [row["id"] for row in expected]
            actual = [row["id"] for row in displayed]
            result["verification"] = {
                "oracle_ids": oracle, "actual_ids": actual, "ordered_match": actual == oracle,
                "recall": len(set(oracle) & set(actual)) / len(oracle) if oracle else None,
            }
        return result
