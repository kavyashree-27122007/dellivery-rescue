"""FastAPI application entrypoint for Dellivery Rescue (API + built React UI)."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from backend.db import SessionLocal, init_db
from backend.routes.eval import router as eval_router
from backend.routes.ops import router as ops_router
from backend.seed import seed_default_brands

load_dotenv()

FRONTEND_DIST = Path(__file__).resolve().parent.parent / "frontend" / "dist"


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Initialize database schema and seed default pilot brand configs."""
    init_db()
    with SessionLocal() as db:
        seed_default_brands(db)
    yield


def create_app() -> FastAPI:
    application = FastAPI(
        title="Dellivery Rescue API",
        version="0.3.0",
        description="AI-powered COD NDR rescue system for Dellivery.",
        lifespan=lifespan,
    )

    # Allow Vite local dev server during development; production serves UI from same origin.
    allowed_origins = [o.strip() for o in os.getenv("CORS_ORIGINS", "http://localhost:5173").split(",") if o.strip()]
    if allowed_origins:
        application.add_middleware(
            CORSMiddleware,
            allow_origins=allowed_origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    application.include_router(eval_router)
    application.include_router(ops_router)

    @application.get("/health", tags=["health"])
    def health() -> dict[str, str]:
        return {"status": "ok"}

    # Serve compiled React frontend from `/` when frontend/dist exists.
    assets_dir = FRONTEND_DIST / "assets"
    if assets_dir.is_dir():
        application.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

    @application.get("/", include_in_schema=False)
    def serve_index() -> FileResponse:
        index_file = FRONTEND_DIST / "index.html"
        if not index_file.is_file():
            raise HTTPException(
                status_code=503,
                detail="Frontend build not found. Run `npm run build` in frontend/.",
            )
        return FileResponse(index_file)

    @application.get("/{full_path:path}", include_in_schema=False)
    def serve_spa_fallback(full_path: str) -> FileResponse:
        if full_path.startswith(("api/", "docs", "openapi.json", "redoc", "health")):
            raise HTTPException(status_code=404, detail="Not Found")
        candidate = (FRONTEND_DIST / full_path).resolve()
        if FRONTEND_DIST.exists() and str(candidate).startswith(str(FRONTEND_DIST.resolve())) and candidate.is_file():
            return FileResponse(candidate)
        index_file = FRONTEND_DIST / "index.html"
        if index_file.is_file():
            return FileResponse(index_file)
        raise HTTPException(status_code=404, detail="Not Found")

    return application


app = create_app()
