"""FastAPI の入口。見本の無料版の接客 bot の API を載せる。"""

import logging
import os

from fastapi import FastAPI, Request

from src.bot.admin import router as admin_router
from src.bot.api import router

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")


def create_app() -> FastAPI:
    enable_docs = os.environ.get("ENABLE_API_DOCS") == "1"
    app = FastAPI(
        title="Udondo Bot API",
        version="0.3.0",
        docs_url="/docs" if enable_docs else None,
        redoc_url="/redoc" if enable_docs else None,
        openapi_url="/openapi.json" if enable_docs else None,
    )

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        if not enable_docs:
            response.headers.setdefault("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
        path = request.url.path
        if "/admin" in path or path.endswith("/sessions") or request.method not in ("GET", "HEAD", "OPTIONS"):
            response.headers.setdefault("Cache-Control", "no-store, private")
            response.headers.setdefault("Pragma", "no-cache")
        return response

    app.include_router(router)
    app.include_router(admin_router)
    return app


app = create_app()
