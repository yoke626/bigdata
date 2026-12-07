"""计算查询与候选记录的距离，并返回距离最小的 K 条。"""
import heapq
import math

import numpy as np


def unit_vector(vector):
    """把向量的长度缩放为 1。全零向量保持为零。"""
    norm = math.hypot(*vector)
    if not norm:
        return [0.0] * len(vector)
    return [value / norm for value in vector]


def top_k(rows, target, k, query_unit=None):
    """沿用新闻版的距离算法和 ID 排序，保持既有结果顺序。"""
    if query_unit is None:
        def distance(row):
            return sum((x - y) ** 2 for x, y in zip(row["vector"], target))
    else:
        def distance(row):
            if not row["norm"]:
                return 1.0
            dot = sum(x * y for x, y in zip(row["vector"], query_unit)) / row["norm"]
            return 1.0 - min(1.0, max(-1.0, dot))

    best = heapq.nsmallest(k, ((distance(row), row["id"], row) for row in rows))
    return [{**{key: value for key, value in row.items() if key != "norm"}, "distance": score}
            for score, _, row in best]


def matrix_of(rows):
    """每条记录占矩阵的一行，同时计算各行的向量长度以供复用。"""
    if not rows:
        return np.zeros((0, 0), dtype=np.float64), np.zeros((0,), dtype=np.float64)
    mat = np.asarray([row["vector"] for row in rows], dtype=np.float64)
    return mat, np.linalg.norm(mat, axis=1)


def top_k_matrix(rows, target, k, query_unit=None, matrix=None, norms=None, *, ids=None):
    """返回按 (距离, id) 升序的前 k 条。

    传入归一化后的查询向量时计算余弦距离，否则计算平方欧氏距离。
    调用者可以传入已经缓存的矩阵和向量长度，省去重复计算。
    """
    if not rows:
        return []
    if matrix is None or norms is None:
        matrix, norms = matrix_of(rows)

    q = np.asarray(query_unit if query_unit is not None else target, dtype=np.float64)
    # 用矩阵乘法一次得到每个候选和查询的点积。
    dot = matrix @ q

    if query_unit is not None:
        # 查询长度为 1，候选长度已缓存，所以点积除以候选长度就是余弦相似度。
        denom = np.where(norms == 0, 1.0, norms)
        dist = 1.0 - np.clip(dot / denom, -1.0, 1.0)
        dist = np.where(norms == 0, 1.0, dist)
    else:
        # 平方欧氏距离 = 候选长度² + 查询长度² - 2 × 点积。舍入产生的微小负数归零。
        dist = norms ** 2 + float(q @ q) - 2.0 * dot
        dist = np.maximum(dist, 0.0)

    if ids is None:
        ids = np.asarray([row["id"] for row in rows])
    # lexsort 先按距离排序。距离相等时，ID 小的排在前面。
    order = np.lexsort((ids, dist))[:k]
    return [{**rows[i], "distance": float(dist[i])} for i in order]


def top_k_blocks(rows, target, k, query_unit, matrix, norms, ids, buckets):
    """用连续的矩阵视图计算簇内 Top-K，再从这些候选中取分片 Top-K。"""
    candidates = []
    for bucket in buckets:
        block = slice(bucket.start, bucket.stop)
        candidates.extend(top_k_matrix(rows[block], target, k, query_unit, matrix[block], norms[block], ids=ids[block]))
    return heapq.nsmallest(k, candidates, key=lambda row: (row["distance"], row["id"]))
