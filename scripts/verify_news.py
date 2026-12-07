"""用尚未修改的初始新闻语料，核验正在运行的新闻版检索结果。"""
import argparse
import heapq
import json
import random
import statistics
import time

from vectorlab.common import DEFAULT_CONFIG, Config, rpc


def exact_top_five(vectors, ident):
    query = vectors[ident]
    return [i for _, i in heapq.nsmallest(5, (
        (sum((x-y)**2 for x, y in zip(query, vector)), i)
        for i, vector in vectors.items() if i != ident))]


def corpus_vectors(cfg):
    """读初始新闻快照，给客户端的暴力检索提供 ID 和向量。"""
    with (cfg.folder / "news.jsonl").open(encoding="utf-8") as source:
        return {row["id"]: row["vector"] for row in map(json.loads, source)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    args = parser.parse_args()
    cfg = Config(args.config)
    if not cfg.news:
        parser.error("Use a news cluster configuration")
    vectors = corpus_vectors(cfg)
    status = rpc(cfg.port, '/api/status', timeout=30)
    if status['count'] != len(vectors) or status['pending']:
        raise SystemExit('Wait until the original corpus is fully imported before testing.')
    first = rpc(cfg.port, '/api/news/feed', {}, timeout=30)
    second = rpc(cfg.port, '/api/news/feed', {'before': first['rows'][-1]['id']}, timeout=30)
    page_ids = [r['id'] for r in first['rows'] + second['rows']]
    assert len(page_ids) == min(40, len(vectors)) and page_ids == sorted(set(page_ids), reverse=True)
    queries = random.Random(42).sample(sorted(vectors), min(10, len(vectors)))
    timings, recalls = [], []
    for ident in queries:
        expected = exact_top_five(vectors, ident)
        start = time.perf_counter()
        result = rpc(cfg.port, '/api/news/related', {'id': ident}, timeout=30)
        timings.append(time.perf_counter() - start)
        actual = [row['id'] for row in result['rows']]
        recalls.append(len(set(expected) & set(actual)) / len(expected))
        print(f"query={ident} expected={expected} actual={actual} ms={timings[-1]*1000:.1f}")
        assert actual == expected, 'Distributed and brute-force result order differs'
    print(f"N={len(vectors)} queries={len(queries)} Recall@5={statistics.mean(recalls):.3f} "
          f"mean_ms={statistics.mean(timings)*1000:.1f} sequential_qps={len(queries)/sum(timings):.2f}")


if __name__ == '__main__':
    main()
