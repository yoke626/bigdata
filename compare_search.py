"""Compare the news recommendation API in exact and IVF modes."""
import argparse
from datetime import datetime
import json
import math
from pathlib import Path
import platform
import random
import statistics
import time

from vectorlab.common import DEFAULT_CONFIG, ROOT, Config, rpc
from verify_news import exact_top_five


METHODS = {"exact": None, "ivf-1": 1, "ivf-4": 4, "ivf-8": 8}


def plot(summary, path, records, dimension, queries, repeats):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib import font_manager
    from matplotlib.ticker import PercentFormatter

    font_names = {font.name for font in font_manager.fontManager.ttflist}
    font = next((name for name in ("Microsoft YaHei", "SimHei", "Noto Sans CJK SC")
                 if name in font_names), None)
    if font:
        plt.rcParams["font.family"] = font
    titles = ("Recall@5", "端到端延迟 P95 (ms)", "平均扫描向量数") if font else (
        "Recall@5", "P95 end-to-end latency (ms)", "Mean vectors scanned")
    labels = ["精确全库扫描" if font else "Exact scan", "IVF · 1", "IVF · 4", "IVF · 8"]
    colors = ["#193a67", "#779ddd", "#4278c5", "#235995"]
    fig, axes = plt.subplots(1, 3, figsize=(12, 4.1), sharey=True)
    fig.patch.set_facecolor("#f4f7fb")
    for ax, title, metric, fmt in zip(axes, titles, ("recall", "p95_ms", "scanned"),
                                       (".1%", ".1f", ",.0f")):
        values = [summary[method][metric] for method in METHODS]
        bars = ax.barh(labels, values, color=colors, height=.55, zorder=2)
        ax.set_title(title, loc="left", fontsize=12, pad=12)
        ax.set_facecolor("#f4f7fb")
        ax.set_xlim(0, max(values) * 1.29)
        ax.grid(axis="x", color="#d7e1ef", zorder=0)
        ax.tick_params(axis="both", length=0, labelsize=9, labelcolor="#334664")
        for spine in ax.spines.values():
            spine.set_visible(False)
        ax.bar_label(bars, labels=[format(value, fmt) for value in values], padding=5,
                     fontsize=10, color="#152947")
    axes[0].invert_yaxis()
    axes[0].set_xticks([0, .25, .5, .75, 1])
    axes[0].xaxis.set_major_formatter(PercentFormatter(1, decimals=0))
    fig.suptitle("精确与 IVF 近似检索对比" if font else "Exact vs IVF news retrieval",
                 x=.035, y=.96, ha="left", color="#152947", fontsize=18, weight="bold")
    detail = (f"{records:,} 条快讯 · {dimension} 维 · 每种方式 {queries} 条查询 × {repeats} 轮 · 同一快照、单客户端、预热后"
              if font else f"{records:,} items · {dimension} dim · {queries} queries × {repeats} repeats per method · one warmed client")
    fig.text(.035, .84, detail, fontsize=10, color="#455b78")
    fig.subplots_adjust(top=.68, left=.135, right=.97, bottom=.13, wspace=.22)
    fig.savefig(path, dpi=185, bbox_inches="tight", pad_inches=.24)
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    parser.add_argument("--queries", type=int, default=60)
    parser.add_argument("--repeats", type=int, default=2)
    parser.add_argument("--output", type=Path, default=ROOT / "experiment-results" / "search-comparison")
    args = parser.parse_args()
    cfg = Config(args.config)
    with (cfg.folder / "news.jsonl").open(encoding="utf-8") as source:
        vectors = {row["id"]: row["vector"] for row in map(json.loads, source)}
    status = rpc(cfg.port, "/api/status", timeout=30)
    if status["count"] != len(vectors) or status["pending"] or not all(n["ready"] for n in status["nodes"]):
        parser.error("The initial news corpus and both ready data nodes are required")
    if not 1 <= args.queries <= len(vectors) or args.repeats < 1 or len(vectors) < 6:
        parser.error("Use positive query and repeat counts and at least six news records")

    def search(ident, probe):
        body = {"id": ident} if probe is None else {"id": ident, "mode": "ivf", "nprobe": probe}
        started = time.perf_counter()
        result = rpc(cfg.port, "/api/news/related", body, timeout=40)
        latency = (time.perf_counter() - started) * 1000
        if result["revision"] != status["revision"] or any(route["replica"] for route in result["routes"]):
            raise SystemExit("The revision or serving nodes changed during the benchmark")
        return {"ms": latency, "ids": [row["id"] for row in result["rows"]],
                "scanned": sum(route["scanned"] for route in result["routes"])}

    randomizer = random.Random(42)
    queries = randomizer.sample(sorted(vectors), args.queries)
    print("Computing single-process, full-corpus ground truth", flush=True)
    truth = {ident: exact_top_five(vectors, ident) for ident in queries}
    for probe in METHODS.values():
        search(queries[0], probe)
    results = {method: [] for method in METHODS}
    for number in range(1, args.repeats + 1):
        for ident in queries:
            for method in randomizer.sample(list(METHODS), len(METHODS)):
                row = search(ident, METHODS[method])
                actual = row["ids"]
                expected = truth[ident]
                if method == "exact" and actual != expected:
                    raise SystemExit(f"Exact search did not match the ground truth for {ident}")
                row.update(id=ident, repeat=number, recall=len(set(actual) & set(expected)) / 5)
                results[method].append(row)
        print(f"Completed repeat {number}/{args.repeats}", flush=True)

    summary = {}
    for method, rows in results.items():
        times = sorted(row["ms"] for row in rows)
        summary[method] = {"recall": statistics.mean(row["recall"] for row in rows),
                           "p50_ms": statistics.median(times), "p95_ms": times[math.ceil(len(times)*.95)-1],
                           "scanned": statistics.mean(row["scanned"] for row in rows)}
        print(method, summary[method], flush=True)
    report = {"date": datetime.now().astimezone().isoformat(), "platform": platform.platform(),
              "python": platform.python_version(), "revision": status["revision"], "records": len(vectors),
              "dimension": cfg.dim, "nprobe": METHODS, "seed": 42, "query_count": args.queries,
              "repeats": args.repeats, "truth": truth, "summary": summary, "results": results}
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "results.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    plot(summary, args.output / "comparison.png", len(vectors), cfg.dim, args.queries, args.repeats)


if __name__ == "__main__":
    main()
