"""Chat endpoint: POST /api/chat -> SSE stream.

SEARCH_ENABLED=true  -> Responses API + встроенный веб-поиск (status / sources)
SEARCH_ENABLED=false -> Chat Completions без поиска (fallback)
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from urllib.parse import urlparse
from typing import Any, AsyncGenerator, Dict, List

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from openai import APIConnectionError, APIStatusError, APITimeoutError, RateLimitError
from pydantic import BaseModel, Field

from .ai_client import (
    build_chat_messages,
    build_responses_input,
    get_chat_model,
    get_responses_model,
    get_responses_tools,
    load_system_prompt,
    make_chat_client,
    requires_web_search,
)
from .auth import UserPublic, get_current_user
from .config import parse_search_domains, settings
from .security import chat_limiter, check_origin, client_ip

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["chat"])

UPSTREAM_TIMEOUT = httpx.Timeout(180.0, connect=10.0)
GENERIC_ERROR = "Сервис временно недоступен. Попробуйте позже."


class ChatMessage(BaseModel):
    role: str = Field(min_length=1, max_length=32)
    content: str = Field(min_length=1, max_length=settings.chat_max_message_chars)


class ChatRequest(BaseModel):
    messages: List[ChatMessage] = Field(default_factory=list, min_length=1)


def _sse(event: str, data: Dict[str, Any]) -> str:
    payload = json.dumps(data, ensure_ascii=False)
    return f"event: {event}\ndata: {payload}\n\n"


def _as_dict(obj: Any) -> Dict[str, Any]:
    """Защитное приведение события/модели SDK к dict (.get везде)."""
    if obj is None:
        return {}
    if isinstance(obj, dict):
        return obj
    if hasattr(obj, "model_dump"):
        try:
            d = obj.model_dump()
            if isinstance(d, dict):
                return d
        except Exception:
            pass
    try:
        return dict(vars(obj))
    except Exception:
        return {}


def _collect_annotations(seq: Any, found: List[Dict[str, str]], seen: set[str]) -> None:
    if not isinstance(seq, (list, tuple)):
        return
    for ann in seq:
        a = _as_dict(ann)
        if a.get("type") != "url_citation":
            continue
        url = a.get("url")
        if not isinstance(url, str) or not url or url in seen:
            continue
        seen.add(url)
        found.append({"url": url, "title": str(a.get("title") or "")})


def _extract_citations(obj: Any) -> List[Dict[str, str]]:
    """Собрать url_citation из output[] -> message -> content[] -> annotations[]."""
    d = _as_dict(obj)
    found: List[Dict[str, str]] = []
    seen: set[str] = set()
    _collect_annotations(d.get("annotations"), found, seen)
    output = d.get("output")
    if not isinstance(output, (list, tuple)):
        return found
    for item in output:
        it = _as_dict(item)
        if it.get("type") != "message":
            continue
        content = it.get("content")
        if not isinstance(content, (list, tuple)):
            continue
        for part in content:
            p = _as_dict(part)
            if p.get("type") != "output_text":
                continue
            _collect_annotations(p.get("annotations"), found, seen)
    return found


_URL_RE = re.compile(r"https?://[^\s)\]\"'`<>]+", re.IGNORECASE)


def _extract_whitelisted_urls(text: str, domains: List[str]) -> List[Dict[str, str]]:
    """Защитный fallback: реальные URL из ответа, но только из whitelist доменов."""
    if not text or not domains:
        return []
    found: List[Dict[str, str]] = []
    seen: set[str] = set()
    for raw in _URL_RE.findall(text):
        url = raw.rstrip(".,;:!?")
        host = urlparse(url).hostname or ""
        host = host.lower().removeprefix("www.")
        if not any(host == d or host.endswith("." + d) for d in domains):
            continue
        if url not in seen:
            seen.add(url)
            found.append({"url": url, "title": ""})
            if len(found) >= 5:
                break
    return found


def _merge_citations(*groups: List[Dict[str, str]]) -> List[Dict[str, str]]:
    result: List[Dict[str, str]] = []
    seen: set[str] = set()
    for group in groups:
        for item in group:
            url = item.get("url")
            if url and url not in seen:
                seen.add(url)
                result.append(item)
    return result


def _trim_history(messages: List[Dict[str, str]]) -> List[Dict[str, str]]:
    # Keep only user/assistant, strip empty, enforce limits.
    cleaned: List[Dict[str, str]] = []
    for m in messages:
        role = (m.get("role") or "").strip().lower()
        content = (m.get("content") or "").strip()
        if role not in ("user", "assistant"):
            continue
        if not content:
            continue
        if len(content) > settings.chat_max_message_chars:
            content = content[: settings.chat_max_message_chars]
        cleaned.append({"role": role, "content": content})

    # limit by count (keep last N)
    if len(cleaned) > settings.chat_max_messages:
        cleaned = cleaned[-settings.chat_max_messages :]

    # limit by total chars (drop oldest until fits)
    def total(chars_list: List[Dict[str, str]]) -> int:
        return sum(len(m["content"]) for m in chars_list)

    while cleaned and total(cleaned) > settings.chat_max_total_chars:
        cleaned.pop(0)

    # ensure last message is from user
    while cleaned and cleaned[-1]["role"] != "user":
        cleaned.pop()
    return cleaned


def _map_upstream_error(exc: Exception) -> tuple[int, str, str | None]:
    """Return (status_code, user_message, retry_after)."""
    if isinstance(exc, RateLimitError):
        retry_after = None
        try:
            if getattr(exc, "response", None) is not None:
                retry_after = exc.response.headers.get("retry-after")
        except Exception:
            retry_after = None
        return 429, "Сервис временно перегружен. Попробуйте чуть позже.", retry_after
    if isinstance(exc, (APITimeoutError, asyncio.TimeoutError, httpx.TimeoutException)):
        return 504, "Превышено время ожидания ответа. Попробуйте ещё раз.", None
    if isinstance(exc, APIConnectionError):
        return 502, GENERIC_ERROR, None
    if isinstance(exc, APIStatusError):
        status = getattr(exc, "status_code", 500)
        # Log details server-side, but never leak key/upstream payload to user.
        logger.warning("Upstream API status error: status=%s type=%s", status, getattr(exc, "type", None))
        if status in (401, 403):
            return 502, GENERIC_ERROR, None
        if status == 429:
            retry_after = None
            try:
                if exc.response is not None:
                    retry_after = exc.response.headers.get("retry-after")
            except Exception:
                pass
            return 429, "Сервис временно перегружен. Попробуйте чуть позже.", retry_after
        if 500 <= status < 600:
            return 502, GENERIC_ERROR, None
        return 502, "Не удалось получить ответ от сервиса.", None
    logger.exception("Unexpected chat upstream error: %s", type(exc).__name__)
    return 502, GENERIC_ERROR, None


async def _responses_events(
    client: Any,
    request: Request,
    trimmed: List[Dict[str, str]],
) -> AsyncGenerator[str, None]:
    """Responses API streaming → SSE (delta, status, sources, done, error)."""
    seen_event_types: set[str] = set()
    stream = await client.responses.create(
        model=get_responses_model(),
        instructions=load_system_prompt(),
        input=build_responses_input(trimmed),
        tools=get_responses_tools(),
        **({"tool_choice": "required"} if requires_web_search(trimmed) else {}),
        temperature=0.3,
        max_output_tokens=1500,
        stream=True,
        store=False,
        timeout=UPSTREAM_TIMEOUT,
    )
    search_started = False
    answering_sent = False
    citations: List[Dict[str, str]] = []
    answer_text = ""
    try:
        async for event in stream:
            if await request.is_disconnected():
                logger.info("Client disconnected, cancelling Responses stream")
                return
            d = _as_dict(event)
            et = d.get("type") or ""
            if logger.isEnabledFor(logging.DEBUG) and et not in seen_event_types:
                seen_event_types.add(et)
                logger.debug("Responses stream event: %s", et)

            item = _as_dict(d.get("item"))
            item_type = item.get("type") or ""

            # --- статус поиска ---
            if et in ("response.output_item.added", "response.output_item.done") and item_type == "web_search_call":
                if not search_started:
                    search_started = True
                    yield _sse("status", {"state": "searching"})
            elif et in ("response.web_search_call.in_progress", "response.web_search_call.searching"):
                if not search_started:
                    search_started = True
                    yield _sse("status", {"state": "searching"})
            elif et == "response.web_search_call.completed":
                if search_started and not answering_sent:
                    answering_sent = True
                    yield _sse("status", {"state": "answering"})
            elif et == "response.output_item.added" and item_type == "message":
                if search_started and not answering_sent:
                    answering_sent = True
                    yield _sse("status", {"state": "answering"})

            # --- текст ---
            if et == "response.output_text.delta":
                if search_started and not answering_sent:
                    answering_sent = True
                    yield _sse("status", {"state": "answering"})
                text = d.get("delta")
                if isinstance(text, str) and text:
                    if len(answer_text) < 20000:
                        answer_text += text
                    yield _sse("delta", {"text": text})

            # --- источники (защитно, из нескольких событий) ---
            if et in ("response.output_text.done", "response.output_item.done", "response.completed"):
                citations = _merge_citations(citations, _extract_citations(d))

            # --- завершение / ошибки ---
            if et == "response.completed":
                if not citations and search_started:
                    # Платформа не всегда проставляет url_citation: берём реальные URL из ответа,
                    # но только из whitelist, чтобы не показать выдуманную ссылку.
                    citations = _extract_whitelisted_urls(answer_text, parse_search_domains(settings.search_domains))
                yield _sse("sources", {"items": citations})
                yield _sse("done", {})
                return
            if et in ("response.failed", "response.incomplete", "error"):
                obj = _as_dict(d.get("response")) or d
                err = _as_dict(obj.get("error"))
                logger.error("Responses API %s: %s", et, err.get("message"))
                yield _sse("error", {"message": GENERIC_ERROR, "status": 502})
                return
        yield _sse("error", {"message": "Соединение с моделью прервано. Попробуйте ещё раз.", "status": 502})
    finally:
        try:
            await stream.close()
        except Exception:
            pass


async def _completions_events(
    client: Any,
    request: Request,
    trimmed: List[Dict[str, str]],
) -> AsyncGenerator[str, None]:
    """Chat Completions fallback (SEARCH_ENABLED=false): только delta/done."""
    stream = await client.chat.completions.create(
        model=get_chat_model(),
        messages=build_chat_messages(trimmed),
        temperature=0.3,
        max_tokens=1500,
        stream=True,
        timeout=UPSTREAM_TIMEOUT,
    )
    try:
        async for chunk in stream:
            if await request.is_disconnected():
                logger.info("Client disconnected, cancelling Completions stream")
                return
            d = _as_dict(chunk)
            choices = d.get("choices") or []
            if choices:
                delta = _as_dict(choices[0].get("delta"))
                text = delta.get("content")
                if isinstance(text, str) and text:
                    yield _sse("delta", {"text": text})
        yield _sse("done", {})
    finally:
        try:
            await stream.close()
        except Exception:
            pass


@router.post("/chat")
async def chat(request: Request, body: ChatRequest, user: UserPublic = Depends(get_current_user)):
    check_origin(request)

    ip = client_ip(request)
    allowed, retry_after = chat_limiter.check(f"chat:{user.username}:{ip}", settings.chat_rate_limit_per_minute, 60)
    if not allowed:
        raise HTTPException(status_code=429, detail="Слишком много запросов. Подождите немного.", headers={"Retry-After": str(retry_after)})

    raw_messages = [{"role": m.role, "content": m.content} for m in body.messages]
    trimmed = _trim_history(raw_messages)
    if not trimmed:
        raise HTTPException(status_code=400, detail="Сообщение не может быть пустым")

    if not settings.ai_api_key or not settings.ai_folder_id:
        raise HTTPException(status_code=503, detail="Сервис ИИ не настроен. Проверьте AI_API_KEY и AI_FOLDER_ID.")

    client = make_chat_client()
    search_enabled = settings.search_enabled
    producer = _responses_events if search_enabled else _completions_events

    async def event_stream() -> AsyncGenerator[str, None]:
        last_exc: Exception | None = None
        emitted_delta = False
        for attempt in range(2):  # 1 retry on 5xx/429/connection before first token
            try:
                async for sse in producer(client, request, trimmed):
                    if sse.startswith("event: delta"):
                        emitted_delta = True
                    yield sse
                return
            except Exception as exc:
                last_exc = exc
                status, _, _ = _map_upstream_error(exc)
                retriable = status in (429, 502, 504) or isinstance(exc, (RateLimitError, APITimeoutError, APIConnectionError))
                if await request.is_disconnected() or emitted_delta:
                    return
                if attempt == 0 and retriable:
                    backoff = 1.5 if not isinstance(exc, RateLimitError) else 2.5
                    logger.warning("Chat upstream error, retrying once: %s", type(exc).__name__)
                    await asyncio.sleep(backoff)
                    continue
                break

        assert last_exc is not None
        status, user_message, retry_after_hdr = _map_upstream_error(last_exc)
        if isinstance(last_exc, APIStatusError):
            logger.error(
                "Chat failed: upstream status=%s type=%s",
                getattr(last_exc, "status_code", "?"),
                getattr(last_exc, "type", "?"),
            )
        else:
            logger.error("Chat failed: %s", type(last_exc).__name__)
        err_payload: Dict[str, Any] = {"message": user_message, "status": status}
        if retry_after_hdr:
            try:
                err_payload["retry_after"] = int(retry_after_hdr)
            except ValueError:
                pass
        yield _sse("error", err_payload)

    headers = {
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
        "Connection": "keep-alive",
    }
    return StreamingResponse(event_stream(), media_type="text/event-stream", headers=headers)
