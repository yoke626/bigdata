"""导入论文和图表。把网页上的文字问题交给向量检索。"""
from collections import OrderedDict
import hashlib
import json
from math import ceil
import re
from statistics import median
import time

import numpy as np

from .common import Problem, check, encode, valid_id
from .ivf import PROBE_BATCH_ROUNDS, PROBE_BATCH_SIZE
from .paper_vectors import PaperEncoder, paper_text
from .translation import PassageTranslation


ASSET_NAME = re.compile(r"[a-z0-9-]+\.png")
SHORT_TOPICS = {
    "微调": "Model fine-tuning: adapting pretrained models to downstream tasks with full or parameter-efficient fine-tuning",
    "大模型微调": "Fine-tuning large language models with supervised or parameter-efficient methods",
    "参数高效微调": "Parameter-efficient fine-tuning (PEFT) of pretrained models",
}
TOPIC_ALIASES = {
    "模型微调": "微调", "微调论文": "微调", "微调方法": "微调",
    "大语言模型微调": "大模型微调", "llm 微调": "大模型微调", "微调大模型": "大模型微调",
    "peft": "参数高效微调",
}


SENTENCE_END = re.compile(r"""[。！？]+[”’」』】）]*|[.!?]+["”’')\]]*(?=\s|$)|\r?\n[ \t]*\r?\n""")
ABBREVIATION = re.compile(r"\b(?:(?i:e\.g|i\.e|et al|fig|eq|ref|dr|prof|vs)\.|(?:[A-Z]\.){2,})$")
MAX_EXCERPT_CHARS = 420
EXCERPT_CACHE_LIMIT = 4096
PROBE_LEVELS = (1, 4, 8, 16, 32)
PROBE_RUNS = 20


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
        "similarity": float(np.clip(scores[best], -1.0, 1.0)),
    }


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


def seed_paper_supplements(db, cfg):
    if not cfg.paper_supplements:
        return
    db.execute("CREATE TABLE IF NOT EXISTS paper_supplement_imports (digest TEXT PRIMARY KEY)")
    for folder in cfg.paper_supplements:
        marker = json.loads((folder / "encoding.json").read_text(encoding="utf-8"))
        digest = marker["papers_sha256"] + ":" + marker["vectors_sha256"]
        if db.execute("SELECT 1 FROM paper_supplement_imports WHERE digest=?", (digest,)).fetchone():
            continue
        rows, matrix = corpus_data(folder / "papers.jsonl", folder / "vectors.npy", marker, "papers_sha256", cfg.dim)
        incoming = {row["id"] for row in rows}
        for (changes,) in db.execute("SELECT rows FROM journal"):
            if any(row["id"] in incoming for row in json.loads(changes)):
                raise ValueError(f"扩充语料 {folder.name} 的记录 ID 和既有数据冲突")
        append_corpus(db, rows, matrix)
        db.execute("INSERT INTO paper_supplement_imports VALUES (?)", (digest,))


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


def search_query(body):
    query = body.get("query")
    check(isinstance(query, str) and 2 <= len(query.strip()) <= 300, "请输入 2–300 个字符的查询")
    query = query.strip()
    # 只展开完整匹配的短术语，保留较长问题中用户提供的上下文。
    topic = " ".join(query.rstrip("。？！?!").split()).casefold()
    return query, SHORT_TOPICS.get(TOPIC_ALIASES.get(topic, topic))


