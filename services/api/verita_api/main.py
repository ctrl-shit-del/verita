"""Run the API: `uvicorn verita_api.main:app`. Configuration: see verita_api.config."""

from __future__ import annotations

from fastapi import FastAPI

from .app import create_app
from .config import build_settings


def build_app() -> FastAPI:
    return create_app(build_settings())


app = build_app()
