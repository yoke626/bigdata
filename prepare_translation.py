"""Download the pinned English-to-Chinese translation model for offline use."""
import hashlib
from pathlib import Path
from urllib.request import urlopen


MODEL = Path(__file__).resolve().parent / "models" / "opus-mt-en-zh"
SOURCE = "https://huggingface.co/Xenova/opus-mt-en-zh/resolve/046f55aec303cdee3e0318604406d4df20f1e8ea/"
FILES = {
    "tokenizer.json": "d0c7da27056e8f42adce9e76d8e792e5daa64e15f5acd2e7aabf0121877dd4c1",
    "onnx/encoder_model_quantized.onnx": "d3b7912bf6a9bd27e4c074c2df91d4ff3d5b4bc5f7f6c8d7cc9c805c98fbafee",
    "onnx/decoder_model_merged_quantized.onnx": "023be4f841f4c47cd65fffcbaa81c0d99d7f7e0138f7ba0e03fa220a4e688aff",
}


def digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def main():
    MODEL.mkdir(parents=True, exist_ok=True)
    for remote, expected in FILES.items():
        target = MODEL / Path(remote).name
        if target.is_file() and digest(target) == expected:
            continue
        part = target.with_suffix(target.suffix + ".part")
        print(f"Downloading {target.name}", flush=True)
        try:
            with urlopen(SOURCE + remote + "?download=true", timeout=45) as response, part.open("wb") as file:
                while chunk := response.read(1024 * 1024):
                    file.write(chunk)
            if digest(part) != expected:
                raise ValueError(f"SHA-256 mismatch for {remote}")
            part.replace(target)
        finally:
            part.unlink(missing_ok=True)
    print(f"Translation model ready at {MODEL}")


if __name__ == "__main__":
    main()
