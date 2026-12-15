"""
Lightweight REST API endpoints for application stage tracking (`core/api_app.py`).
Provides:
  - POST /api/jobs/{job_id}/company-reject
  - POST /api/jobs/{job_id}/add-stage
Backed by `core.db_manager.DBManager`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from core.db_manager import DBManager


def create_api_app(db_path: str | Path = "data/internship_tracker.db") -> Starlette:
    """Create a Starlette ASGI app exposing job outcome and stage tracking endpoints."""
    db = DBManager(db_path)

    async def company_reject(request: Request) -> JSONResponse:
        job_id = int(request.path_params["job_id"])
        try:
            new_outcome = db.toggle_company_rejected(job_id)
        except LookupError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        return JSONResponse({"job_id": job_id, "application_outcome": new_outcome})

    async def add_stage(request: Request) -> JSONResponse:
        job_id = int(request.path_params["job_id"])
        try:
            body: dict[str, Any] = await request.json()
        except Exception:
            body = {}
        note = str(body.get("note", "")).strip()
        if not note:
            return JSONResponse({"error": "note alani zorunludur."}, status_code=400)
        try:
            history = db.add_stage_note(job_id, note)
        except LookupError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"job_id": job_id, "stage_history": history})

    return Starlette(
        routes=[
            Route("/api/jobs/{job_id:int}/company-reject", company_reject, methods=["POST"]),
            Route("/api/jobs/{job_id:int}/add-stage", add_stage, methods=["POST"]),
        ]
    )
