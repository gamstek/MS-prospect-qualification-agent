"""Explicitly fetch public E5 assets. Never invoked during research."""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.request import urlopen

from mca_harness.runtime.local_embedding import FILES, REVISION, model_directory


def install() -> None:
    """Install pinned weights atomically per file, refusing corrupt downloads."""
    root = model_directory()
    root.mkdir(parents=True, exist_ok=True)
    for name, expected in FILES.items():
        target = root / Path(name).name
        if target.exists() and hashlib.sha256(target.read_bytes()).hexdigest() == expected:
            continue
        url = f"https://huggingface.co/Xenova/multilingual-e5-small/resolve/{REVISION}/{name}"
        digest = hashlib.sha256()
        with NamedTemporaryFile(dir=root, delete=False) as stream:
            temp = Path(stream.name)
        try:
            with urlopen(url, timeout=180) as response, temp.open("wb") as output:
                for block in iter(lambda: response.read(1 << 20), b""):
                    digest.update(block)
                    output.write(block)
            if digest.hexdigest() != expected:
                raise ValueError(f"SHA-256 mismatch for {name}")
            temp.replace(target)
            logging.info("Verified %s", name)
        finally:
            temp.unlink(missing_ok=True)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    install()
