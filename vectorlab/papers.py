"""导入论文，把网页上的文字问题交给向量检索。"""
from collections import OrderedDict
import hashlib
import json
import re
import time

import numpy as np

from .common import Problem, check, encode, valid_id
from .paper_vectors import PaperEncoder

SENTENCE_END = re.compile(r"""[。！？]+[”’」』】）]*|[.!?]+["”’')\]]*(?=\s|$)|\r?\n[ \t]*\r?\n""")
ABBREVIATION = re.compile(r"\b(?:(?i:e\.g|i\.e|et al|fig|eq|ref|dr|prof|vs)\.|(?:[A-Z]\.){2,})$")
MAX_EXCERPT_CHARS = 420
EXCERPT_CACHE_LIMIT = 4096


def abstract_sentences(text):
    """返回原文中每句的起止位置，保留小数、常见缩写和原始标点。"""
    spans = []
    start = 0
    for end_mark in SENTENCE_END.finditer(text):
        end = end_mark.end()
        if end_mark[0].startswith(".") and ABBREVIATION.search(text[max(start, end - 16):end]):
            continue
        sentence = text[start:end]
        if sentence.strip():
            spans.append((end - len(sentence.lstrip()), start + len(sentence.rstrip())))
        start = end
    tail = text[start:]
    if tail.strip():
        spans.append((len(text) - len(tail.lstrip()), start + len(tail.rstrip())))
    return spans


def best_excerpt(text, spans, scores):
    """优先选最匹配的一句。相邻句也相关且够短时，一起显示。"""
    first = last = best = int(np.argmax(scores))
    start, end = spans[best]
    if end - start <= 190:
        neighbors = [
            i for i in (best - 1, best + 1)
            if 0 <= i < len(spans) and scores[i] >= scores[best] - 0.035
            and spans[max(i, best)][1] - spans[min(i, best)][0] <= MAX_EXCERPT_CHARS
        ]
        if neighbors:
            first, last = sorted((best, max(neighbors, key=lambda i: scores[i])))
            start, end = spans[first][0], spans[last][1]
    truncated = end - start > MAX_EXCERPT_CHARS
    if truncated:
        cap = start + MAX_EXCERPT_CHARS
        space = text.rfind(" ", cap - 40, cap + 1)
        end = space if space >= 0 else cap
    return {
        "text": text[start:end], "start": start, "end": end,
        "first_sentence": first + 1, "last_sentence": last + 1, "truncated": truncated,
    }


def corpus_data(text_path, vector_path, manifest, dimension):
    """校验记录和向量来自同一次生成，然后按行读取。"""
    text_data = text_path.read_bytes()
    if (hashlib.sha256(text_data).hexdigest() != manifest["papers_sha256"] or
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
                       marker, cfg.dim)
    append_corpus(db, *rows)


def is_paper(row):
    """旧数据库里的图表记录仍在日志里，论文接口会跳过它们。"""
    return row["metadata"].get("atlas_collection") != "figure"


def paper_filters(body):
    """验证筛选条件。方向、年份和会刊名属于描述记录的元数据。"""
    value = body.get("filters", {})
    allowed = {"year", "venue", "field"}
    check(isinstance(value, dict) and set(value) <= allowed, "筛选字段无效")
    for key, term in value.items():
        if key == "year":
            check(type(term) is int and 1900 <= term <= 2100, "年份须为有效整数")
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
        self.catalog_cache = None
        self.excerpt_cache = OrderedDict()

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

    def catalog(self):
        """统计当前版本的记录数，并返回可供网页选择的筛选项。"""
        revision = self.coordinator.head()
        cached = self.catalog_cache
        if cached and cached["revision"] == revision:
            return cached
        records = self.coordinator.local_view(revision)
        metadata = [r["metadata"] for r in records.values() if is_paper(r)]
        venues = {r["venue"]: r.get("venue_name") or r["venue"] for r in metadata
                  if isinstance(r.get("venue"), str)}
        years = sorted({r["year"] for r in metadata if type(r.get("year")) is int}, reverse=True)
        fields = sorted({r["field"] for r in metadata if isinstance(r.get("field"), str)})
        result = {"venues": dict(sorted(venues.items())), "years": years, "fields": fields,
                  "count": len(metadata), "revision": revision}
        self.catalog_cache = result
        return result

    def add_excerpts(self, rows, query_vector):
        entries = []
        for row in rows:
            text = row["metadata"].get("abstract")
            if isinstance(text, str) and text.strip():
                spans = abstract_sentences(text)
                entries.append((row, text, spans, [text[start:end] for start, end in spans]))
        if not entries:
            return
        passages = list(dict.fromkeys(passage for _, _, _, sentences in entries for passage in sentences))
        # 先完成论文排名，再成批编码命中摘要。重复搜索时可以复用原句向量。
        with self.coordinator.encoder_lock:
            missing = [text for text in passages if text not in self.excerpt_cache]
            for start in range(0, len(missing), 16):
                batch = missing[start:start + 16]
                vectors = self.model.encode(batch, query=False)
                self.excerpt_cache.update((text, vector.copy()) for text, vector in zip(batch, vectors))
            embeddings = {}
            for text in passages:
                embeddings[text] = self.excerpt_cache[text]
                self.excerpt_cache.move_to_end(text)
            while len(self.excerpt_cache) > EXCERPT_CACHE_LIMIT:
                self.excerpt_cache.popitem(last=False)

        query = np.asarray(query_vector, dtype=np.float32)
        for row, text, spans, sentences in entries:
            scores = np.asarray([embeddings[sentence] for sentence in sentences]) @ query
            row["excerpt"] = best_excerpt(text, spans, scores)

    def search(self, body):
        """先编码问题，再检索。校验模式还会用同一版本做一次全量扫描。"""
        coordinator = self.coordinator
        k = body.get("k", 5)
        check(type(k) is int and 1 <= k <= 50, "K 须为 1–50 的整数")
        options = coordinator.search_options({"metric": "cosine", **body})
        filters = paper_filters(body)
        verify = body.get("verify", False)
        check(type(verify) is bool, "verify 须为布尔值")
        excerpts = body.get("include_excerpts", False)
        check(type(excerpts) is bool, "include_excerpts 须为布尔值")
        started = time.perf_counter()
        vector = self.encode(body.get("query"))
        encoded = time.perf_counter()
        rev = coordinator.head()
        rows, routes = coordinator.search(vector, k, rev, options, filters)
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
                                             filters)
            oracle = [row["id"] for row in expected]
            actual = [row["id"] for row in displayed]
            result["verification"] = {
                "oracle_ids": oracle, "actual_ids": actual, "ordered_match": actual == oracle,
                "recall": len(set(oracle) & set(actual)) / len(oracle) if oracle else None,
            }
        if excerpts:
            excerpt_started = time.perf_counter()
            self.add_excerpts(displayed, vector)
            result["excerpt_ms"] = round((time.perf_counter() - excerpt_started) * 1000, 3)
        return result
