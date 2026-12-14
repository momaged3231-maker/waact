"""Vercel serverless entrypoint for the WAACT FastAPI backend.

Vercel's Python runtime imports `app` from api/index.py and serves all
routes through the ASGI interface. The backend package lives in /backend,
so we put it on sys.path first.
"""
import os
import sys

_BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "backend"))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)
os.chdir(_BACKEND_DIR)  # so relative paths (static, sqlite fallback) resolve like local runs

from main import app  # noqa: E402,F401  (FastAPI ASGI application)

# Vercel Python runtime expects `app` to be the ASGI callable.
