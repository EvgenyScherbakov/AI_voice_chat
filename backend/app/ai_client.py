"""AI platform clients: Responses API / Chat Completions and Realtime WS config."""
from __future__ import annotations

import logging
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Dict, List

import httpx
from openai import AsyncOpenAI

from .config import parse_search_domains, settings

logger = logging.getLogger(__name__)


def _project_root() -> Path:
    # backend/app/ai_client.py -> backend/app -> backend -> repo root
    return Path(__file__).resolve().parents[2]


@lru_cache(maxsize=16)
def _read_text_cached(path_str: str) -> str:
    path = Path(path_str)
    if not path.exists():
        logger.warning("Prompt/KB file not found: %s", path)
        return ""
    return path.read_text(encoding="utf-8").strip()


def _read_text_safe(path: Path) -> str:
    return _read_text_cached(str(path))


def _today_context() -> str:
    """Актуальная дата пересчитывается на каждый вызов (не кэшируется на сутки)."""
    today = date.today().isoformat()
    return (
        f"Технический контекст на текущий запрос: сегодня {today}. "
        "Считай эту дату текущей и не называй более позднюю дату текущей, "
        "не опирайся на обучающие данные при определении того, что уже прошло или только планируется."
    )


@lru_cache(maxsize=1)
def _base_system_prompt() -> str:
    root = _project_root()
    system = _read_text_safe(root / "backend" / "prompts" / "system.md")
    kb = _read_text_safe(root / "backend" / "kb" / "cik_faq.md")
    return f"{system}\n\n{kb}".strip() if kb else system


def load_system_prompt() -> str:
    """Системный промпт с актуальной датой на момент запроса."""
    return f"{_base_system_prompt()}\n\n{_today_context()}".strip()


def load_voice_search_instructions() -> str:
    """Инструкции для обязательного поиска и подготовки короткого голосового ответа."""
    voice = _read_text_safe(_project_root() / "backend" / "prompts" / "voice.md")
    return f"{load_system_prompt()}\n\n{voice}".strip() if voice else load_system_prompt()


def load_voice_instructions() -> str:
    """Инструкции STT/VAD-сессии: только распознавание речи, без ответов.

    Поиск, формирование ответа и озвучка выполняются на бэкенде: Responses API
    (с web_search по необходимости) и отдельное TTS-соединение.
    """
    today = date.today().isoformat()
    return (
        "Ты — голосовой интерфейс AI-ассистента ЦИК России (демонстрационный стенд). "
        "Сегодня " + today + ". "
        "Выполняй только распознавание входящей речи и Determination конца реплики. "
        "Не формируй и не озвучивай ответы, не вызывай инструменты."
    ).replace("Determination", "определение")


def _folder_model(model: str) -> str:
    model = (model or "").strip()
    if not model or model.startswith("gpt://"):
        return model
    folder = settings.ai_folder_id.strip()
    if not folder:
        # allow raw model for local mocking, but log
        logger.warning("AI_FOLDER_ID is empty; using model as-is")
        return model
    return f"gpt://{folder}/{model}"


def get_chat_model() -> str:
    """Модель для fallback-пути Chat Completions (SEARCH_ENABLED=false)."""
    return _folder_model(settings.ai_model.strip())


def get_responses_model() -> str:
    """Модель для Responses API с встроенным веб-поиском."""
    return _folder_model(settings.ai_search_model.strip())


def get_voice_answer_model() -> str:
    """Модель для голосовых ответов (AI_VOICE_ANSWER_MODEL или AI_SEARCH_MODEL)."""
    return _folder_model((settings.ai_voice_answer_model or "").strip() or get_responses_model())


def get_realtime_model() -> str:
    """Модель STT/VAD-сессии (микрофон и транскрипция)."""
    return _folder_model(settings.ai_realtime_model.strip())


def get_tts_model() -> str:
    """Модель чистого TTS-соединения (без LLM-рассуждений)."""
    return _folder_model(settings.tts_model.strip() or "speech-realtime-tts-live/latest")


