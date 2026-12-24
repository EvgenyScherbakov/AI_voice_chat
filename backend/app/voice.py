"""Voice endpoint: WS /api/voice.

Конвейер с низкой латентностью:
  1. Отдельная Realtime-сессия (STT/VAD) — только микрофон и транскрипция.
  2. Бэкенд (search_answer.py) — умный выбор веб-поиска и потоковая генерация
     предложений; двухстадийная схема «поиск → озвучка» сохранена, так как
     нативный web_search в Realtime на платформе работает ненадёжно.
  3. Отдельное TTS-соединение (tts_live.py) — озвучка каждого готового
     предложения по мере генерации, без LLM-рассуждений.

Barge-in и склейка сегментов: при VAD 700 мс спекулятивный поиск может
стартовать на паузе внутри фразы; если ответ ещё не звучал, транскрипт
возвращается в начало pending_segments и склеивается с продолжением.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any, Dict, List, Optional

import websockets
from fastapi import APIRouter, WebSocket, WebSocketDisconnect

ClientConnection = Any  # websockets connection type (version-dependent)

from .ai_client import load_voice_instructions, realtime_headers, realtime_ws_url
from .auth import decode_token, COOKIE_NAME
from .config import settings
from .search_answer import is_deflection, needs_fresh_data, stream_answer
from .security import _host_from_url
from .tts_live import LiveTTSConnection, ensure_filler

logger = logging.getLogger(__name__)

router = APIRouter()

# Track active voice sessions per username (1 per user)
_active_voice: Dict[str, float] = {}
_active_lock = asyncio.Lock()

VAD_PREFIX_PADDING_MS = 300

# Голосовые команды сброса контекста (транскрипт распознаёт STT-сессия)
_RESET_CMD_RE = re.compile(
    r"^\s*(новая\s+тема|начн[ёе]м\s+(сначала|с\s+начала)|сброс(ь)?\s+(контекст|всё|все)|"
    r"очист(и|ить)\s+(контекст|историю)|забы(л|ть)\s+(вс[ёе]|контекст))\s*$",
    re.IGNORECASE,
)
_CANNED_RESET_TEXT = "Хорошо, начнём новую тему."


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


def _trim_voice_history(history: List[Dict[str, str]]) -> List[Dict[str, str]]:
    """Обрезать историю: последние N сообщений и ~chars символов."""
    if not history:
        return []
    # оставить только user/assistant с непустым content
    trimmed: List[Dict[str, str]] = []
    for m in history:
        role = (m.get("role") or "").strip().lower()
        content = (m.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            trimmed.append({"role": role, "content": content})
    # лимит по сообщениям
    limit = max(1, settings.voice_history_messages)
    trimmed = trimmed[-limit:]
    # лимит по символам (отрезаем с головы)
    total = sum(len(m["content"]) for m in trimmed)
    chars_limit = max(200, settings.voice_history_chars)
    while trimmed and total > chars_limit:
        removed = trimmed.pop(0)
        total -= len(removed["content"])
    return trimmed


def _build_session_update() -> Dict[str, Any]:
    """Session.update для STT/VAD-соединения (без генерации ответов)."""
    session: Dict[str, Any] = {
        "type": "realtime",
        "instructions": load_voice_instructions(),
        "output_modalities": ["audio"],
        "audio": {
            "input": {
                "format": {"type": "audio/pcm", "rate": settings.voice_sample_rate},
                "turn_detection": {
                    "type": "server_vad",
                    "threshold": settings.vad_threshold,
                    "silence_duration_ms": settings.vad_silence_ms,
                    "prefix_padding_ms": VAD_PREFIX_PADDING_MS,
                },
            },
            "output": {
                "format": {"type": "audio/pcm", "rate": settings.voice_sample_rate},
                "voice": settings.ai_voice,
            },
        },
    }
    return {"type": "session.update", "session": session}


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

    pending_segments: List[str] = []
    answer_started = False
    fire_task: Optional[asyncio.Task] = None
    filler_task: Optional[asyncio.Task] = None
    current_turn_task: Optional[asyncio.Task] = None
    current_turn_text = ""
    current_turn_emitted = ""
    turn_generation = 0
    turn_counter = 0
    tts: Optional[LiveTTSConnection] = None
    debug_mode = "debug=1" in (ws.url.query or "")
    timings: Dict[str, float] = {}
    cancelled_ids: set[str] = set()
    dialog_history: List[Dict[str, str]] = []

    def mark(key: str) -> None:
        timings[key] = time.monotonic()

    def timing_payload() -> Optional[Dict[str, Any]]:
        if not debug_mode or "t0" not in timings:
            return None
        base = timings["t0"]
        ms = {k: int((v - base) * 1000) for k, v in timings.items() if k in ("t0", "t1", "t2", "t3", "t4")}
        return {"type": "timing", "ms": ms}

    async def cleanup():
        nonlocal upstream, tts, fire_task, filler_task
        stop_event.set()
        for task in (fire_task, filler_task, current_turn_task):
            if task is not None and not task.done():
                task.cancel()
        if tts is not None:
            await tts.close()
            tts = None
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

    async def cancel_stt_response(resp_id: Optional[str]) -> None:
        if not resp_id:
            return
        cancelled_ids.add(resp_id)
        try:
            await send_up({"type": "response.cancel", "response_id": resp_id})
        except Exception:
            pass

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

    async def speak_worker(sentence_queue: "asyncio.Queue[str | None]", gen: int) -> None:
        """Последовательная озвучка предложений; конвейер работает параллельно генерации."""
        nonlocal answer_started, tts, current_turn_emitted
        if tts is None:
            tts = LiveTTSConnection()
        first_delta = True
        timing_sent = False
        while not stop_event.is_set():
            item = await sentence_queue.get()
            if item is None:
                return
            if gen != turn_generation:
                return
            if is_deflection(item):
                logger.info("Deflection filtered: %r", item[:120])
                continue
            async def on_delta(delta: str):
                nonlocal first_delta, answer_started, timing_sent
                if gen != turn_generation or stop_event.is_set():
                    return
                if first_delta:
                    first_delta = False
                    answer_started = True
                    mark("t3")
                await _send_json(ws, {"type": "audio", "data": delta, "filler": False})
                if debug_mode and not timing_sent and "t4" in timings:
                    timing_sent = True
                    pl = timing_payload()
                    if pl:
                        await _send_json(ws, pl)

            ok = await tts.speak(item, on_delta=on_delta)
            if not ok or gen != turn_generation:
                return
            current_turn_emitted = (current_turn_emitted + " " + item).strip()

    async def send_filler(idx: int, gen: int) -> None:
        nonlocal filler_task
        filler_task = None
        try:
            data = await ensure_filler(idx)
            if data and gen == turn_generation and not answer_started and not stop_event.is_set():
                await _send_json(ws, {"type": "audio", "data": data, "filler": True})
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.debug("Filler skipped: %s", type(e).__name__)

    async def run_turn(transcript: str, gen: int, history_snapshot: List[Dict[str, str]]) -> None:
        """Один голосовой оборот: потоковый ответ → конвейер TTS → источники."""
        nonlocal tts, filler_task, answer_started, current_turn_emitted, dialog_history
        sentence_queue: "asyncio.Queue[str | None]" = asyncio.Queue()
        speaker_task = asyncio.create_task(speak_worker(sentence_queue, gen))
        sources: List[Dict[str, str]] = []
        done_text = ""
        first_sentence = False
        search_announced = False
        try:
            async for ev in stream_answer(transcript, history=history_snapshot):
                if gen != turn_generation or stop_event.is_set():
                    return
                et = ev.get("type")
                if et == "meta":
                    mark("t1")
                    # Филлер стартует сразу при гарантированном поиске, а в auto-режиме —
                    # если вопрос «свежий» (маркеры актуальности), не дожидаясь tool_choice.
                    fresh = needs_fresh_data(transcript)
                    if not ev.get("cache_hit") and (ev.get("tool_choice") == "required" or fresh):
                        search_announced = True
                        await _send_json(ws, {"type": "searching"})
                        idx = turn_counter
                        filler_task = asyncio.create_task(send_filler(idx, gen))
                elif et == "searching":
                    if not search_announced:
                        search_announced = True
                        await _send_json(ws, {"type": "searching"})
                elif et == "sentence":
                    if not first_sentence:
                        first_sentence = True
                        answer_started = True
                        mark("t2")
                        await _send_json(ws, {"type": "user_transcript", "text": transcript})
                        await _send_json(ws, {"type": "answer_started"})
                    await _send_json(ws, {"type": "assistant_text_delta", "delta": ev["text"] + " "})
                    sentence_queue.put_nowait(ev["text"])
                elif et == "sources":
                    sources = ev.get("items") or []
                elif et == "done":
                    done_text = ev.get("text") or ""
                elif et == "error":
                    await _send_json(ws, {"type": "error", "message": ev.get("message") or "Не удалось получить ответ. Попробуйте ещё раз."})
                    await _send_json(ws, {"type": "turn_done"})
                    return
            if gen != turn_generation or stop_event.is_set():
                return
            logger.info("Voice turn: transcript=%r answer=%r sources=%d", transcript[:120], done_text[:160], len(sources))
            sentence_queue.put_nowait(None)
            await asyncio.wait_for(speaker_task, timeout=45.0)
            if gen != turn_generation or stop_event.is_set():
                return
            # Фиксируем пару в истории диалога
            assistant_text = current_turn_emitted or done_text
            if assistant_text:
                dialog_history.append({"role": "user", "content": transcript})
                dialog_history.append({"role": "assistant", "content": assistant_text})
                dialog_history = _trim_voice_history(dialog_history)
            payload: Dict[str, Any] = {"type": "turn_done"}
            if debug_mode:
                pl = timing_payload()
                if pl:
                    payload["timing"] = pl["ms"]
            await _send_json(ws, payload)
            # Источники показываются в оверлее после завершения оборота
            if sources:
                await _send_json(ws, {"type": "sources", "items": sources})
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.exception("Voice turn failed: %s", type(e).__name__)
            if gen == turn_generation and not stop_event.is_set():
                await _send_json(ws, {"type": "error", "message": "Не удалось получить ответ. Попробуйте ещё раз."})
                await _send_json(ws, {"type": "turn_done"})
        finally:
            if not speaker_task.done():
                speaker_task.cancel()
                try:
                    await speaker_task
                except (asyncio.CancelledError, Exception):
                    pass

    async def fire_pending() -> None:
        """Склеить накопленные сегменты и запустить оборот."""
        nonlocal fire_task, current_turn_task, current_turn_text, current_turn_emitted, turn_counter
        fire_task = None
        segments = [s.strip() for s in pending_segments if s.strip()]
        pending_segments.clear()
        if not segments or stop_event.is_set():
            return
        transcript = " ".join(segments)
        current_turn_text = transcript
        current_turn_emitted = ""
        history_snapshot = [dict(m) for m in dialog_history]
        gen = turn_generation
        turn_counter += 1
        current_turn_task = asyncio.create_task(run_turn(transcript, gen, history_snapshot))
        try:
            await current_turn_task
        except asyncio.CancelledError:
            if stop_event.is_set():
                raise
        finally:
            current_turn_task = None

    def schedule_fire() -> None:
        nonlocal fire_task
        if fire_task is not None and not fire_task.done():
            fire_task.cancel()
        grace = max(0, settings.vad_grace_ms) / 1000.0

        async def _delayed():
            if grace > 0:
                await asyncio.sleep(grace)
            await fire_pending()

        fire_task = asyncio.create_task(_delayed())

    async def upstream_to_client(up: ClientConnection):
        nonlocal tts, turn_generation, answer_started, pending_segments, current_turn_text, timings, dialog_history
        try:
            async for raw in up:
                if stop_event.is_set():
                    return
                if isinstance(raw, (bytes, bytearray)):
                    try:
                        raw = raw.decode("utf-8")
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
                    # Прогреваем TTS-соединение, чтобы не платить handshake на первом ответе.
                    if tts is None:
                        tts = LiveTTSConnection()
                    try:
                        await tts.warmup()
                    except Exception as e:
                        logger.warning("TTS warmup failed: %s", type(e).__name__)
                        tts = None
                elif mtype == "input_audio_buffer.speech_started":
                    # Barge-in: гасим поиск/филлер/озвучку.
                    nonlocal dialog_history
                    turn_generation += 1
                    if fire_task is not None and not fire_task.done():
                        fire_task.cancel()
                    if filler_task is not None and not filler_task.done():
                        filler_task.cancel()
                    if current_turn_task is not None and not current_turn_task.done():
                        current_turn_task.cancel()
                    if tts is not None:
                        await tts.cancel()
                    if answer_started and current_turn_emitted:
                        # Ответ уже звучал: фиксируем произнесённое и начинаем новый вопрос.
                        dialog_history.append({"role": "user", "content": current_turn_text})
                        dialog_history.append({"role": "assistant", "content": current_turn_emitted})
                        dialog_history = _trim_voice_history(dialog_history)
                        pending_segments.clear()
                    elif not answer_started:
                        # Ответ ещё не звучал: поиск был спекулятивным, это продолжение фразы.
                        if current_turn_text:
                            pending_segments = [current_turn_text] + [s for s in pending_segments if s.strip()]
                    else:
                        # Ответ уже звучал, но текста нет — очистить очередь.
                        pending_segments.clear()
                    answer_started = False
                    current_turn_text = ""
                    current_turn_emitted = ""
                    timings.clear()
                    await _send_json(ws, {"type": "user_speech_started"})
                elif mtype == "conversation.item.input_audio_transcription.completed":
                    transcript = (msg.get("transcript") or "").strip()
                    if not transcript:
                        continue
                    if "t0" not in timings:
                        mark("t0")
                    # Голосовая команда сброса контекста
                    if _RESET_CMD_RE.search(transcript):
                        dialog_history = []
                        await _send_json(ws, {"type": "context_reset"})
                        await play_canned(_CANNED_RESET_TEXT)
                        continue
                    pending_segments.append(transcript)
                    schedule_fire()
                elif mtype == "response.created":
                    # Автоответ STT-сессии по VAD не допустим.
                    await cancel_stt_response(resp_id)
                elif mtype == "response.done":
                    cancelled_ids.discard(resp_id)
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

    async def play_canned(text: str) -> None:
        nonlocal tts
        if not text:
            return
        try:
            if tts is None:
                tts = LiveTTSConnection()
            async def on_delta(delta: str):
                if stop_event.is_set():
                    return
                await _send_json(ws, {"type": "audio", "data": delta, "filler": False})
            ok = await tts.speak(text, on_delta=on_delta)
            if ok:
                await _send_json(ws, {"type": "turn_done"})
        except Exception as e:
            logger.debug("Canned playback failed: %s", type(e).__name__)

    async def client_to_upstream(up: ClientConnection):
        nonlocal muted, dialog_history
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
                    # 50 мс pcm16 16k mono = 1600 байт -> ~2134 b64-символа
                    if len(data) > 200_000:
                        continue
                    await send_up({"type": "input_audio_buffer.append", "audio": data})
                elif mtype == "mute":
                    muted = bool(msg.get("value"))
                elif mtype == "playback_started" and debug_mode:
                    mark("t4")
                elif mtype == "context":
                    seed = msg.get("messages") or []
                    dialog_history = _trim_voice_history(seed)
                elif mtype == "reset_context":
                    dialog_history = []
                    await _send_json(ws, {"type": "context_reset"})
                    await play_canned(_CANNED_RESET_TEXT)
                elif mtype == "text_question":
                    text = (msg.get("text") or "").strip()
                    if text:
                        pending_segments.append(text)
                        schedule_fire()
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
