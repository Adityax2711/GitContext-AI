"""FastAPI application factory and server entrypoint."""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from gitcontext.server.routes import router


def create_app() -> FastAPI:
    """Create and configure the FastAPI web application."""
    app = FastAPI(
        title="GitContext AI Copilot",
        description="Copilot-style AI coding agent with hybrid RAG, investigation tools, and patch verification",
        version="0.1.0",
    )

    # CORS: explicit origin allow-list (a wildcard origin must never be combined with credentials).
    # Override with CORS_ORIGINS="https://app.example.com,http://localhost:5173"
    default_origins = (
        "http://localhost:5173,http://127.0.0.1:5173,http://localhost:3000,"
        "http://localhost:8000,http://127.0.0.1:8000"
    )
    origins = [o.strip() for o in os.getenv("CORS_ORIGINS", default_origins).split(",") if o.strip()]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Include API router
    app.include_router(router)

    # Check if frontend distribution build exists
    workspace_root = Path.cwd().resolve()
    frontend_dist = workspace_root / "frontend" / "dist"

    if frontend_dist.is_dir():
        dist_root = frontend_dist.resolve()
        app.mount("/assets", StaticFiles(directory=str(dist_root / "assets")), name="assets")

        @app.get("/{full_path:path}")
        async def serve_spa(full_path: str):
            # Don't intercept API routes
            if full_path == "api" or full_path.startswith("api/"):
                raise HTTPException(status_code=404, detail="API route not found")
            file_target = (dist_root / full_path).resolve()
            if file_target.is_relative_to(dist_root) and file_target.is_file():
                return FileResponse(file_target)
            return FileResponse(dist_root / "index.html")

    return app


app = create_app()


def start_server(host: str = "127.0.0.1", port: int = 8000) -> None:
    """Run server with uvicorn."""
    import uvicorn

    uvicorn.run("gitcontext.server.app:app", host=host, port=port, reload=False)


if __name__ == "__main__":
    start_server()
