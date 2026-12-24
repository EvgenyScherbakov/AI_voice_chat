"""FastAPI app: API routers + SPA static serving."""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .auth import load_users, router as auth_router
from .chat import router as chat_router
from .config import settings
from .search_answer import prewarm_cache
from .security import SecurityHeadersMiddleware
from .tts_live import prewarm_fillers
from .voice import router as voice_router

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger(__name__)


def _find_frontend_dist() -> Path | None:
    # Docker layout: /app/static
    # Dev layout: <repo>/frontend/dist
    candidates = [
        Path(__file__).resolve().parents[1] / "static",          # backend/static
        Path(__file__).resolve().parents[2] / "frontend" / "dist", # repo/frontend/dist
        Path.cwd() / "frontend" / "dist",
        Path.cwd() / "static",
    ]
    for p in candidates:
        if p.exists() and (p / "index.html").exists():
            return p
    return None


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Validate users.json on startup so misconfig is obvious.
    try:
        users = load_users()
        logger.info("Loaded %d user(s)", len(users))
    except Exception as e:
        logger.error("%s", e)
        logger.error(
            "Создайте users.json: python backend/scripts/add_user.py "
            "--username demo --password demo123 --name \"Демо-пользователь\" --file data/users.json"
        )
        # Don't crash the whole app; auth endpoints will return clear error.
    if not settings.ai_api_key:
        logger.warning("AI_API_KEY is not set. Chat/voice will return configuration error.")
    if not settings.ai_folder_id:
        logger.warning("AI_FOLDER_ID is not set. Chat/voice will return configuration error.")
    bg_tasks = []
    if settings.ai_api_key and settings.ai_folder_id:
        if settings.fillers_enabled:
            bg_tasks.append(asyncio.create_task(prewarm_fillers()))
        if settings.voice_prewarm:
            bg_tasks.append(asyncio.create_task(prewarm_cache()))
    try:
        yield
    finally:
        for t in bg_tasks:
            t.cancel()
        for t in bg_tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass


app = FastAPI(title="AI-ассистент ЦИК (демо)", version="1.0.0", lifespan=lifespan)
app.add_middleware(SecurityHeadersMiddleware)

# CORS is not needed for same-origin SPA, but keep it tight for local dev.
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        f"https://{settings.domain}",
        f"http://{settings.domain}",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:8080",
        "http://127.0.0.1:8080",
    ],
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization"],
)

app.include_router(auth_router)
app.include_router(chat_router)
app.include_router(voice_router)


@app.get("/api/health")
async def health():
    return {"status": "ok"}


@app.get("/api/config")
async def public_config():
    return {"voice_sample_rate": settings.voice_sample_rate}


# --- Static / SPA ---
FRONTEND_DIST = _find_frontend_dist()

if FRONTEND_DIST:
    assets_dir = FRONTEND_DIST / "assets"
    if assets_dir.exists():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    @app.get("/")
    async def index():
        return FileResponse(str(FRONTEND_DIST / "index.html"))

    @app.get("/{full_path:path}")
    async def spa_fallback(full_path: str, request: Request):
        # Don't hijack API paths
        if full_path.startswith("api/") or full_path == "api":
            return JSONResponse({"detail": "Not found"}, status_code=404)
        # Serve real file if exists (e.g. favicon.svg)
        file_path = (FRONTEND_DIST / full_path).resolve()
        try:
            file_path.relative_to(FRONTEND_DIST.resolve())
        except Exception:
            return FileResponse(str(FRONTEND_DIST / "index.html"))
        if file_path.is_file():
            return FileResponse(str(file_path))
        return FileResponse(str(FRONTEND_DIST / "index.html"))
else:
    logger.warning("Frontend dist not found. API will work, but UI is not served.")

    @app.get("/")
    async def root():
        return {"status": "ok", "message": "UI не собран. Используйте frontend dev server или соберите frontend."}
