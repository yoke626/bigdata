"""根据实测数据绘制 IVF 对比图和精确检索的并发吞吐曲线。"""
import argparse
import json
import os
from pathlib import Path
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, nargs="?", default=Path("results/verification.json"))
    parser.add_argument("--output", type=Path, default=Path("results/performance.png"))
    args = parser.parse_args()
    record = json.loads(args.input.read_text())
    with tempfile.TemporaryDirectory(prefix="atlas-plot-") as cfg:
        os.environ.setdefault("MPLCONFIGDIR", cfg)
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt

        plt.rcParams.update({"font.size": 10, "axes.spines.top": False, "axes.spines.right": False,
                             "axes.labelcolor": "#162c54", "text.color": "#162c54"})
        fig, (recall, latency, throughput) = plt.subplots(1, 3, figsize=(12.5, 4.2), layout="constrained")
        exact, *ivf = record["retrieval"]
        nprobes = [m["nprobe"] for m in ivf]
        recall.plot(nprobes, [m["recall"] * 100 for m in ivf], "o-", linewidth=2.6,
                    color="#1a55df", label="IVF")
        recall.axhline(100, color="#536583", linestyle="--", label="Exact baseline")
        recall.set(xlabel="nprobe", ylabel="Recall@5 (%)", title="Recall vs. number of probes", xticks=nprobes)
        recall.set_ylim(0, 105)
        recall.legend(frameon=False, loc="lower right")
        delays = [m["p95_ms"] for m in ivf]
        latency.plot(nprobes, delays, "o-", linewidth=2.6, color="#ab572b", label="IVF")
        latency.axhline(exact["p95_ms"], color="#536583", linestyle="--", label="Exact baseline")
        latency.set(xlabel="nprobe", ylabel="P95 round-trip latency (ms)", title="Latency vs. number of probes",
                    xticks=nprobes, ylim=(0, 1.22 * max([exact["p95_ms"], *delays])))
        latency.legend(frameon=False, loc="lower right")
        clients = [m["clients"] for m in record["concurrency"]]
        qps = [m["qps"] for m in record["concurrency"]]
        throughput.plot(clients, qps, "o-", linewidth=2.6, color="#13805c")
        throughput.set(xlabel="Concurrent clients", ylabel="Throughput (queries/s)",
                       title="Exact retrieval throughput", xticks=clients, ylim=(0, 1.2 * max(qps)))
        for ax in (recall, latency, throughput):
            ax.grid(axis="y", color="#dfe9f8")
            ax.set_axisbelow(True)
        fig.suptitle(
            f"Vector Atlas  |  {record['corpus_size']:,} papers · {record['query_count']} queries × {record['repeats']} runs · warmed"
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(args.output, dpi=180, facecolor="white")


if __name__ == "__main__":
    main()
