"""离线编码论文，并生成向量文件和校验清单。"""
import argparse
import hashlib
import json
from pathlib import Path

import numpy as np

from vectorlab.paper_vectors import PaperEncoder, paper_text


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", type=Path, default=Path("data"))
    parser.add_argument("--model", type=Path, default=Path("models/e5-small"))
    parser.add_argument("--batch-size", type=int, default=24)
    args = parser.parse_args()
    if args.batch_size < 1:
        parser.error("batch size must be positive")
    raw = (args.dir / "papers.jsonl").read_bytes()
    rows = [json.loads(line) for line in raw.splitlines() if line.strip()]
    if not rows or len({row["id"] for row in rows}) != len(rows):
        parser.error("paper IDs must be unique and the corpus must contain at least one record")
    encoder = PaperEncoder(args.model)
    # 论文和向量按同样的顺序保存，第 n 行向量对应第 n 篇论文。
    vectors = []
    for i in range(0, len(rows), args.batch_size):
        vectors.extend(encoder.encode([paper_text(row) for row in rows[i:i + args.batch_size]], query=False))
        if (i // args.batch_size) % 10 == 0:
            print(f"Encoded {len(vectors)} / {len(rows)}", flush=True)
    matrix = np.asarray(vectors, dtype=np.float32)
    if not (np.isfinite(matrix).all() and np.allclose(np.linalg.norm(matrix, axis=1), 1, atol=1e-5)):
        raise ValueError("Invalid encoder output")
    # 先完整写入临时文件，再替换正式文件，避免留下半个向量文件。
    vec_path = args.dir / "vectors.npy"
    with vec_path.with_suffix(".part").open("wb") as staged:
        np.save(staged, matrix, allow_pickle=False)
    vec_path.with_suffix(".part").replace(vec_path)
    manifest = {
        "model": "intfloat/multilingual-e5-small",
        "onnx": "Xenova/multilingual-e5-small/onnx/model_quantized.onnx",
        "shape": list(matrix.shape), "dtype": str(matrix.dtype),
        "papers_sha256": hashlib.sha256(raw).hexdigest(),
        "vectors_sha256": hashlib.sha256(vec_path.read_bytes()).hexdigest(),
        "model_sha256": hashlib.sha256((args.model / "model.onnx").read_bytes()).hexdigest(),
        "tokenizer_sha256": hashlib.sha256((args.model / "tokenizer.json").read_bytes()).hexdigest(),
    }
    marker = args.dir / "encoding.json"
    marker.with_suffix(".part").write_text(json.dumps(manifest, indent=2) + "\n")
    marker.with_suffix(".part").replace(marker)
    print(f"Saved {matrix.shape} {matrix.dtype} vectors", flush=True)


if __name__ == "__main__":
    main()
