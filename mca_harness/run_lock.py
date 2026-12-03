"""Process-owned lock shared by CLI commands that write a batch."""

from __future__ import annotations

import errno
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .errors import InputError, McaError


class RunBusy(McaError):
    code = "E_RUN_BUSY"


@contextmanager
def lock_run_dir(run_dir: str | Path) -> Iterator[None]:
    path = Path(run_dir).resolve()
    if not (path / "ledger.sqlite").is_file():
        raise InputError(f"无效的批次目录（缺少 ledger.sqlite）：{path}")

    # Keep the file in place: deleting it could let contenders lock different files.
    with (path / ".mca-run.lock").open("a+b") as lock_file:
        fd = lock_file.fileno()
        if os.name == "nt":
            import msvcrt

            # Windows allows locking a byte beyond EOF; nothing needs to be written.
            lock_file.seek(0)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                # The CRT usually exposes only errno (EACCES for ERROR_LOCK_VIOLATION).
                winerror = getattr(exc, "winerror", None)
                contention = winerror == 33 if winerror is not None else exc.errno == errno.EACCES
                if not contention:
                    raise
                raise RunBusy("批次正在运行", detail={"run_dir": str(path)}) from exc
            try:
                yield
            finally:
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK):
                    raise
                raise RunBusy("批次正在运行", detail={"run_dir": str(path)}) from exc
            yield
