"""Score and rank candidates for both local and distributed search."""
import heapq
import math


def unit_vector(vector):
    norm = math.hypot(*vector)
    return [value / norm for value in vector]


def top_k(rows, target, k, query_unit=None):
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
