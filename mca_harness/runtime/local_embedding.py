"""Pinned multilingual E5 CPU inference. The research process never downloads assets."""

from __future__ import annotations

import hashlib
import logging
import os
from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path
from threading import RLock

from .hybrid_retrieval import EmbeddingProvider

REVISION = "761b726dd34fb83930e26aab4e9ac3899aa1fa78"
FILES = {
    "onnx/model_quantized.onnx": "f80102d3f2a1229f387d3c81909990d8945513e347b0eab049f7de3c6f98c193",
    "tokenizer.json": "0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39",
}
_LOCK = RLock()
_LOG = logging.getLogger(__name__)


def model_directory() -> Path:
    """Locate the ignored weight directory or an explicitly configured local copy."""
    default = Path(__file__).resolve().parents[2] / ".tools/embeddings/multilingual-e5-small"
    return Path(os.environ.get("MCA_E5_DIR") or default)


@lru_cache(maxsize=2)
def _load(root: Path) -> EmbeddingProvider | None:
    try:
        for name, expected in FILES.items():
            digest = hashlib.sha256()
            with (root / Path(name).name).open("rb") as stream:
                for block in iter(lambda: stream.read(1 << 20), b""):
                    digest.update(block)
            if digest.hexdigest() != expected:
                raise ValueError("weight checksum")

        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer

        tokenizer = Tokenizer.from_file(str(root / "tokenizer.json"))
        tokenizer.enable_truncation(max_length=512)
        tokenizer.enable_padding(pad_id=1, pad_token="<pad>")
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        session = ort.InferenceSession(
            str(root / "model_quantized.onnx"), options, providers=["CPUExecutionProvider"]
        )
    except Exception as exc:
        _LOG.warning("E5 unavailable (%s), using local features", type(exc).__name__)
        return None

    def encode(texts: Sequence[str]) -> list[list[float]]:
        """Encode one query followed by passages into masked mean vectors [N, 384]."""
        rows = []
        with _LOCK:
            for start in range(0, len(texts), 8):
                batch = tokenizer.encode_batch(
                    [
                        ("query: " if i == 0 else "passage: ") + texts[i]
                        for i in range(start, min(start + 8, len(texts)))
                    ]
                )
                ids = np.asarray([item.ids for item in batch], dtype=np.int64)
                mask = np.asarray([item.attention_mask for item in batch], dtype=np.int64)
                (hidden,) = session.run(
                    ["last_hidden_state"],
                    {
                        "input_ids": ids,
                        "attention_mask": mask,
                        "token_type_ids": np.zeros_like(ids),
                    },
                )
                if hidden.shape != (*ids.shape, 384) or not np.isfinite(hidden).all():
                    raise ValueError("invalid E5 output")
                pooled = (hidden * mask[..., None].astype(np.float32)).sum(1) / mask.sum(1)[:, None]
                rows.extend(pooled.tolist())
        return rows

    return encode


def local_embedding() -> EmbeddingProvider | None:
    """Load once under concurrent scheduling. Return None for feature-only ranking."""
    if os.getenv("MCA_READ_EMBEDDING", "e5").strip().lower() == "off":
        return None
    with _LOCK:
        return _load(model_directory())
