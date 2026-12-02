"""从 PDF 裁取实验图表，用图注和附近的实验段落生成向量。

PDF 文件命名为「来源键.pdf」。来源链接、页码和从左上角计算的裁剪坐标见语料清单。
"""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re

import numpy as np

from vectorlab.paper_vectors import PaperEncoder


def plain(text):
    return " ".join(re.sub(r"(?<=\w)-\s*\n(?=[a-z])", "", text).split())


def blocks(page):
    return [(box[:4], plain(box[4])) for box in page.get_text("blocks") if box[-1] == 0]


def nearby_experiment(doc, page, caption, kind, number):
    stem = r"(?:figures?|figs?\.?)" if kind == "figure" else r"(?:tables?|tabs?\.?)"
    mentions = re.compile(rf"\b{stem}\s*{number}(?!\d)", re.I)
    ranges = re.compile(rf"\b{stem}\s*(\d+)\s*(?:to|through|[-–])\s*(\d+)", re.I)
    caption_head = re.compile(r"^(?:figure|fig\.|table)\s*\d+\s*[.:]", re.I)
    scientific = re.compile(r"\b(?:experiment\w*|evaluat\w*|latency|throughput|accurac\w*|dataset\w*|ablation|compar\w*|result\w*|memory|inference|benchmark\w*|training|scal\w*)\b", re.I)
    words = set(word.lower() for word in re.findall(r"[A-Za-z0-9-]{5,}", caption))
    candidates = []
    for pg in range(max(0, page - 4), min(len(doc), page + 5)):
        for bounds, text in blocks(doc[pg]):
            if not (85 <= len(text) and 22 < bounds[1] < doc[pg].rect.height - 38) or caption_head.match(text):
                continue
            reference = bool(mentions.search(text) or any(int(a) <= number <= int(b) for a, b in ranges.findall(text)))
            evidence = abs(page - pg) <= 2 and len(text) >= 165 and bool(scientific.search(text))
            if not reference and not evidence:
                continue
            overlap = len(words & set(word.lower() for word in re.findall(r"[A-Za-z0-9-]{5,}", text)))
            score = (100 if reference else 0) + min(overlap, 10) * 2 - abs(page - pg) * 7
            candidates.append((score, reference, pg, text))
    if not candidates:
        raise ValueError(f"Experiment context unavailable for {kind} {number} on page {page + 1}")
    _, cited, pg, text = max(candidates, key=lambda item: item[0])
    if len(text) > 1050:
        mention = mentions.search(text)
        if mention and mention.start() > 650:
            start = text.rfind(". ", 0, max(0, mention.start() - 100))
            text = text[start + 2:] if start >= 0 else text
        if len(text) > 1050:
            text = text[:1050].rsplit(" ", 1)[0] + "…"
    return text, pg + 1, "explicit_reference" if cited else "nearby_experiment"


def records_from_pdf(doc, key, source, base, image_dir, pymupdf):
    for kind, number, page_number, bounds in source["items"]:
        page = doc[page_number - 1]
        label = ("Figure" if kind == "figure" else "Table") + f" {number}"
        pattern = re.compile(rf"^{label}\s*[.:]", re.I)
        matches = [text for _, text in blocks(page) if pattern.match(text)]
        if len(matches) != 1:
            raise ValueError(f"{key} PDF p.{page_number}: expected one {label} caption, got {len(matches)}")
        caption = matches[0]
        context, context_page, method = nearby_experiment(doc, page_number - 1, caption, kind, number)
        asset = f"{key}-{kind}-{number}.png"
        clip = pymupdf.Rect(bounds)
        if clip.is_empty or not page.rect.contains(clip):
            raise ValueError(f"Invalid crop coordinates in {asset}")
        # 直接渲染 PDF 上标注的区域，按 180 DPI 裁出原图。
        page.get_pixmap(matrix=pymupdf.Matrix(2.5, 2.5), clip=clip, alpha=False).save(image_dir / asset)
        stable_key = f"{key}/{kind}/{number}"
        # 同一个图表每次导入都得到相同 ID，且浏览器可以精确表示这个整数。
        ident = 2_000_000_000 + int(hashlib.sha256(stable_key.encode()).hexdigest()[:12], 16)
        yield {
            "id": ident, "atlas_collection": "figure", "paper_key": key, "paper_id": source.get("paper_id"),
            **{field: base[field] for field in ("title", "year", "venue", "field", "url")},
            "venue_name": base.get("venue_name", base["venue"]),
            "figure_type": kind, "label": label, "number": number, "page": page_number,
            "pdf_url": f"{source['pdf']}#page={page_number}",
            "caption": caption, "context": context, "context_page": context_page, "context_match": method,
            "image": asset,
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pdf-dir", type=Path, required=True)
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--model", type=Path, default=Path("models/e5-small"))
    args = parser.parse_args()
    import pymupdf

    image_dir = args.data / "figures"
    image_dir.mkdir(parents=True, exist_ok=True)
    sources = json.loads((args.data / "figure-sources.json").read_text())
    paper_rows = {row["id"]: row for row in map(json.loads, (args.data / "papers.jsonl").read_text().splitlines())}
    records, hashes = [], {}
    for key, source in sources.items():
        pdf = args.pdf_dir / f"{key}.pdf"
        hashes[key] = hashlib.sha256(pdf.read_bytes()).hexdigest()
        base = paper_rows[source["paper_id"]] if "paper_id" in source else source
        with pymupdf.open(pdf) as doc:
            records.extend(records_from_pdf(doc, key, source, base, image_dir, pymupdf))
    if len({row["id"] for row in records}) != len(records):
        raise ValueError("Figure identifiers collide")
    texts = [f"{row['caption']}\n{row['context']}\nPaper: {row['title']}" for row in records]
    encoder = PaperEncoder(args.model)
    vectors = np.vstack([encoder.encode(texts[i:i+12], query=False) for i in range(0, len(texts), 12)])
    assert len(records) == len(vectors) and vectors.shape[1] == encoder.dimension
    target = args.data / "figures.jsonl"
    target.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in records), encoding="utf-8")
    vp = args.data / "figure-vectors.npy"
    np.save(vp, vectors, allow_pickle=False)
    proof = {
        "figures_sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
        "vectors_sha256": hashlib.sha256(vp.read_bytes()).hexdigest(),
        "pdf_sha256": hashes, "shape": list(vectors.shape), "papers": len(sources),
        "types": dict(Counter(row["figure_type"] for row in records)),
        "context": dict(Counter(row["context_match"] for row in records)),
        "encoder": "multilingual-e5-small quantized 384-dimensional",
    }
    (args.data / "figure-encoding.json").write_text(json.dumps(proof, ensure_ascii=False, indent=2) + "\n")
    print(f"Prepared {len(records)} experimental figures and tables across {len(sources)} papers: {proof['types']}", flush=True)


if __name__ == "__main__":
    main()
