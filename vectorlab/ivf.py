"""Deterministic per-shard IVF-Flat candidate selection."""

MAX_CLUSTERS = 32
DEFAULT_PROBES = 4


class InvertedFile:
    def __init__(self, vectors):
        count = min(MAX_CLUSTERS, max(1, len(vectors) // 16))
        if count == 1:
            self.centers = None
            self.buckets = [list(range(len(vectors)))]
            return

        import numpy as np
        from sklearn.cluster import MiniBatchKMeans
        from threadpoolctl import threadpool_limits

        matrix = np.asarray(vectors, dtype=np.float64)
        model = MiniBatchKMeans(n_clusters=count, random_state=42, n_init=1, batch_size=1024)
        with threadpool_limits(limits=1):
            labels = model.fit_predict(matrix)
        self.centers = model.cluster_centers_
        norms = np.linalg.norm(self.centers, axis=1)
        self.unit_centers = self.centers / np.where(norms == 0, 1, norms)[:, None]
        self.buckets = [[] for _ in range(count)]
        for position, label in enumerate(labels):
            self.buckets[label].append(position)

    def shortlist(self, target, probes, k, cosine=False):
        if self.centers is None:
            return self.buckets[0], 1
        distances = 1 - (self.unit_centers * target).sum(axis=1) if cosine else ((self.centers - target) ** 2).sum(axis=1)
        candidates = []
        for visited, bucket in enumerate(distances.argsort(kind="stable"), start=1):
            candidates.extend(self.buckets[bucket])
            if visited >= probes and len(candidates) >= k:
                break
        return candidates, visited
