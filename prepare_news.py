"""Prepare the research corpus once, before starting the news cluster."""
import argparse
import json
import os
import re
import tempfile
from itertools import zip_longest
from pathlib import Path

import pyarrow.parquet as pq
import numpy as np
import requests
from sklearn.decomposition import TruncatedSVD
from sklearn.preprocessing import normalize
from threadpoolctl import threadpool_limits

from vectorlab.common import DEFAULT_CONFIG
from vectorlab.news_vectors import MODEL_FILE, make_vectorizer, salient_terms, save_encoder

REVISION = "96beb31d311a8180d4e30e1b50eed0b91a2f1d14"
URL = f"https://huggingface.co/datasets/TriadParty/jevm-news/resolve/{REVISION}/data/holdout.parquet"
NEWS_YEAR = "2026"
SOURCE_TEXT_CAP = 600


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", type=Path, help="Local jevm-news parquet")
    parser.add_argument("--limit", type=int, default=10000)
    parser.add_argument("--restore-model", action="store_true", help="Fit again and validate against the existing corpus")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    args = parser.parse_args()
    cfg = json.loads(args.config.read_text(encoding="utf-8-sig"))
    dim = cfg["dimension"]
    if not cfg.get("news") or args.limit <= dim:
        parser.error("Use a news configuration and a limit greater than dimension")
    folder = args.config.resolve().parent / cfg["data_directory"]
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / "news.jsonl"
    if args.restore_model:
        if not target.is_file():
            parser.error("Restoring a model requires an existing news.jsonl")
    elif target.exists() or (folder / "coordinator.db").exists():
        parser.error("Corpus already prepared. Use a new data_directory for a new snapshot.")
    source = args.input or folder / "holdout.parquet"
    if not args.input and not source.exists():
        with tempfile.NamedTemporaryFile(dir=folder, delete=False) as tmp:
            tmp_path = Path(tmp.name)
        try:
            with requests.get(URL, stream=True, timeout=(15, 90)) as response:
                response.raise_for_status()
                with tmp_path.open("wb") as fp:
                    for chunk in response.iter_content(1024 * 1024):
                        fp.write(chunk)
            pq.ParquetFile(tmp_path)
            os.replace(tmp_path, source)
        finally:
            tmp_path.unlink(missing_ok=True)
    records = []
    columns = ["doc_id", "text", "tau", "f_source"]
    for batch in pq.ParquetFile(source).iter_batches(batch_size=2048, columns=columns):
        for row in batch.to_pylist():
            text = row["text"] or ""
            if row["tau"] is None or str(row["tau"].year) != NEWS_YEAR:
                continue
            # A text at the source cap may have been clipped before publication.
            if len(text) >= SOURCE_TEXT_CAP:
                continue
            records.append({"text": text, "source": str(row["f_source"]), "date": str(row["tau"]),
                            "doc_id": str(row["doc_id"])})
    records.sort(key=lambda row: (row["date"], row["doc_id"]), reverse=True)
    seen = set()
    sample = []
    for row in records:
        key = re.sub(r"\s+", "", row["text"])
        if len(key) < 12 or key in seen:
            continue
        seen.add(key)
        sample.append(row)
        if len(sample) >= args.limit:
            break
    records = list(reversed(sample))
    if len(records) <= dim:
        parser.error("Too few usable 2026 news items for the configured dimension")
    print(f"Fitting text features for {len(records)} items...", flush=True)
    tfidf = make_vectorizer()
    features = tfidf.fit_transform(row["text"] for row in records)
    print(f"Reducing {features.shape[1]} text features to {dim} dimensions...", flush=True)
    with threadpool_limits(limits=2):
        model = TruncatedSVD(dim, n_iter=2, power_iteration_normalizer="none", random_state=42)
        vectors = normalize(model.fit_transform(features))
    terms = tfidf.get_feature_names_out()
    def encoded_rows():
        ident = 0
        for i, (meta, vector) in enumerate(zip(records, vectors)):
            if vector.any():
                ident += 1
                yield {"id": ident, "metadata": {**meta, "terms": salient_terms(features, i, terms)},
                       "vector": vector.astype(float).round(7).tolist()}

    if args.restore_model:
        with target.open(encoding="utf-8") as source_rows:
            for old, new in zip_longest(map(json.loads, source_rows), encoded_rows()):
                if (old is None or new is None or old["id"] != new["id"] or
                        old["metadata"] != new["metadata"] or
                        not np.allclose(old["vector"], new["vector"], rtol=0, atol=2e-6)):
                    parser.error("The fitted model does not match this corpus. Check the source, limit and dependencies.")
        save_encoder(folder / MODEL_FILE, tfidf, model, target)
        print(f"Restored encoder for {target}")
        return

    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=folder, delete=False) as fp:
        staged = Path(fp.name)
        count = 0
        for count, row in enumerate(encoded_rows(), start=1):
            fp.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
    try:
        save_encoder(folder / MODEL_FILE, tfidf, model, staged)
        os.replace(staged, target)
    finally:
        staged.unlink(missing_ok=True)
    print(f"Prepared {count} {NEWS_YEAR} news items and a {dim}-dimensional encoder: {target}")


if __name__ == "__main__":
    main()
