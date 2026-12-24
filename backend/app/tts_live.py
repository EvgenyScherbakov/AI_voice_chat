"""Чистый потоковый TTS через отдельное Realtime-соединение.

Основная Realtime-сессия используется только для микрофона, VAD и транскрипции.
Этот модуль озвучивает уже готовые предложения (без LLM-рассуждений и инструментов),
что позволяет начать воспроизведение с первого предложения, не дожидаясь конца ответа.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
from typing import Any, Awaitable, Callable, Dict, Optional

import websockets

from .ai_client import get_tts_model, realtime_headers, realtime_ws_url
from .config import settings

logger = logging.getLogger(__name__)

FILLER_PHRASES = [
    "Секунду, уточню информацию…",
    "Проверяю актуальные данные…",
    "Один момент…",
]

# ГотовыеPCM16-филлеры (base64), синтезированные тем же голосом, что и ответы.
filler_bank: Dict[int, str] = {}
_filler_lock = asyncio.Lock()


def _build_tts_session_update() -> Dict[str, Any]:
    return {
        "type": "session.update",
        "session": {
            "type": "realtime",
            "output_modalities": ["audio"],
            "audio": {
                "output": {
                    "format": {"type": "audio/pcm", "rate": settings.voice_sample_rate},
                    "voice": settings.ai_voice,
                }
            },
        },
    }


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


class LiveTTSConnection:
    """Одно TTS-соединение (создаётся лениво при первом ответе)."""

    def __init__(self, on_delta: Optional[Callable[[str], Awaitable[None]]] = None):
        self._on_delta = on_delta
        self._ws: Any = None
        self._reader_task: Optional[asyncio.Task] = None
        self._send_lock = asyncio.Lock()
        self._speak_lock = asyncio.Lock()
        self._voice_ready = asyncio.Event()
        self._session_updates = 0
        self._pending: Optional[asyncio.Future] = None
        self._response_id: Optional[str] = None
        self._cancelled_ids: set[str] = set()
        self._closed = False

    async def connect(self) -> None:
        if self._ws is not None:
            return
        url = realtime_ws_url(get_tts_model())
        logger.info("Connecting TTS: %s", url.split("?")[0])
        kwargs = dict(ping_interval=20, ping_timeout=20, max_size=10 * 1024 * 1024, open_timeout=15)
        try:
            self._ws = await websockets.connect(url, additional_headers=realtime_headers(), **kwargs)
        except TypeError:
            self._ws = await websockets.connect(url, extra_headers=realtime_headers(), **kwargs)
        await self._send(_build_tts_session_update())
        self._reader_task = asyncio.create_task(self._read_loop())
        # Yandex Realtime при подключении присылает session.updated с голосом
        # по умолчанию (denis), и только вторым — подтверждение нашего session.update.
        # Ждём именно подтверждения нужного голоса, иначе первая фраза звучит
        # мужским голосом, а последующие — выбранным.
        try:
            await asyncio.wait_for(self._voice_ready.wait(), timeout=8.0)
        except asyncio.TimeoutError:
            await self.close()
            raise RuntimeError("TTS-сессия не подтвердила голос из session.update")

    async def _send(self, payload: Dict[str, Any]) -> None:
        async with self._send_lock:
            if self._ws is None:
                raise RuntimeError("TTS-соединение закрыто")
            await self._ws.send(json.dumps(payload, ensure_ascii=False))

    def _check_voice_ready(self, msg: Dict[str, Any]) -> None:
        """Подтвердить готовность, когда сервер применил наш голос из session.update."""
        self._session_updates += 1
        session = _as_dict(msg.get("session"))
        output = _as_dict(_as_dict(session.get("audio")).get("output"))
        voice = str(output.get("voice") or "").lower()
        if voice == settings.ai_voice.lower():
            self._voice_ready.set()
            return
        logger.debug(
            "TTS session.update #%d: voice=%r (ждём %r)",
            self._session_updates, voice or None, settings.ai_voice,
        )
        # Страховка: если сервер не эхоит голос в session.updated, но уже прислал
        # повторное обновление после нашего session.update — не висим до таймаута.
        if self._session_updates >= 2:
            logger.warning(
                "TTS не подтвердил голос %r в session.updated (voice=%r); продолжаем",
                settings.ai_voice, voice or None,
            )
            self._voice_ready.set()

    async def _read_loop(self) -> None:
        ws = self._ws
        try:
            async for raw in ws:
                if self._closed:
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
                rid = msg.get("response_id") or response.get("id")

                if mtype == "session.updated":
                    self._check_voice_ready(msg)
                elif mtype == "response.created":
                    self._response_id = rid
                elif mtype in ("response.output_audio.delta", "response.audio.delta"):
                    delta = msg.get("delta")
                    if not delta or (rid and rid in self._cancelled_ids):
                        continue
                    if rid and self._response_id and rid != self._response_id:
                        continue
                    cb = self._on_delta
                    if cb is not None:
                        try:
                            await cb(delta)
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            logger.debug("TTS delta callback failed", exc_info=True)
                elif mtype == "response.done":
                    if rid:
                        self._cancelled_ids.discard(rid)
                    if rid is None or rid == self._response_id:
                        self._response_id = None
                    fut = self._pending
                    if fut is not None and not fut.done():
                        fut.set_result(True)
                elif mtype == "error":
                    err = _as_dict(msg.get("error"))
                    logger.warning("TTS upstream error: %s", err.get("message"))
                    self._voice_ready.set()
                    fut = self._pending
                    if fut is not None and not fut.done():
                        fut.set_result(False)
        except asyncio.CancelledError:
            return
        except Exception as e:
            logger.warning("TTS read loop ended: %s", type(e).__name__)
        finally:
            self._voice_ready.set()
            fut = self._pending
            if fut is not None and not fut.done():
                fut.set_result(False)

    async def speak(self, text: str, on_delta: Optional[Callable[[str], Awaitable[None]]] = None) -> bool:
        """Озвучить одно предложение, дождавшись response.done."""
        if not (text or "").strip():
            return True
        await self.connect()
        async with self._speak_lock:
            loop = asyncio.get_running_loop()
            fut = loop.create_future()
            self._pending = fut
            self._on_delta = on_delta or self._on_delta
            try:
                await self._send({
                    "type": "conversation.item.create",
                    "item": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": text}],
                    },
                })
                await self._send({"type": "response.create"})
                return await asyncio.wait_for(fut, timeout=30.0)
            except asyncio.TimeoutError:
                logger.warning("TTS response timeout")
                await self.cancel()
                return False
            finally:
                if self._pending is fut:
                    self._pending = None

    async def cancel(self) -> None:
        """Отменить текущую озвучку (barge-in)."""
        rid = self._response_id
        if rid:
            self._cancelled_ids.add(rid)
            try:
                await self._send({"type": "response.cancel", "response_id": rid})
            except Exception:
                pass
        fut = self._pending
        if fut is not None and not fut.done():
            fut.set_result(False)

    async def close(self) -> None:
        self._closed = True
        await self.cancel()
        if self._reader_task is not None:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except (asyncio.CancelledError, Exception):
                pass
            self._reader_task = None
        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass


async def _synthesize_phrase(phrase: str) -> str:
    """Синтезировать одну фразу через TTS-соединение и вернуть PCM16 base64.

    Чанки Yandex приходят как отдельные base64-строки с padding, поэтому их
    нельзя просто склеивать строками: декодер остановится на первом «=».
    Собираем сырые байты и кодируем один раз.
    """
    raw = bytearray()

    async def collect(delta: str):
        raw.extend(base64.b64decode(delta))

    conn = LiveTTSConnection(on_delta=collect)
    try:
        await conn.speak(phrase, on_delta=collect)
    finally:
        await conn.close()
    return base64.b64encode(bytes(raw)).decode("ascii")


async def prewarm_fillers() -> None:
    """При старте бэкенда синтезировать 3 филлера тем же голосом AI_VOICE."""
    if not settings.fillers_enabled or not settings.ai_api_key or not settings.ai_folder_id:
        return
    async with _filler_lock:
        for idx, phrase in enumerate(FILLER_PHRASES):
            if idx in filler_bank:
                continue
            try:
                data = await _synthesize_phrase(phrase)
                if data:
                    filler_bank[idx] = data
                    logger.info("TTS filler %d ready (%d b64 chars)", idx, len(data))
            except Exception as e:
                logger.warning("TTS filler %d failed: %s", idx, type(e).__name__)
                break


def get_filler(turn_index: int = 0) -> Optional[str]:
    """Вернуть готовый филлер из памяти (или None, если прогрев ещё не завершён)."""
    if not settings.fillers_enabled or not filler_bank:
        return None
    return filler_bank.get(turn_index % len(filler_bank))


async def ensure_filler(turn_index: int = 0) -> Optional[str]:
    """Отдать филлер из банка; если прогрева не было — синтезировать на лету."""
    data = get_filler(turn_index)
    if data:
        return data
    if not settings.fillers_enabled or not settings.ai_api_key:
        return None
    async with _filler_lock:
        data = get_filler(turn_index)
        if data:
            return data
        idx = turn_index % len(FILLER_PHRASES)
        try:
            data = await _synthesize_phrase(FILLER_PHRASES[idx])
            if data:
                filler_bank[idx] = data
            return data or None
        except Exception as e:
            logger.warning("On-demand filler failed: %s", type(e).__name__)
            return None
