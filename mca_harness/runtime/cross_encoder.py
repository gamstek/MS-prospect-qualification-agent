"""CPU-only inference for a pinned multilingual query-document classifier."""

from __future__ import annotations

import hashlib
import logging
import os
from collections.abc import Callable, Sequence
from functools import lru_cache
from pathlib import Path
from threading import Lock

REPOSITORY = "cross-encoder/mmarco-mMiniLMv2-L12-H384-v1"
REVISION = "1427fd652930e4ba29e8149678df786c240d8825"
LICENSE = "apache-2.0"
MODEL_FILE = "onnx/model_quint8_avx2.onnx"
FILES = {
    MODEL_FILE: "6c2513767fb63d008a4377bef7a7a3555433d9436342bb53e35a3a72ffc52d4b",
    "tokenizer.json": "62c24cdc13d4c9952d63718d6c9fa4c287974249e16b7ade6d5a85e7bbb75626",
}
MAX_PAIRS = 8
_MAX_TOKENS = 256
_MAX_CHARS = 4096
_LOG = logging.getLogger(__name__)
_LOAD_LOCK = Lock()

CrossEncoder = Callable[[str, Sequence[str]], Sequence[float]]


def model_directory() -> Path:
    """Return the Git-ignored directory for the pinned model."""
    return Path(__file__).resolve().parents[2] / ".tools/reranker"


def file_matches(path: Path, expected: str) -> bool:
    """Verify a pinned asset without loading it into memory."""
    if not path.is_file():
        return False
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest() == expected


@lru_cache(maxsize=1)
def _load(root: Path) -> CrossEncoder | None:
    try:
        for name, digest in FILES.items():
            if not file_matches(root / Path(name).name, digest):
                raise ValueError("missing or invalid reranker asset")

        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer

        tokenizer = Tokenizer.from_file(str(root / "tokenizer.json"))
        tokenizer.enable_truncation(max_length=_MAX_TOKENS)
        tokenizer.enable_padding(pad_id=1, pad_token="<pad>")
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        session = ort.InferenceSession(
            str(root / Path(MODEL_FILE).name), options, providers=["CPUExecutionProvider"]
        )
        inputs = {entry.name for entry in session.get_inputs()}
        if inputs not in (
            {"input_ids", "attention_mask"},
            {"input_ids", "attention_mask", "token_type_ids"},
        ):
            raise ValueError("unexpected classifier inputs")
    except Exception as exc:  # noqa: BLE001 - ONNX and tokenizer errors vary by backend.
        _LOG.warning("Read reranker unavailable (%s)", type(exc).__name__)
        return None

    inference_lock = Lock()

    def score(query: str, documents: Sequence[str]) -> list[float]:
        """Return one relevance logit per pair using joint attention."""
        if not 1 <= len(documents) <= MAX_PAIRS:
            raise ValueError("invalid reranker batch size")
        with inference_lock:
            batch = tokenizer.encode_batch(
                [(query[:_MAX_CHARS], doc[:_MAX_CHARS]) for doc in documents]
            )
            data = {
                "input_ids": np.asarray([row.ids for row in batch], dtype=np.int64),
                "attention_mask": np.asarray([row.attention_mask for row in batch], dtype=np.int64),
                "token_type_ids": np.asarray([row.type_ids for row in batch], dtype=np.int64),
            }
            (logits,) = session.run(["logits"], {name: data[name] for name in inputs})
        if logits.shape != (len(documents), 1) or not np.isfinite(logits).all():
            raise ValueError("invalid reranker logits")
        return logits[:, 0].tolist()

    return score


def reranker_enabled() -> bool:
    """Enable document reranking only on explicit opt-in."""
    return os.getenv("MCA_READ_RERANKER", "").strip().lower() == "on"


def local_cross_encoder() -> CrossEncoder | None:
    """Load verified local assets once per process."""
    with _LOAD_LOCK:
        return _load(model_directory())