def make_chat_client() -> AsyncOpenAI:
    base_url = settings.ai_base_url.rstrip("/") + "/v1"
    headers: Dict[str, str] = {}
    if settings.ai_folder_id:
        headers["OpenAI-Project"] = settings.ai_folder_id
    return AsyncOpenAI(
        api_key=settings.ai_api_key,
        base_url=base_url,
        default_headers=headers,
        timeout=httpx.Timeout(180.0, connect=10.0),
    )


def realtime_ws_url(model: str | None = None) -> str:
    base = settings.ai_base_url.rstrip("/")
    # Convert https://... to wss://...
    if base.startswith("https://"):
        ws_base = "wss://" + base[len("https://"):]
    elif base.startswith("http://"):
        ws_base = "ws://" + base[len("http://"):]
    else:
        ws_base = base
    model = model or get_realtime_model()
    from urllib.parse import quote
    return f"{ws_base}/v1/realtime/openai?model={quote(model, safe='')}"


def realtime_headers() -> Dict[str, str]:
    # Per spec: Authorization: Api-Key {KEY}
    return {"Authorization": f"Api-Key {settings.ai_api_key}"}


def build_chat_messages(history: List[Dict[str, str]]) -> List[Dict[str, str]]:
    """Fallback (Chat Completions): system + санитизированная история."""
    messages: List[Dict[str, str]] = [{"role": "system", "content": load_system_prompt()}]
    for m in history:
        role = (m.get("role") or "").strip().lower()
        content = (m.get("content") or "").strip()
        if role not in ("user", "assistant") or not content:
            continue
        messages.append({"role": role, "content": content})
    return messages


def build_responses_input(history: List[Dict[str, str]]) -> List[Dict[str, str]]:
    """Responses API input: только user/assistant, без system/developer."""
    items: List[Dict[str, str]] = []
    for m in history:
        role = (m.get("role") or "").strip().lower()
        content = (m.get("content") or "").strip()
        if role not in ("user", "assistant") or not content:
            continue
        items.append({"role": role, "content": content})
    return items


def _region_filter():
    region = (settings.search_region or "").strip()
    if not region:
        return None
    return {"region": int(region) if region.isdigit() else region}


def get_responses_tools() -> List[Dict[str, object]]:
    """Встроенный серверный инструмент веб-поиска для Responses API."""
    if not settings.search_enabled:
        return []
    filters: Dict[str, object] = {}
    domains = parse_search_domains(settings.search_domains)
    if domains:
        filters["allowed_domains"] = domains
    region = _region_filter()
    if region is not None:
        filters["user_location"] = region
    tool: Dict[str, object] = {
        "type": "web_search",
        "search_context_size": settings.search_context_size,
    }
    if filters:
        tool["filters"] = filters
    return [tool]


def requires_web_search(history: List[Dict[str, str]]) -> bool:
    """Определить запросы, где нельзя отвечать из памяти до поиска."""
    if not settings.search_enabled or not history:
        return False
    text = (history[-1].get("content") or "").lower()
    is_followup = len(text) < 40 or text.startswith(("а ", "и ", "расскажи", "подробнее", "а когда", "а как", "а где", "а что", "а почему"))
    # Для follow-up проверяем и предыдущую user-реплику — если там были маркеры свежести, поиск нужен.
    prev_text = ""
    if is_followup and len(history) >= 2:
        for m in reversed(history[:-1]):
            if m.get("role") == "user":
                prev_text = (m.get("content") or "").lower()
                break
    markers = (
        "последн", "актуаль", "сегодня", "сейчас", "текущ", "новост",
        "что измен", "изменил", "проходил", "проводил", "состоял",
        "будет проход", "предстоящ", "в 2026", "в 2027", "в 2028",
        "в этом году", "в прошлом году", "в следующем году", "дата",
        "срок", "календар", "на данный момент", "кто ", "председател",
        "руководител", "состав цик", "главный",
    )
    combined = text + " " + prev_text
    return any(marker in combined for marker in markers)


def get_voice_tools() -> List[Dict[str, object]]:
    """Общий для текста и голоса whitelist доменов (используется в поиске бэкенда)."""
    if not settings.search_enabled:
        return []
    return [
        {
            "type": "function",
            "name": "web_search",
            "description": "Поиск в интернете",
            "parameters": {"hosts": parse_search_domains(settings.search_domains)},
        }
    ]
