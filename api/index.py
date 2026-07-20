"""Vercel serverless entry point — exposes the FastAPI ASGI app."""

import sys
from pathlib import Path

# Make the project root importable so `app.*` resolves inside the function.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.main import app  # noqa: E402,F401