class PaperSearch:
    """连接文本模型、筛选目录和协调节点的向量检索接口。"""
    def __init__(self, coordinator):
        self.coordinator = coordinator
        self.model = None
        self.catalog_cache = {}
        self.excerpt_cache = OrderedDict()
        self.translation = PassageTranslation(threads=coordinator.cfg.compute_threads or 2)

    def encode(self, text, *, query=True):
        # 启动预热和查询共用编码器，同一时间只处理一次推理。
        with self.coordinator.encoder_lock:
            if self.model is None:
                try:
                    cfg = self.coordinator.cfg
                    self.model = PaperEncoder(cfg.paper_model, threads=cfg.compute_threads or 4)
                except (OSError, ImportError, ValueError, RuntimeError) as exc:
                    raise Problem(503, "文本模型不可用，请按 README 安装依赖与模型") from exc
            return self.model.encode([text], query=query)[0].tolist()

    def paper_record(self, body, *, new=False):
        """用录入的标题与摘要生成与论文库兼容的向量。"""
        title, abstract, field, year = (body.get(key) for key in ("title", "abstract", "field", "year"))
        check(isinstance(title, str) and 2 <= len(title.strip()) <= 300, "标题须为 2–300 个字符")
        check(isinstance(abstract, str) and 10 <= len(abstract.strip()) <= 4000, "摘要须为 10–4000 个字符")
        check(isinstance(field, str) and 1 <= len(field.strip()) <= 80, "研究方向须为 1–80 个字符")
        check(type(year) is int and 1900 <= year <= 2100, "年份须为 1900–2100 的整数")
        metadata = {"title": title.strip(), "abstract": abstract.strip(), "year": year, "field": field.strip()}
        if new:
            metadata.update(venue="自录论文", venue_name="自录论文", venue_type="manual")
        return {"metadata": metadata, "vector": self.encode(paper_text(metadata), query=False)}

    def add_excerpts(self, rows, vector, collection, highlight, include_excerpts):
        """在排名完成后选取原文片段，重复查询时复用句子向量。"""
        fields = ("caption", "context", "title") if collection == "figure" else ("abstract", "title")
        entries = []
        for row in rows:
            for source in fields:
                if source != "abstract" and not highlight:
                    continue
                text = row["metadata"].get(source)
                if not isinstance(text, str) or not text.strip():
                    continue
                spans = [(0, len(text))] if source == "title" else abstract_sentences(text)
                entries.append((row, source, text, spans, [text[start:end] for start, end in spans]))
                if collection == "paper":
                    break
        if not entries:
            return

        passages = list(dict.fromkeys(sentence for *_, sentences in entries for sentence in sentences))
        with self.coordinator.encoder_lock:
            missing = [text for text in passages if text not in self.excerpt_cache]
            for offset in range(0, len(missing), 16):
                batch = missing[offset:offset + 16]
                vectors = self.model.encode(batch, query=False)
                self.excerpt_cache.update((text, encoded.copy()) for text, encoded in zip(batch, vectors))
            embeddings = {}
            for text in passages:
                embeddings[text] = self.excerpt_cache[text]
                self.excerpt_cache.move_to_end(text)
            while len(self.excerpt_cache) > EXCERPT_CACHE_LIMIT:
                self.excerpt_cache.popitem(last=False)

        query = np.asarray(vector, dtype=np.float32)
        for row, source, text, spans, sentences in entries:
            scores = np.asarray([embeddings[sentence] for sentence in sentences]) @ query
            excerpt = best_excerpt(text, spans, scores)
            if include_excerpts and source == "abstract":
                row["excerpt"] = excerpt
            previous = row.get("highlight")
            if highlight and (previous is None or excerpt["similarity"] > previous["similarity"]):
                row["highlight"] = {**excerpt, "source": source}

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

    def compare_probes(self, body, collection="paper"):
        """固定查询向量、提交版本与筛选条件，预热后交错测量每档 IVF。"""
        query, expanded = search_query(body)
        filters = paper_filters(body, collection)
        coordinator = self.coordinator
        vector = self.encode(expanded or query)
        revision = coordinator.head()
        k = 5
        oracle, _ = coordinator.search(vector, k, revision, {"mode": "single", "metric": "cosine"},
                                       filters, collection=collection)
        expected = {row["id"] for row in oracle}
        deadline = time.monotonic() + 20

        def trial(probes):
            check(time.monotonic() < deadline, "对照测量超时，请检查节点后重试", 503)
            options = {"mode": "exact" if probes is None else "ivf", "metric": "cosine"}
            if probes is not None:
                options["nprobe"] = probes
            started = time.perf_counter_ns()
            rows, routes = coordinator.search(vector, k, revision, options, filters, collection=collection)
            elapsed = (time.perf_counter_ns() - started) / 1_000_000
            return rows[:k], routes, elapsed

        _, warmed, _ = trial(1)
        most_clusters = max(route["clusters"] for route in warmed)
        check(most_clusters > 0, "当前集合暂无可测量的 IVF 簇", 409)
        levels = [None, *sorted({min(level, most_clusters) for level in PROBE_LEVELS})]
        samples = {level: [] for level in levels}
        route_keys = [(route["shard"], route["node"], route["replica"]) for route in warmed]
        for level in levels:
            if level != 1:
                trial(level)
        for repeat in range(PROBE_RUNS):
            offset = repeat % len(levels)
            for level in levels[offset:] + levels[:offset]:
                rows, routes, elapsed = trial(level)
                check([(r["shard"], r["node"], r["replica"]) for r in routes] == route_keys,
                      "测量期间分片路由发生变化，请重新比较", 409)
                recall = len(expected & {row["id"] for row in rows}) / len(expected) if expected else None
                samples[level].append({
                    "search_ms": elapsed,
                    "scanned": sum(route["scanned"] for route in routes),
                    "recall": recall,
                })

        node_measurements = []
        for shard, node, _ in route_keys:
            try:
                result = coordinator.call(node - 1, "/measure-probes", {
                    "shard": shard, "rev": revision, "collection": collection, "vector": vector,
                    "filters": filters, "k": k, "metric": "cosine", "levels": levels,
                })
            except Problem as exc:
                if exc.status == 404:
                    raise Problem(503, "请重启数据节点以使用分片内批量测量") from exc
                raise
            node_measurements.append((shard, {row["nprobe"]: row for row in result["measurements"]}))

        measurements = []
        for level, sample in samples.items():
            per_shard = [{"shard": shard, **entries[level]} for shard, entries in node_measurements]
            compute = [sum(values) for values in zip(*(row["samples_us"] for row in per_shard))]
            elapsed = sorted(row["search_ms"] for row in sample)
            scanned = sum(row["scanned"] for row in per_shard)
            check(all(row["scanned"] == scanned for row in sample), "测量期间候选范围变化，请重新比较", 409)
            measurements.append({
                "nprobe": level, "compute_p50_us": round(median(compute), 1),
                "search_p50_ms": round(median(elapsed), 3), "search_p95_ms": round(elapsed[ceil(.95 * len(elapsed)) - 1], 3),
                "scanned": scanned, "recall": sample[0]["recall"], "shards": per_shard,
                "search_samples_ms": [round(row["search_ms"], 3) for row in sample],
            })
        return {"query": query, "revision": revision, "repeats": PROBE_RUNS, "k": k,
                "batch_size": PROBE_BATCH_SIZE, "batch_rounds": PROBE_BATCH_ROUNDS,
                "measurements": measurements}

    def search(self, body, collection="paper"):
        """先编码问题，再检索。校验模式还会用同一版本做一次全量扫描。"""
        coordinator = self.coordinator
        k = body.get("k", 5)
        check(type(k) is int and 1 <= k <= 50, "K 须为 1–50 的整数")
        options = coordinator.search_options({"metric": "cosine", **body})
        filters = paper_filters(body, collection)
        verify = body.get("verify", False)
        check(type(verify) is bool, "verify 须为布尔值")
        highlight = body.get("highlight", False)
        check(type(highlight) is bool, "highlight 须为布尔值")
        include_excerpts = body.get("include_excerpts", False)
        check(type(include_excerpts) is bool, "include_excerpts 须为布尔值")
        query, expanded_query = search_query(body)
        started = time.perf_counter()
        vector = self.encode(expanded_query or query)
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
        if expanded_query:
            result["query_expansion"] = {"input": query, "encoded": expanded_query}
        if verify:
            expected, _ = coordinator.search(vector, k, rev, {"mode": "single", "metric": options["metric"]},
                                             filters, collection=collection)
            oracle = [row["id"] for row in expected]
            actual = [row["id"] for row in displayed]
            result["verification"] = {
                "oracle_ids": oracle, "actual_ids": actual, "ordered_match": actual == oracle,
                "recall": len(set(oracle) & set(actual)) / len(oracle) if oracle else None,
            }
        if highlight or include_excerpts:
            explaining = time.perf_counter()
            self.add_excerpts(displayed, vector, collection, highlight, include_excerpts)
            elapsed_ms = round((time.perf_counter() - explaining) * 1000, 3)
            if highlight:
                result["highlight_ms"] = elapsed_ms
            if include_excerpts:
                result["excerpt_ms"] = elapsed_ms
        return result
