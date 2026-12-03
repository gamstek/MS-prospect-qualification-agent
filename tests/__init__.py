"""Test package for the material customer discovery harness."""

from __future__ import annotations

import os as _os

# The application and Chainlit have separate dotenv loaders. Disable implicit
# credential discovery for both; explicit harness loader tests are unaffected.
_os.environ.setdefault("MCA_SKIP_DOTENV", "1")
_os.environ.setdefault("PYTHON_DOTENV_DISABLED", "1")
