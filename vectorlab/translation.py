"""在协调节点上把高亮英文片段翻译成简体中文。"""
import json
import re
from threading import Lock

import numpy as np

from .common import ROOT, Problem, check


# 翻译模型有时会直译论文术语，这里统一成常用的中文表达。
TERMS = (
    ("existing works", "现有的工程", "现有研究"),
    ("microservice", "微观服务", "微服务"),
    ("interaction frequenc", "互动频率", "交互频率"),
    ("node load", "节点负荷", "节点负载"),
    ("industrial inspection use cases", "工业检查使用案例", "工业质检场景"),
    ("dark-field", "暗地", "暗场"),
)


def format_translation(source, translation):
    for term, literal, standard in TERMS:
        if term in source.lower():
            translation = translation.replace(literal, standard)
    return re.sub(r"(?<=[\u3400-\u9fff]),\s*(?=[\u3400-\u9fff])", "，", translation).strip()


class MarianTranslator:
    def __init__(self, folder, *, threads=2):
        from onnxruntime import InferenceSession, SessionOptions
        from tokenizers import Tokenizer

        paths = [folder / filename for filename in (
            "tokenizer.json", "encoder_model_quantized.onnx", "decoder_model_merged_quantized.onnx"
        )]
        if not all(path.is_file() for path in paths):
            raise Problem(503, "请先运行 python -m scripts.prepare_translation 下载译文模型")

        tokenizer = json.loads(paths[0].read_bytes())
        # 导出的模型缺少预编译的字符规范化信息，因此在分词前设置 Unicode 规范化方式。
        tokenizer["normalizer"] = {"type": "NFKC"}
        self.tokenizer = Tokenizer.from_str(json.dumps(tokenizer))
        self.tokenizer.enable_truncation(max_length=511)
        self.language = self.tokenizer.token_to_id(">>cmn_Hans<<")
        self.pad = self.tokenizer.token_to_id("<pad>")
        self.eos = self.tokenizer.token_to_id("</s>")
        options = SessionOptions()
        options.intra_op_num_threads = threads
        options.inter_op_num_threads = 1
        self.encoder = InferenceSession(str(paths[1]), options, providers=["CPUExecutionProvider"])
        self.decoder = InferenceSession(str(paths[2]), options, providers=["CPUExecutionProvider"])
        # 模型用 past_key_values 接收上一轮的注意力缓存，并用 present 返回更新后的缓存。
        self.cache_names = [item.name.removeprefix("present.") for item in self.decoder.get_outputs()[1:]]

    def translate(self, texts):
        tokens = [[self.language, *item.ids] for item in self.tokenizer.encode_batch(texts)]
        input_ids = np.full((len(tokens), max(map(len, tokens))), self.pad, dtype=np.int64)
        for index, row in enumerate(tokens):
            input_ids[index, :len(row)] = row
        mask = (input_ids != self.pad).astype(np.int64)
        hidden, = self.encoder.run(None, {"input_ids": input_ids, "attention_mask": mask})

        next_ids = np.full((len(tokens), 1), self.pad, dtype=np.int64)
        empty = np.empty((len(tokens), 8, 0, 64), dtype=np.float32)
        cache = {f"past_key_values.{name}": empty for name in self.cache_names}
        finished = np.zeros(len(tokens), dtype=bool)
        output = [[] for _ in texts]
        for step in range(min(384, input_ids.shape[1] * 2 + 12)):
            logits, *present = self.decoder.run(None, {
                **cache, "input_ids": next_ids, "encoder_attention_mask": mask,
                "encoder_hidden_states": hidden, "use_cache_branch": np.array([step > 0]),
            })
            scores = logits[:, -1, :]
            scores[:, self.pad] = -np.inf
            prediction = scores.argmax(axis=1)
            finished |= prediction == self.eos
            for index, token in enumerate(prediction):
                if not finished[index]:
                    output[index].append(int(token))
            if finished.all():
                break
            next_ids = np.where(finished, self.eos, prediction)[:, None]
            for name, value in zip(self.cache_names, present):
                # 后续解码沿用第一步计算的编码器注意力缓存。
                if step == 0 or ".decoder." in name:
                    cache[f"past_key_values.{name}"] = value

        return [format_translation(source, translation)
                for source, translation in zip(texts, self.tokenizer.decode_batch(output))]


class PassageTranslation:
    """共用一个翻译模型，给重复出现的片段保留容量有限的译文缓存。"""

    def __init__(self, *, threads=2):
        self.lock = Lock()
        self.model = None
        self.cache = {}
        self.threads = threads

    def handle(self, body):
        texts = body.get("texts")
        check(isinstance(texts, list) and 1 <= len(texts) <= 5, "每次需提交 1–5 条原文")
        check(all(isinstance(text, str) and text.strip() and len(text) <= 4000 for text in texts),
              "每条原文须为 1–4000 个字符的非空文本")
        if not self.lock.acquire(timeout=5):
            raise Problem(503, "译文生成繁忙，请稍后重试")
        try:
            missing = list(dict.fromkeys(text for text in texts if text not in self.cache))
            if missing:
                if self.model is None:
                    self.model = MarianTranslator(ROOT / "models" / "opus-mt-en-zh", threads=self.threads)
                self.cache.update(zip(missing, self.model.translate(missing)))
            result = {"translations": [self.cache[text] for text in texts]}
            while len(self.cache) > 256:
                self.cache.pop(next(iter(self.cache)))
            return result
        finally:
            self.lock.release()
