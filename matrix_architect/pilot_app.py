"""Minimal compile service for the hello pilot: the compiler and the opt-in gateway only.

Run with ``uvicorn matrix_architect.pilot_app:app --host 127.0.0.1``. It starts
no planner, job store or model provider.
"""

from __future__ import annotations

from fastapi import FastAPI

from .api.pilot_gateway import install
from .api.routes_compile import router

app = FastAPI(title="Matrix Architect compile pilot")
app.include_router(router, prefix="/v2")
PILOT_ENABLED = install(app)


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "pilot": PILOT_ENABLED}
