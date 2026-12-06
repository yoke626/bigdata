"""在本机 CPU 上把论文和查询编码为 384 维向量。"""
from pathlib import Path

import numpy as np


class PaperEncoder:
    """论文、图表、原文摘录和查询共用 E5 模型。"""
    dimension = 384

    def __init__(self, folder: Path, *, threads: int = 4):
        from onnxruntime import InferenceSession, SessionOptions, disable_telemetry_events
        from tokenizers import Tokenizer

        model = folder / "model.onnx"
        tokenizer = folder / "tokenizer.json"
        if not model.is_file() or not tokenizer.is_file():
            raise FileNotFoundError(f"Model files not found under {folder}")
        disable_telemetry_events()
        self.tokenizer = Tokenizer.from_file(str(tokenizer))
        self.tokenizer.enable_truncation(max_length=512)
        self.tokenizer.enable_padding()
        options = SessionOptions()
        options.intra_op_num_threads = threads
        options.inter_op_num_threads = 1
        self.session = InferenceSession(str(model), options, providers=["CPUExecutionProvider"])
        self.inputs = [item.name for item in self.session.get_inputs()]

    def encode(self, texts, *, query):
        """逐词元编码后取平均，再把每条向量的长度缩放为 1。"""
        # E5 用此前缀区分用户问题和待检索的内容。
        prefix = "query: " if query else "passage: "
        tokens = self.tokenizer.encode_batch([prefix + text for text in texts])
        arrays = {
            "input_ids": np.asarray([t.ids for t in tokens], dtype=np.int64),
            "attention_mask": np.asarray([t.attention_mask for t in tokens], dtype=np.int64),
            "token_type_ids": np.asarray([t.type_ids for t in tokens], dtype=np.int64),
        }
        token_vectors = self.session.run(None, {key: arrays[key] for key in self.inputs})[0]
        # 批量编码时，短文本会补空位。求平均时用掩码排除这些空位。
        mask = arrays["attention_mask"].astype(np.float32)[..., None]
        pooled = (token_vectors * mask).sum(axis=1) / mask.sum(axis=1)
        normalized = pooled / np.maximum(np.linalg.norm(pooled, axis=1, keepdims=True), 1e-12)
        return normalized.astype(np.float32)


def paper_text(metadata):
    """标题和摘要拼接后，一篇论文只编码一次。"""
    return metadata["title"].strip() + "\n" + metadata["abstract"].strip()
