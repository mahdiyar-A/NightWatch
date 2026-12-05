"""Vercel entry point: the NightWatch ASGI app as a Python function (`app` is the name Vercel looks for).

vercel.json rewrites every path here; the FastAPI app routes it. Serverless mode is the default for this entry:
no background loops, each request finishes the work it starts, and Vercel Cron calls /api/tick every minute."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("NIGHTWATCH_SERVERLESS", "1")
os.environ.setdefault("FIXTURES_DIR", str(ROOT / "fixtures"))

from nightwatch.api import app  # noqa: E402,F401
