"""Install verified public assets via python -m scripts.install_read_reranker."""

from __future__ import annotations

import logging
from pathlib import Path
from shutil import copyfileobj
from tempfile import NamedTemporaryFile
from urllib.request import urlopen

from mca_harness.runtime.cross_encoder import (
    FILES,
    LICENSE,
    REPOSITORY,
    REVISION,
    file_matches,
    model_directory,
)

_LOG = logging.getLogger(__name__)


def install() -> None:
    """Download only pinned public assets and publish each after SHA-256 verification."""
    root = model_directory()
    root.mkdir(parents=True, exist_ok=True)
    _LOG.info("Model %s at %s, license %s", REPOSITORY, REVISION, LICENSE)
    for name, expected in FILES.items():
        target = root / Path(name).name
        if file_matches(target, expected):
            _LOG.info("Verified %s", name)
            continue
        url = f"https://huggingface.co/{REPOSITORY}/resolve/{REVISION}/{name}"
        with NamedTemporaryFile(dir=root, delete=False) as stream:
            temp = Path(stream.name)
        try:
            with urlopen(url, timeout=180) as response, temp.open("wb") as output:
                copyfileobj(response, output, length=1 << 20)
            if not file_matches(temp, expected):
                raise ValueError(f"SHA-256 mismatch for {name}")
            temp.replace(target)
            _LOG.info("Verified %s", name)
        finally:
            temp.unlink(missing_ok=True)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    install()
