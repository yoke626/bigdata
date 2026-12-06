"""Build the supplement from a pinned public arXiv metadata snapshot."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re

from collect_papers import normalize_title


ROOT = Path(__file__).resolve().parent
REVISION = "7576b7717c7a9b8b0f1f9113e3b9c7ea6166c5b6"
SOURCE = f"https://huggingface.co/datasets/TheDima/arxiv-cs-2022-2026/resolve/{REVISION}/test.jsonl"
SHA256 = "b879f8119b6d56f4ec22ea05eb977b5271152068090cb4171255ade9dd98d96d"
FIELDS = {
    "cs.LG": "机器学习", "cs.AI": "机器学习", "cs.CL": "自然语言处理", "cs.CV": "计算机视觉",
    **dict.fromkeys(("cs.DB", "cs.DC", "cs.OS", "cs.NI", "cs.DS", "cs.IR", "cs.AR", "cs.PF", "cs.SE"), "系统与数据库"),
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--dir", type=Path, default=ROOT / "data" / "arxiv")
    parser.add_argument("--per-field", type=int, default=3000)
    args = parser.parse_args()
    if args.per_field < 1:
        parser.error("字段配额须为正整数")
    with args.snapshot.open("rb") as file:
        if hashlib.file_digest(file, "sha256").hexdigest() != SHA256:
            parser.error("arXiv 快照与固定版本的 SHA-256 不一致")

    titles = {normalize_title(json.loads(line)["title"])
              for line in (ROOT / "data" / "papers.jsonl").read_bytes().splitlines()}
    ids = set()
    candidates = []
    with args.snapshot.open("rb") as file:
        for line in file:
            item = json.loads(line)
            field = FIELDS.get(item["primary_category"])
            if field and "2025-01-01" <= item["published"][:10] <= "2026-07-31":
                candidates.append((item["published"], item["id"], field, item))

    counts = Counter()
    papers = []
    for _, _, field, item in sorted(candidates, key=lambda row: row[:2], reverse=True):
        if counts[field] >= args.per_field:
            continue
        arxiv_id = item["id"].rsplit("/", 1)[-1]
        if not re.fullmatch(r"\d{4}\.\d{5}", arxiv_id) or arxiv_id in ids:
            continue
        title = " ".join(item["title"].split())
        abstract = " ".join(item["summary"].split())
        key = normalize_title(title)
        if len(title) < 12 or len(abstract) < 160 or key in titles:
            continue
        ids.add(arxiv_id)
        titles.add(key)
        counts[field] += 1
        papers.append({
            "id": 1_000_000_000 + int(arxiv_id.replace(".", "")), "arxiv_id": arxiv_id,
            "title": title, "abstract": abstract, "authors": [author["name"] for author in item["authors"]],
            "year": int(item["published"][:4]), "publication_date": item["published"][:10], "field": field,
            "venue": "arXiv", "venue_name": "arXiv 预印本", "venue_type": "preprint",
            "category": item["primary_category"], "url": f"https://arxiv.org/abs/{arxiv_id}",
        })
    if any(counts[field] != args.per_field for field in set(FIELDS.values())):
        raise ValueError(f"该快照不足以满足方向配额 {counts}")

    args.dir.mkdir(parents=True, exist_ok=True)
    (args.dir / "papers.jsonl").write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in papers),
                                          encoding="utf-8", newline="\n")
    manifest = {"source": SOURCE, "snapshot_sha256": SHA256, "published_from": min(p["publication_date"] for p in papers),
                "published_through": max(p["publication_date"] for p in papers), "selected_count": len(papers),
                "fields": dict(counts), "years": dict(Counter(p["year"] for p in papers))}
    (args.dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Saved {len(papers)} distinct arXiv papers", flush=True)


if __name__ == "__main__":
    main()
