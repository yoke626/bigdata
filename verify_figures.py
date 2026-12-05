"""核对图表页码、原图、分布式排名和停机后的副本读取。"""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

from vectorlab.common import Config, ROOT, rpc, shard_for
from verify_papers import wait_for


CASES = [
    ("OdinANN sustained insert performance on SIFT100M, P50 P90 and P99 search latency", {},
     "odinann-figure-6.png"),
    ("FlashAttention-3 在 H100 上的 FP16 BF16 前向速度与序列长度", {"figure_type": "figure"},
     "flash3-figure-5.png"),
    ("Memory-R1 消融实验：移除 Memory Manager 和 Answer Agent 的影响", {"year": 2026},
     "memoryr1-figure-5.png"),
    ("Segment Anything zero-shot edge detection BSDS500 ODS OIS", {"figure_type": "table", "venue": "ICCV"},
     "sam-table-3.png"),
    ("Video-MME MLLM accuracy on short medium long videos with and without subtitles", {"figure_type": "table"},
     "videomme-table-4.png"),
    ("QLoRA 4-bit NF4 versus FP4 GLUE and Super-NaturalInstructions", {"figure_type": "table"},
     "qlora-table-3.png"),
    ("DUSt3R monocular depth estimation comparison across benchmarks", {"venue": "CVPR"},
     "dust3r-table-2.png"),
]


def original_crop(port, folder, record, opener):
    name = record["image"]
    with opener.open(f"http://127.0.0.1:{port}/figures/{name}", timeout=5) as response:
        payload = response.read()
        assert response.headers.get_content_type() == "image/png"
    assert payload.startswith(b"\x89PNG\r\n\x1a\n") and payload == (folder / name).read_bytes()


def verify_sources(search, strategy):
    routes = {route["shard"]: route for route in search["routes"]}
    for row in search["rows"]:
        route = routes[shard_for(row["id"], strategy)]
        assert row["source"] == {key: route[key] for key in ("shard", "node", "replica")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / "paper-cluster.json")
    parser.add_argument("--previous-paper-results", type=Path)
    parser.add_argument("--output", type=Path, default=ROOT / "results" / "figure-verification.json")
    args = parser.parse_args()
    cfg = Config(args.config)
    rows = {r["id"]: r for r in map(json.loads, (cfg.paper_data / "figures.jsonl").read_text().splitlines())}
    opener = build_opener(ProxyHandler({}))

    def request(path, body=None):
        return rpc(cfg.port, path, body, timeout=18)

    initial = wait_for(request, lambda state: state.get("figure_count") == len(rows)
                       and all(node["ready"] for node in state["nodes"]))
    figures = request("/api/figures/catalog")
    papers = request("/api/papers/catalog")
    assert figures["count"] == len(rows)
    assert papers["count"] == initial["count"]
    for row in rows.values():
        assert row["caption"].startswith(row["label"])
        assert row["pdf_url"].endswith("#page=" + str(row["page"]))
        assert row["context"] and 0 < abs(row["page"] - row["context_page"]) + 1 <= 5
        original_crop(cfg.port, cfg.paper_data / "figures", row, opener)

    examples = []
    for query, filters, expected in CASES:
        search = request("/api/figures/search", {"query": query, "filters": filters, "verify": True})
        hits = [r["metadata"] for r in search["rows"]]
        eligible = sum(all(row[field] == value for field, value in filters.items()) for row in rows.values())
        assert len(hits) == min(5, eligible) and search["verification"]["ordered_match"]
        assert all(row["id"] in rows for row in search["rows"])
        assert all(all(row[key] == value for key, value in filters.items()) for row in hits)
        rank = [r["image"] for r in hits].index(expected) + 1
        print(f"#{rank} {expected}", flush=True)
        examples.append({"query": query, "filters": filters, "target": expected, "target_rank": rank,
                         "found": [row["image"] for row in hits], "routes": search["routes"]})

    original = {"queries": 0}
    if args.previous_paper_results:
        baseline = json.loads(args.previous_paper_results.read_text())
        fixtures = json.loads((cfg.paper_data / "queries.json").read_text())
        for fixture in fixtures:
            search = request("/api/papers/search", {"query": fixture["query"], "filters": fixture["filters"], "verify": True})
            assert [row["id"] for row in search["rows"]] == baseline[fixture["id"]]
        original = {"queries": len(fixtures), "previous_and_current_top5_match": True}

    body = {"query": CASES[0][0], "verify": True}
    before = request("/api/figures/search", body)
    verify_sources(before, cfg.shard_strategy)
    try:
        request("/api/nodes/1/stop", {})
        wait_for(request, lambda status: not status["nodes"][0]["online"])
        failover = request("/api/figures/search", body)
        assert any(route["replica"] for route in failover["routes"])
        verify_sources(failover, cfg.shard_strategy)
        assert [{key: value for key, value in row.items() if key != "source"} for row in failover["rows"]] == [
            {key: value for key, value in row.items() if key != "source"} for row in before["rows"]
        ]
    finally:
        request("/api/nodes/1/start", {})
    wait_for(request, lambda state: all(node["ready"] for node in state["nodes"]))
    recovered = request("/api/figures/search", body)
    verify_sources(recovered, cfg.shard_strategy)
    assert recovered["rows"] == before["rows"] and not any(route["replica"] for route in recovered["routes"])

    report = {"recorded_at": datetime.now(timezone.utc).isoformat(),
              "papers": papers["count"], "figure_catalog": figures, "assets_verified": len(rows),
              "paper_compatibility": original, "query_examples": examples,
              "routes": {"healthy": before["routes"], "failover": failover["routes"], "recovered": recovered["routes"]}}
    args.output.parent.mkdir(exist_ok=True, parents=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(f"Verified {len(rows)} real crops, both collections, and replica failover.", flush=True)


if __name__ == "__main__":
    main()
