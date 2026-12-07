"""IVF-Flat 把分片内的向量分组，查询时先检查中心最接近的几组。"""

MAX_CLUSTERS = 32
DEFAULT_PROBES = 4
PROBE_BATCH_SIZE = 24
PROBE_BATCH_ROUNDS = 5


class InvertedFile:
    def __init__(self, matrix):
        # packed_ids 只在存储层重排行序后设置，记录重排后的行号对应哪个论文 ID。
        self.packed_ids = None
        # 数据很少时只建一组，直接扫描。数据增多时，最多分成 32 组。
        count = min(MAX_CLUSTERS, max(1, len(matrix) // 16))
        if count == 1:
            self.centers = None
            self.buckets = [list(range(len(matrix)))]
            return

        import numpy as np
        from sklearn.cluster import MiniBatchKMeans
        from threadpoolctl import threadpool_limits

        model = MiniBatchKMeans(n_clusters=count, random_state=42, n_init=1, batch_size=1024)
        with threadpool_limits(limits=1):
            labels = model.fit_predict(matrix)
        self.centers = model.cluster_centers_
        norms = np.linalg.norm(self.centers, axis=1)
        self.unit_centers = self.centers / np.where(norms == 0, 1, norms)[:, None]
        # 每个桶对应一个簇。桶里记录的是矩阵行号，精排时再读对应的原始向量。
        self.buckets = [[] for _ in range(count)]
        for position, label in enumerate(labels):
            self.buckets[label].append(position)

    def pack_order(self):
        """返回按簇排列的行号，并将桶指向重排后的连续范围。"""
        order, packed = [], []
        for bucket in self.buckets:
            start = len(order)
            order.extend(bucket)
            packed.append(range(start, len(order)))
        self.buckets = packed
        return order

    def select_buckets(self, target, probes, k, cosine=False, *, eligible=None):
        """按中心距离选择桶。符合筛选的候选不足 K 条时继续探测。"""
        if eligible is not None and not eligible:
            return [], 0
        if self.centers is None:
            positions = self.buckets[0]
            return [positions if eligible is None else [i for i in positions if i in eligible]], 1
        if cosine:
            distances = 1 - (self.unit_centers * target).sum(axis=1)
        else:
            distances = ((self.centers - target) ** 2).sum(axis=1)
        # 用簇中心决定探测顺序。真正的论文距离在选完候选后逐条计算。
        candidates, count = [], 0
        for visited, bucket in enumerate(distances.argsort(kind="stable"), start=1):
            positions = self.buckets[bucket]
            if eligible is not None:
                positions = [i for i in positions if i in eligible]
            if positions:
                candidates.append(positions)
                count += len(positions)
            # 至少尝试 probes 个簇。筛选后不足 K 条时，继续尝试剩余簇。
            if visited >= probes and count >= k:
                break
        return candidates, visited

    def shortlist(self, target, probes, k, cosine=False, *, eligible=None):
        buckets, visited = self.select_buckets(target, probes, k, cosine, eligible=eligible)
        return [position for bucket in buckets for position in bucket], visited
