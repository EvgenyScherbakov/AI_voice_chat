"""Voice endpoint: WS /api/voice -> Realtime TTS + обязательный веб-поиск на бэкенде.

Поиск выполняется до озвучки через Responses API (tool_choice="required"),
поэтому модель никогда не успевает ответить «не знаю» до получения свежих данных.
В Realtime-сессии отключены инструменты: она только озвучивает готовый текст.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Dict, Optional

import websockets
from fastapi import APIRouter, WebSocket, WebSocketDisconnect

ClientConnection = Any  # websockets connection type (version-dependent)

from .ai_client import load_voice_instructions, realtime_headers, realtime_ws_url
from .auth import decode_token, COOKIE_NAME
from .config import settings
from .search_answer import search_and_answer
from .security import _host_from_url

logger = logging.getLogger(__name__)

router = APIRouter()

# Track active voice sessions per username (1 per user)
_active_voice: Dict[str, float] = {}
_active_lock = asyncio.Lock()

# Порог и пауза подобраны для длинных русских фраз с короткими паузами внутри:
# раньше server_vad (0.5 / 800 мс) завершал реплику, пока пользователь ещё говорил.
VAD_THRESHOLD = 0.7
VAD_SILENCE_MS = 2500
VAD_PREFIX_PADDING_MS = 300


def _origin_ok(ws: WebSocket) -> bool:
    origin = ws.headers.get("origin") or ws.headers.get("referer")
    if not origin:
        # allow non-browser clients
        return True
    host = _host_from_url(origin)
    allowed = {
        settings.domain.lower(),
        f"{settings.domain.lower()}:{settings.app_port}",
        "localhost",
        "127.0.0.1",
        f"localhost:{settings.app_port}",
        f"127.0.0.1:{settings.app_port}",
        "localhost:8080",
        "127.0.0.1:8080",
        "localhost:5173",
        "127.0.0.1:5173",
    }
    req_host = (ws.headers.get("host") or "").lower()
    if req_host:
        allowed.add(req_host)
    return host in allowed


async def _send_json(ws: WebSocket, payload: Dict[str, Any]) -> None:
    await ws.send_text(json.dumps(payload, ensure_ascii=False))


async def _send_upstream(upstream: ClientConnection, payload: Dict[str, Any]) -> None:
    await upstream.send(json.dumps(payload, ensure_ascii=False))


def _as_dict(obj: Any) -> Dict[str, Any]:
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


def _is_web_search_call(event_type: str, payload: Dict[str, Any]) -> bool:
    """Защитно определить начало вызова веб-поиска (для совместимости/тестов)."""
    item = _as_dict(payload.get("item"))
    name = item.get("name") or payload.get("name")
    if item.get("type") == "function_call" and name == "web_search":
        return True
    if item.get("type") == "web_search_call":
        return True
    if event_type in ("response.web_search_call.in_progress", "response.web_search_call.searching"):
        return True
    if event_type == "response.function_call_arguments.delta" and name == "web_search":
        return True
    return False


def _build_session_update() -> Dict[str, Any]:
    session: Dict[str, Any] = {
        "type": "realtime",
        "instructions": load_voice_instructions(),
        "output_modalities": ["audio"],
        "audio": {
            "input": {
                "format": {"type": "audio/pcm", "rate": settings.voice_sample_rate},
                "turn_detection": {
                    "type": "server_vad",
                    "threshold": VAD_THRESHOLD,
                    "silence_duration_ms": VAD_SILENCE_MS,
                    "prefix_padding_ms": VAD_PREFIX_PADDING_MS,
                },
            },
            "output": {
                "format": {"type": "audio/pcm", "rate": settings.voice_sample_rate},
                "voice": settings.ai_voice,
            },
        },
    }
    # Realtime не вызываем: обязательный поиск выполняется до TTS через Responses API.
    return {
        "type": "session.update",
        "session": session,
    }


@router.websocket("/api/voice")
async def voice_ws(ws: WebSocket):
    # --- auth & origin check ---
    # Accept first so we can close with the exact application close code (4401/4429);
    # Starlette turns a pre-accept close into HTTP 403 instead.
    if not _origin_ok(ws):
        await ws.accept()
        await ws.close(code=4401)
        return
    token = ws.cookies.get(COOKIE_NAME)
    payload = decode_token(token) if token else None
    if not payload or not payload.get("sub"):
        await ws.accept()
        await ws.close(code=4401)
        return
    username = str(payload["sub"])

    async with _active_lock:
        if username in _active_voice:
            # deny second concurrent session
            await ws.accept()
            await ws.close(code=4429)
            return
        _active_voice[username] = time.monotonic()

    await ws.accept()
    logger.info("Voice WS connected: user=%s", username)

    if not settings.ai_api_key or not settings.ai_folder_id:
        await _send_json(ws, {"type": "error", "message": "Сервис ИИ не настроен. Проверьте AI_API_KEY и AI_FOLDER_ID."})
        await ws.close(code=1011)
        async with _active_lock:
            _active_voice.pop(username, None)
        return

    upstream: Optional[ClientConnection] = None
    stop_event = asyncio.Event()
    muted = False
    up_send_lock = asyncio.Lock()
    transcript_queue: asyncio.Queue[str] = asyncio.Queue()

    # Состояние управления ответами Realtime
    tts_response_id: Optional[str] = None
    expecting_tts = False
    cancelled_ids: set[str] = set()
    turn_generation = 0
    current_turn_task: Optional[asyncio.Task] = None

    async def cleanup():
        nonlocal upstream
        stop_event.set()
        if upstream is not None:
            try:
                await upstream.close()
            except Exception:
                pass
            upstream = None
        async with _active_lock:
            _active_voice.pop(username, None)

    async def send_up(payload: Dict[str, Any]) -> None:
        async with up_send_lock:
            await _send_upstream(upstream, payload)

    async def cancel_response(resp_id: Optional[str]) -> None:
        nonlocal expecting_tts
        if resp_id:
            cancelled_ids.add(resp_id)
            try:
                await send_up({"type": "response.cancel", "response_id": resp_id})
            except Exception:
                pass
        expecting_tts = False

    async def heartbeat(up: ClientConnection):
        try:
            while not stop_event.is_set():
                await asyncio.sleep(20)
                try:
                    await up.ping()
                except Exception:
                    return
        except asyncio.CancelledError:
            return

    async def run_turn(transcript: str, gen: int) -> None:
        """Один голосовой оборот: транскрипт → обязательный поиск → озвучка готового ответа."""
        nonlocal tts_response_id, expecting_tts
        await _send_json(ws, {"type": "user_transcript", "text": transcript})
        if settings.search_enabled:
            await _send_json(ws, {"type": "searching"})

        try:
            answer, _sources, searched = await search_and_answer(transcript)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.exception("Voice search_and_answer failed: %s", type(e).__name__)
            await _send_json(ws, {"type": "error", "message": "Не удалось получить ответ. Попробуйте ещё раз."})
            await _send_json(ws, {"type": "turn_done"})
            return

        if gen != turn_generation:
            return
        if not answer:
            await _send_json(ws, {"type": "error", "message": "Не удалось получить ответ. Попробуйте ещё раз."})
            await _send_json(ws, {"type": "turn_done"})
            return

        logger.info("Voice turn: searched=%s transcript=%r answer=%r", searched, transcript[:120], answer[:160])
        await _send_json(ws, {"type": "assistant_text_delta", "delta": answer})

        # Передаём уже проверенный ответ в Realtime только для озвучки.
        try:
            expecting_tts = True
            await send_up({
                "type": "conversation.item.create",
                "item": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": answer}],
                },
            })
            await send_up({"type": "response.create"})
        except asyncio.CancelledError:
            raise
        except Exception:
            expecting_tts = False
            await _send_json(ws, {"type": "turn_done"})

    async def turn_worker():
        nonlocal current_turn_task
        while not stop_event.is_set():
            try:
                transcript = await asyncio.wait_for(transcript_queue.get(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                return
            # Если за время поиска накопились новые реплики, берём только последнюю.
            while not transcript_queue.empty():
                try:
                    transcript = transcript_queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
            transcript = (transcript or "").strip()
            if not transcript:
                continue
            gen = turn_generation
            current_turn_task = asyncio.create_task(run_turn(transcript, gen))
            try:
                await current_turn_task
            except asyncio.CancelledError:
                if stop_event.is_set():
                    raise
            finally:
                current_turn_task = None

    async def upstream_to_client(up: ClientConnection):
        nonlocal tts_response_id, expecting_tts, turn_generation
        try:
            async for raw in up:
                if stop_event.is_set():
                    return
                if isinstance(raw, (bytes, bytearray)):
                    try:
                        raw = raw.decode('utf-8')
                    except Exception:
                        continue
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                mtype = msg.get("type")
                response = _as_dict(msg.get("response"))
                resp_id = msg.get("response_id") or response.get("id")

                if mtype == "session.created":
                    await _send_json(ws, {"type": "ready"})
                elif mtype == "input_audio_buffer.speech_started":
                    # Barge-in: отменяем незавершённый поиск/озвучку и отбрасываем устаревший ответ.
                    turn_generation += 1
                    if current_turn_task is not None and not current_turn_task.done():
                        current_turn_task.cancel()
                    while not transcript_queue.empty():
                        try:
                            transcript_queue.get_nowait()
                        except asyncio.QueueEmpty:
                            break
                    await cancel_response(tts_response_id)
                    tts_response_id = None
                    await _send_json(ws, {"type": "user_speech_started"})
                elif mtype == "conversation.item.input_audio_transcription.completed":
                    transcript = msg.get("transcript") or ""
                    if transcript.strip():
                        await transcript_queue.put(transcript.strip())
                elif mtype == "response.created":
                    if expecting_tts:
                        expecting_tts = False
                        tts_response_id = resp_id
                    else:
                        # Автоматический ответ по VAD: отменяем, пока модель не начала говорить.
                        await cancel_response(resp_id)
                elif mtype in ("response.output_audio.delta", "response.audio.delta"):
                    rid = msg.get("response_id")
                    is_tts = (rid == tts_response_id) if rid else (tts_response_id is not None)
                    delta = msg.get("delta")
                    if is_tts and delta:
                        await _send_json(ws, {"type": "audio", "data": delta})
                elif mtype == "response.done":
                    if resp_id in cancelled_ids:
                        cancelled_ids.discard(resp_id)
                    elif resp_id == tts_response_id or (resp_id is None and tts_response_id is not None):
                        tts_response_id = None
                        await _send_json(ws, {"type": "turn_done"})
                elif mtype == "error":
                    err = msg.get("error") or {}
                    err_msg = err.get("message") if isinstance(err, dict) else str(err)
                    logger.warning("Realtime upstream error for %s: %s", username, err_msg)
                    await _send_json(ws, {"type": "error", "message": "Ошибка голосового сервиса. Попробуйте ещё раз."})
                else:
                    continue
        except asyncio.CancelledError:
            return
        except websockets.ConnectionClosed:
            return
        except Exception as e:
            logger.exception("upstream_to_client error: %s", type(e).__name__)
            try:
                await _send_json(ws, {"type": "error", "message": "Соединение с голосовым сервисом прервано."})
            except Exception:
                pass

    async def client_to_upstream(up: ClientConnection):
        nonlocal muted
        try:
            while not stop_event.is_set():
                raw = await ws.receive_text()
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                mtype = msg.get("type")
                if mtype == "audio":
                    if muted:
                        continue
                    data = msg.get("data")
                    if not data or not isinstance(data, str):
                        continue
                    # basic size guard (approx 100ms pcm16 16k mono = 3200 bytes -> ~4267 b64 chars)
                    if len(data) > 200_000:
                        continue
                    await send_up({"type": "input_audio_buffer.append", "audio": data})
                elif mtype == "mute":
                    muted = bool(msg.get("value"))
                else:
                    continue
        except WebSocketDisconnect:
            return
        except Exception as e:
            logger.info("client_to_upstream ended: %s", type(e).__name__)
            return

    async def max_duration_watch():
        try:
            await asyncio.sleep(settings.voice_max_duration_seconds)
            try:
                await _send_json(ws, {"type": "error", "message": "Длительность голосовой сессии ограничена (15 минут). Завершите беседу."})
            except Exception:
                pass
            stop_event.set()
            try:
                await ws.close(code=1000)
            except Exception:
                pass
        except asyncio.CancelledError:
            return

    try:
        url = realtime_ws_url()
        headers = realtime_headers()
        logger.info("Connecting to realtime: %s", url.split("?")[0])
        connect_kwargs = dict(
            ping_interval=20,
            ping_timeout=20,
            max_size=10 * 1024 * 1024,
            open_timeout=15,
        )
        try:
            upstream = await websockets.connect(url, additional_headers=headers, **connect_kwargs)
        except TypeError:
            upstream = await websockets.connect(url, extra_headers=headers, **connect_kwargs)
        # Send session.update immediately
        await _send_upstream(upstream, _build_session_update())

        tasks = [
            asyncio.create_task(upstream_to_client(upstream)),
            asyncio.create_task(client_to_upstream(upstream)),
            asyncio.create_task(turn_worker()),
            asyncio.create_task(heartbeat(upstream)),
            asyncio.create_task(max_duration_watch()),
        ]
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
            t.cancel()
        for t in pending:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        # drain exceptions
        for t in done:
            try:
                _ = t.exception()
            except Exception:
                pass
    except Exception as e:
        logger.exception("Voice WS setup failed: %s", type(e).__name__)
        try:
            await _send_json(ws, {"type": "error", "message": "Не удалось подключиться к голосовому сервису. Попробуйте позже."})
        except Exception:
            pass
    finally:
        await cleanup()
        try:
            await ws.close()
        except Exception:
            pass
        logger.info("Voice WS disconnected: user=%s", username)
