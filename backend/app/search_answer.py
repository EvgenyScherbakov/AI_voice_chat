"""Обязательный веб-поиск перед голосовым ответом.

Realtime-протокол платформы не поддерживает принудительный вызов встроенного
поиска (tool_choice игнорируется, а серверная функция web_search не возвращает
результат). Поэтому поиск и формирование ответа выполняются через Responses API
с tool_choice="required" до того, как текст будет передан в Realtime TTS.
"""
from __future__ import annotations

import logging
import re
from datetime import date
from typing import Any, Dict, List

from .ai_client import (
    get_chat_model,
    get_responses_model,
    get_responses_tools,
    load_voice_search_instructions,
    make_chat_client,
)
from .chat import _as_dict, _extract_citations, _extract_whitelisted_urls, _merge_citations
from .config import parse_search_domains, settings

logger = logging.getLogger(__name__)

_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_URL_RE = re.compile(r"https?://[^\s)\]\"'`<>]+", re.IGNORECASE)
_DATE_QUESTION_RE = re.compile(
    r"(какая|какое|какой)\s+сегодня\s+(дата|число|год)|"
    r"какая\s+дата\s+сейчас|сколько\s+сегодня|какой\s+сейчас\s+год|"
    r"какой\s+сегодня\s+день",
    re.IGNORECASE,
)


def _response_text(resp: Any) -> str:
    d = _as_dict(resp)
    text = d.get("output_text")
    if isinstance(text, str) and text.strip():
        return text.strip()
    parts: List[str] = []
    for item in d.get("output") or []:
        it = _as_dict(item)
        if it.get("type") != "message":
            continue
        for part in it.get("content") or []:
            p = _as_dict(part)
            if p.get("type") == "output_text" and isinstance(p.get("text"), str):
                parts.append(p["text"])
    return "\n".join(parts).strip()


def spoken_text(text: str) -> str:
    """Очистить ответ для озвучивания: без markdown и URL."""
    cleaned = _MD_LINK_RE.sub(r"\1", text or "")
    cleaned = _URL_RE.sub("", cleaned)
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\n{2,}", "\n", cleaned)
    return cleaned.strip()


async def search_and_answer(question: str) -> tuple[str, List[Dict[str, str]], bool]:
    """Вернуть (готовый короткий ответ для озвучки, источники, был ли поиск)."""
    # Вопрос о текущей дате не требует поиска: дата берётся из системных часов,
    # а не из обучающих данных модели.
    if _DATE_QUESTION_RE.search(question or ""):
        return f"Сегодня {date.today().isoformat()}. Чем могу помочь по вопросам выборов?", [], False

    client = make_chat_client()
    instructions = load_voice_search_instructions()
    input_items = [{"role": "user", "content": question}]

    if settings.search_enabled:
        resp = None
        for attempt in range(2):
            prompt = input_items if attempt == 0 else [
                {"role": "user", "content": "Сначала выполните обязательный веб-поиск по официальным источникам, затем ответьте на вопрос: " + question}
            ]
            resp = await client.responses.create(
                model=get_responses_model(),
                instructions=instructions,
                input=prompt,
                tools=get_responses_tools(),
                tool_choice="required",
                temperature=0.3,
                max_output_tokens=500,
                stream=False,
                store=False,
            )
            d = _as_dict(resp)
            searched = any(
                (_as_dict(it).get("type") or "").startswith("web_search_call")
                for it in (d.get("output") or [])
            )
            if searched:
                break
        d = _as_dict(resp)
        raw_text = _response_text(resp)
        citations = _merge_citations(
            _extract_citations(d),
            _extract_whitelisted_urls(raw_text, parse_search_domains(settings.search_domains)),
        )
        text = spoken_text(raw_text)
        logger.info("Voice search: searched=%s sources=%d chars=%d", searched, len(citations), len(text))
        return text, citations, searched

    # SEARCH_ENABLED=false: сохранём работоспособность голосового режима без поиска
    resp = await client.chat.completions.create(
        model=get_chat_model(),
        messages=[
            {"role": "system", "content": instructions},
            *input_items,
        ],
        temperature=0.3,
        max_tokens=500,
    )
    content = _as_dict((_as_dict(resp).get("choices") or [{}])[0].get("message")).get("content") or ""
    return spoken_text(str(content)), [], False
