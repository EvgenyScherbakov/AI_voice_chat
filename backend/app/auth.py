"""Authentication: users.json, JWT cookie session, login/logout/me endpoints."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional

import bcrypt
import jwt
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from .config import settings
from .security import check_origin, client_ip, login_limiter

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth", tags=["auth"])

COOKIE_NAME = "session"
ALGO = "HS256"
SESSION_TTL_HOURS = 12


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=256)


class UserPublic(BaseModel):
    username: str
    display_name: str


def _users_path() -> Path:
    # Resolve relative to project root (cwd) but also support absolute.
    p = Path(settings.users_file)
    if not p.is_absolute():
        # when running from repo root
        cand = Path.cwd() / p
        if cand.exists():
            return cand
        # when running inside backend/
        cand2 = Path.cwd().parent / p
        if cand2.exists():
            return cand2
    return p


def load_users() -> Dict[str, Dict[str, Any]]:
    path = _users_path()
    if not path.exists():
        msg = (
            f"Файл пользователей не найден: {path}. "
            "Создайте пользователя командой: "
            "python backend/scripts/add_user.py --username demo --password demo123 --name \"Демо-пользователь\" --file data/users.json"
        )
        logger.error(msg)
        raise RuntimeError(msg)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        raise RuntimeError(f"Не удалось прочитать users.json: {e}") from e
    if not isinstance(data, list):
        raise RuntimeError("users.json должен содержать список пользователей")
    users: Dict[str, Dict[str, Any]] = {}
    for item in data:
        if not isinstance(item, dict) or "username" not in item or "password_hash" not in item:
            raise RuntimeError("Некорректная запись в users.json")
        users[str(item["username"]).lower()] = item
    return users


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))
    except Exception:
        return False


def create_token(username: str, display_name: str) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": username,
        "name": display_name,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(hours=SESSION_TTL_HOURS)).timestamp()),
    }
    return jwt.encode(payload, settings.session_secret, algorithm=ALGO)


def decode_token(token: str) -> Optional[Dict[str, Any]]:
    try:
        return jwt.decode(token, settings.session_secret, algorithms=[ALGO])
    except Exception:
        return None


def get_current_user(request: Request) -> UserPublic:
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        raise HTTPException(status_code=401, detail="Требуется авторизация")
    payload = decode_token(token)
    if not payload or not payload.get("sub"):
        raise HTTPException(status_code=401, detail="Сессия недействительна")
    return UserPublic(username=payload["sub"], display_name=payload.get("name") or payload["sub"])


def get_optional_user(request: Request) -> Optional[UserPublic]:
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        return None
    payload = decode_token(token)
    if not payload or not payload.get("sub"):
        return None
    return UserPublic(username=payload["sub"], display_name=payload.get("name") or payload["sub"])


def set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
        max_age=SESSION_TTL_HOURS * 3600,
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(key=COOKIE_NAME, path="/", httponly=True, secure=settings.cookie_secure, samesite="lax")


@router.post("/login")
async def login(body: LoginRequest, request: Request, response: Response):
    check_origin(request)
    ip = client_ip(request)
    key = f"{ip}:{body.username.lower()}"
    ok, retry_after = login_limiter.check(key, settings.login_rate_limit, settings.login_rate_window_seconds)
    if not ok:
        raise HTTPException(
            status_code=429,
            detail="Слишком много попыток входа. Попробуйте позже.",
            headers={"Retry-After": str(retry_after)},
        )

    try:
        users = load_users()
    except RuntimeError as e:
        logger.error("Auth storage error: %s", e)
        raise HTTPException(status_code=500, detail="Сервис авторизации временно недоступен")

    user = users.get(body.username.lower())
    if not user or not verify_password(body.password, str(user.get("password_hash", ""))):
        raise HTTPException(status_code=401, detail="Неверный логин или пароль")

    login_limiter.reset(key)
    token = create_token(str(user["username"]), str(user.get("display_name") or user["username"]))
    set_session_cookie(response, token)
    return {"ok": True, "user": {"username": user["username"], "display_name": user.get("display_name", user["username"])}}


@router.post("/logout")
async def logout(request: Request, response: Response):
    check_origin(request)
    clear_session_cookie(response)
    return {"ok": True}


@router.get("/me", response_model=UserPublic)
async def me(user: UserPublic = Depends(get_current_user)):
    return user
