"""Minimal, dependency-free ``.env`` loader.

The harness intentionally keeps runtime dependencies to the standard library,
so this is a deliberately small subset of dotenv syntax:

* ``KEY=VALUE``; surrounding single/double quotes are removed;
* blank lines and full-line ``#`` comments are ignored;
* an optional ``export `` prefix is accepted;
* values are not expanded (no ``${VAR}`` interpolation);
* existing process environment wins unless ``override=True``.

Only the CLI entry point calls :func:`load_dotenv`; tests and embedding hosts
therefore do not accidentally pick up local credentials.  Embedders can call it
explicitly.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Mapping

_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def parse_dotenv(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not _KEY_RE.match(key):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        values[key] = value
    return values


def default_dotenv_paths() -> list[Path]:
    explicit = os.environ.get("MCA_ENV_FILE", "").strip()
    if explicit:
        return [Path(explicit).expanduser()]
    paths = [Path.cwd() / ".env"]
    # repo root when running from a source checkout (mca_harness/env.py -> ..)
    paths.append(Path(__file__).resolve().parents[1] / ".env")
    unique: list[Path] = []
    for path in paths:
        if path not in unique:
            unique.append(path)
    return unique


def load_dotenv(path: str | Path | None = None, *, override: bool = False) -> dict[str, str]:
    """Load a dotenv file into ``os.environ``; returns the parsed values.

    Implicit discovery (``path=None``) is disabled when ``MCA_SKIP_DOTENV`` is
    truthy.  The test package sets this flag so unit tests never pick up a
    developer's real API credentials or make billable network calls.
    """
    if path is None and os.environ.get("MCA_SKIP_DOTENV", "").strip().lower() in {
            "1", "true", "yes", "on"}:
        return {}
    candidates = [Path(path)] if path is not None else default_dotenv_paths()
    loaded: dict[str, str] = {}
    for candidate in candidates:
        try:
            text = candidate.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError):
            continue
        values = parse_dotenv(text)
        for key, value in values.items():
            if override or key not in os.environ:
                os.environ[key] = value
                loaded[key] = value
    return loaded


def llm_credentials() -> Mapping[str, str]:
    """Read-only snapshot of the planner environment (no secrets logged)."""
    return {
        "base_url": os.environ.get("MCA_LLM_BASE_URL", "").strip(),
        "model": os.environ.get("MCA_LLM_MODEL", "").strip(),
        "api_key_set": str(bool(os.environ.get("MCA_LLM_API_KEY", "").strip())).lower(),
    }


__all__ = ["default_dotenv_paths", "llm_credentials", "load_dotenv", "parse_dotenv"]
