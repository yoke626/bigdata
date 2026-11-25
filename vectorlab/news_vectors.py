"""Fit-compatible text encoding for individual news items."""
import hashlib
import os
import tempfile
from pathlib import Path


MODEL_FILE = "news-encoder.npz"


def make_vectorizer(vocabulary=None):
    import numpy as np
    from sklearn.feature_extraction.text import TfidfVectorizer

    return TfidfVectorizer(analyzer="char", ngram_range=(2, 3), min_df=2, dtype=np.float32,
                           max_features=24000, sublinear_tf=True, vocabulary=vocabulary)


def salient_terms(features, row_index, terms):
    start, end = features.indptr[row_index:row_index + 2]
    indices = features.indices[start:end]
    weights = features.data[start:end]
    return terms[indices[weights.argsort()[-16:][::-1]]].tolist()


def corpus_digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def save_encoder(path, vectorizer, projection, corpus):
    import numpy as np

    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        tmp = Path(handle.name)
    try:
        with tmp.open("wb") as handle:
            np.savez_compressed(handle, terms=vectorizer.get_feature_names_out().astype(str),
                                idf=vectorizer.idf_, components=projection.components_,
                                corpus_hash=corpus_digest(corpus))
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


class NewsEncoder:
    def __init__(self, folder, dimension):
        import numpy as np

        with np.load(folder / MODEL_FILE, allow_pickle=False) as archive:
            self.terms = archive["terms"]
            self.components = archive["components"]
            self.vectorizer = make_vectorizer({term: pos for pos, term in enumerate(self.terms.tolist())})
            self.vectorizer.idf_ = archive["idf"]
            if (self.components.shape != (dimension, len(self.terms)) or
                    archive["corpus_hash"].item() != corpus_digest(folder / "news.jsonl")):
                raise ValueError("News encoder and corpus do not match")

    def encode(self, text):
        from sklearn.preprocessing import normalize

        features = self.vectorizer.transform([text])
        vector = normalize(features @ self.components.T)[0].astype(float).round(7).tolist()
        return vector, salient_terms(features, 0, self.terms)
