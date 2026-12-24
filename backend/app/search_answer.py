"""Голосовые ответы: умный выбор веб-поиска, потоковая генерация и кэш.

Двухстадийная схема «поиск/ответ → отдельный TTS» сохранена: нативный
web_search в Realtime на платформе работает ненадёжно (tool_choice игнорируется,
серверная функция не возвращает результат — см. комментарий в voice.py).
Поэтому Responses API вызывается на бэкенде, а готовые предложения уходят
в чистый TTS по мере генерации (конвейер).
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from datetime import date
from typing import Any, AsyncGenerator, Dict, List, Optional

from .ai_client import (
    build_responses_input,
    get_chat_model,
    get_responses_model,
    get_responses_tools,
    get_voice_answer_model,
    load_voice_search_instructions,
    make_chat_client,
)
from .chat import (
    UPSTREAM_TIMEOUT,
    _as_dict,
    _extract_citations,
    _extract_whitelisted_urls,
    _merge_citations,
)
from .config import parse_search_domains, settings

logger = logging.getLogger(__name__)

_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_URL_RE = re.compile(r"https?://[^\s)\]\"'`<>]+", re.IGNORECASE)
_BARE_DOMAIN_RE = re.compile(r"(?<![A-Za-z0-9/.-])(?:[a-z0-9-]+\.)+(?:ru|com|org|net|info)\b", re.IGNORECASE)
_PUNCT_RE = re.compile(r"[.,;:!?…()\[\]«»\"'`]+")
_SPACE_RE = re.compile(r"\s+")

# Регулярка «свежести» для VOICE_SEARCH_MODE=smart (актуальные данные, персоналии, состав)
_FRESHNESS_RE = re.compile(
    r"(сегодня|сейчас|последн|новост|актуальн|когда|дата|число|год|изменени"
    r"|кто\s+(сейчас|является|возглавляет|главный|руководит)|председатель|руководитель"
    r"|состав\s+цик|секретар[ья]|заместител|члены\s+цик|назначенный|избранный)",
    re.IGNORECASE,
)
_NEWS_RE = re.compile(
    r"(новост|последн|актуальн|сегодня|сейчас|состоял|проходил|проводил|итог|результат)",
    re.IGNORECASE,
)
_DATE_QUESTION_RE = re.compile(
    r"(какая|какое|какой)\s+сегодня\s+(дата|число|год)|"
    r"какая\s+дата\s+сейчас|сколько\s+сегодня|какой\s+сейчас\s+год|"
    r"какой\s+сегодня\s+день",
    re.IGNORECASE,
)

# Страховочный пост-фильтр «отправки на сайт» для голосовых ответов
_DEFLECTION_RE = re.compile(
    r"(подробнее|более подробн|больше информации).{0,40}(на\s+(официальном\s+)?сайте|вы\s+можете\s+найти)"
    r"|уточняйте\s+на|обратитесь\s+на\s+сайт",
    re.IGNORECASE,
)

# Граница предложения: пунктуация + пробел или конец текста
_SENT_END_RE = re.compile(r"[.!?…]+(?=\s|$)")
_ABBREVS = {
    "т", "д", "г", "гг", "ул", "кв", "обл", "ст", "ч", "п", "пп",
    "рис", "прим", "им", "с", "стр", "напр", "др", "т.д", "т.п", "т.е", "т.ч",
}

# Кэш ответов: normalized_question -> (answer, sources, ts, ttl_seconds)
_cache: Dict[str, tuple[str, List[Dict[str, str]], float, float]] = {}
_CACHE_MAX = 500
_NEWS_TTL_CAP = 120.0

# Вопросы с чипсов на главном экране + частые вопросы из базы знаний
PREWARM_QUESTIONS = [
    "Как найти свой избирательный участок?",
    "Что такое «Мобильный избиратель»?",
    "Как проголосовать по месту пребывания?",
    "Какие документы нужны для голосования?",
    "Как проголосовать на дому?",
    "Что такое дистанционное электронное голосование?",
    "Кто может быть наблюдателем на выборах?",
    "Как проходит голосование на избирательном участке?",
]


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
    """Очистить ответ для озвучивания: без markdown, URL и пустых скобок."""
    cleaned = _MD_LINK_RE.sub(r"\1", text or "")
    cleaned = _URL_RE.sub("", cleaned)
    cleaned = _BARE_DOMAIN_RE.sub("", cleaned)
    cleaned = re.sub(r"\(\s*\)", "", cleaned)
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\s+([,.;:!?»)])", r"\1", cleaned)
    cleaned = re.sub(r"\n{2,}", "\n", cleaned)
    return cleaned.strip()


def normalize_question(text: str) -> str:
    """Нормализация вопроса для ключа кэша."""
    s = (text or "").lower().replace("ё", "е")
    s = _PUNCT_RE.sub(" ", s)
    return _SPACE_RE.sub(" ", s).strip()


def history_fingerprint(history: List[Dict[str, str]]) -> str:
    """Краткий fingerprint последней пары user/assistant для ключа кэша."""
    if not history:
        return ""
    last_user = ""
    last_assistant = ""
    for m in reversed(history):
        role = (m.get("role") or "").strip().lower()
        content = (m.get("content") or "").strip()
        if role == "assistant" and not last_assistant:
            last_assistant = content
        elif role == "user" and not last_user:
            last_user = content
        if last_user and last_assistant:
            break
    if not last_user and not last_assistant:
        return ""
    combined = f"{normalize_question(last_user)}|{normalize_question(last_assistant)[:200]}"
    return hashlib.sha1(combined.encode("utf-8")).hexdigest()[:16]


def cache_key(question: str, history: Optional[List[Dict[str, str]]] = None) -> str:
    """Ключ кэша с учётом контекста."""
    fp = history_fingerprint(history)
    if fp:
        return f"{normalize_question(question)}:{fp}"
    return normalize_question(question)


def is_deflection(text: str) -> bool:
    """Чистая отправка пользователя на сайт (страховочный фильтр)."""
    if not text:
        return False
    return _DEFLECTION_RE.search(text.strip()) is not None


def _tool_choice_for(question: str) -> str:
    mode = settings.voice_search_mode
    if mode == "always" or not settings.search_enabled:
        return "required" if settings.search_enabled else "auto"
    if mode == "auto":
        return "auto"
    return "required" if needs_fresh_data(question) else "auto"


def needs_fresh_data(text: str) -> bool:
    """Свежий/меняющийся вопрос: имеет смысл объявить поиск и включить филлер."""
    return bool(_FRESHNESS_RE.search(text or ""))


def _is_abbreviation_boundary(word: str) -> bool:
    """Не резать предложения на русских сокращениях и инициалах."""
    w = word.strip()
    if not w:
        return False
    if re.fullmatch(r"[А-ЯA-Z]\.", w):
        return True  # инициал: «А. С. Пушкин»
    if re.fullmatch(r"\d+\.", w):
        return True  # нумерация списка
    bare = w.rstrip(".!?…").lower()
    return bare in _ABBREVS


def _has_partial_link(buffer: str) -> bool:
    """Подождать остаток markdown-ссылки/скобки, прежде чем резать предложение."""
    tail = buffer[-160:]
    if tail.count("(") > tail.count(")"):
        return True
    if re.search(r"\[[^\]]+\]\($", tail):
        return True
    return False


def _first_comma_cut(text: str) -> int:
    """Позиция после запятой, где уже набрано 8+ слов и осталось 2+ слова."""
    for m in re.finditer(r",", text):
        before = text[:m.start()].split()
        after = text[m.end():].split()
        if len(before) >= 8 and len(after) >= 2:
            return m.end()
    return 0


def split_sentences(buffer: str, final: bool = False, first_segment: bool = False) -> tuple[List[str], str]:
    """Извлечь готовые предложения из буфера, вернуть (предложения, остаток).

    Не режет на сокращениях (т.д., т.п., г., инициалы) и не режет незакрытые ссылки.
    При first_segment=True и длинном буфере без завершённого предложения режет
    на ближайшей запятой после 8+ слов, чтобы TTS стартовал раньше.
    """
    out: List[str] = []
    start = 0
    for m in _SENT_END_RE.finditer(buffer):
        end = m.end()
        if end <= start:
            continue
        chunk = buffer[start:end]
        words = chunk.split()
        if words and _is_abbreviation_boundary(words[-1]):
            continue
        if _has_partial_link(chunk):
            continue
        out.append(chunk)
        start = end
    rest = buffer[start:]
    if first_segment and not out and not final and len(rest.split()) >= 10:
        cut = _first_comma_cut(rest)
        if cut:
            chunk = rest[:cut]
            words = chunk.split()
            if words and not _is_abbreviation_boundary(words[-1]) and not _has_partial_link(chunk):
                out.append(chunk)
                rest = rest[cut:]
    if final and rest.strip() and not _has_partial_link(rest):
        out.append(rest)
        rest = ""
    return out, rest


SHORT_ANSWER_CHARS = 200


def answer_sentences(text: str, batch_short: bool = True) -> List[str]:
    """Предложения для готового (нестримингового) ответа.

    Короткий ответ (<200 символов) отдаётся одной фразой — меньше пауз TTS
    и не рвём интонацию на несколько запросов.
    """
    clean = spoken_text(text)
    if not clean:
        return []
    if batch_short and len(clean) < SHORT_ANSWER_CHARS:
        return [clean]
    sentences, _ = split_sentences(clean, final=True)
    return [clean_s for clean_s in (spoken_text(s) for s in sentences) if clean_s]


def _cache_get(key: str) -> Optional[tuple[str, List[Dict[str, str]], Optional[List[str]]]]:
    if settings.voice_cache_ttl <= 0:
        return None
    entry = _cache.get(key)
    if not entry:
        return None
    answer, sources, ts, ttl = entry[:4]
    segments = entry[4] if len(entry) > 4 else None
    if time.monotonic() - ts > ttl:
        _cache.pop(key, None)
        return None
    return answer, sources, segments


def _cache_set(
    key: str,
    answer: str,
    sources: List[Dict[str, str]],
    question: str,
    segments: Optional[List[str]] = None,
) -> None:
    ttl = float(settings.voice_cache_ttl)
    if ttl <= 0 or not answer:
        return
    # Не кэшируем ответы с «сегодня»; новостные вопросы держим с коротким TTL.
    if "сегодня" in answer.lower():
        return
    if _NEWS_RE.search(question or ""):
        ttl = min(ttl, _NEWS_TTL_CAP)
    norm = normalize_question(key)
    if len(_cache) >= _CACHE_MAX and norm not in _cache:
        oldest = min(_cache, key=lambda k: _cache[k][2])
        _cache.pop(oldest, None)
    _cache[norm] = (answer, sources, time.monotonic(), ttl, segments)


def clear_cache() -> None:
    _cache.clear()


async def stream_answer(
    question: str, history: Optional[List[Dict[str, str]]] = None
) -> AsyncGenerator[Dict[str, Any], None]:
    """Потоковый голосовой ответ с учётом истории диалога.

    События:
      meta      — {searched, cache_hit, tool_choice}
      searching — поиск реально начался
      sentence  — {text} готовое предложение для озвучки (уже без URL/markdown)
      sources   — {items: [{url, title}]}
      done      — {text, searched, cache_hit}
      error     — {message}
    """
    q = (question or "").strip()
    if not q:
        return

    # Быстрый путь по системным часам — дата не берётся из обучающих данных.
    if _DATE_QUESTION_RE.search(q):
        answer = f"Сегодня {date.today().isoformat()}. Чем могу помочь по вопросам выборов?"
        yield {"type": "meta", "searched": False, "cache_hit": False, "tool_choice": "auto"}
        yield {"type": "sentence", "text": answer}
        yield {"type": "sources", "items": []}
        yield {"type": "done", "text": answer, "searched": False, "cache_hit": False}
        return

    key = cache_key(q, history)
    # Тот же вопрос подряд: история меняет ключ, но ответ уже есть — отдаём его
    # из кэша (вместе с записанными сегментами и готовым аудио).
    prev_user = ""
    for m in reversed(history or []):
        if (m.get("role") or "").strip().lower() == "user":
            prev_user = m.get("content") or ""
            break
    if prev_user and normalize_question(prev_user) == normalize_question(q):
        key = cache_key(q, None)
    hit = _cache_get(key)
    if hit is not None:
        answer, sources, segments = hit
        logger.info("Voice cache hit: %r", q[:100])
        yield {"type": "meta", "searched": False, "cache_hit": True, "tool_choice": "auto"}
        for clean in (segments or answer_sentences(answer)):
            yield {"type": "sentence", "text": clean}
        yield {"type": "sources", "items": sources}
        yield {"type": "done", "text": answer, "searched": False, "cache_hit": True}
        return

    client = make_chat_client()
    instructions = load_voice_search_instructions()
    tool_choice = _tool_choice_for(q)
    input_items: List[Dict[str, str]] = build_responses_input(history or [])
    input_items.append({"role": "user", "content": q})

    if not settings.search_enabled:
        # Fallback без веб-поиска.
        try:
            messages: List[Dict[str, str]] = [{"role": "system", "content": instructions}]
            messages.extend(input_items)
            resp = await client.chat.completions.create(
                model=get_chat_model(),
                messages=messages,
                temperature=0.3,
                max_tokens=settings.voice_max_output_tokens,
                timeout=UPSTREAM_TIMEOUT,
            )
            content = _as_dict((_as_dict(resp).get("choices") or [{}])[0].get("message")).get("content") or ""
            answer = spoken_text(str(content))
        except Exception as e:
            logger.exception("Voice fallback failed: %s", type(e).__name__)
            yield {"type": "error", "message": "Не удалось получить ответ. Попробуйте ещё раз."}
            return
        yield {"type": "meta", "searched": False, "cache_hit": False, "tool_choice": "auto"}
        for clean in answer_sentences(answer):
            yield {"type": "sentence", "text": clean}
        yield {"type": "sources", "items": []}
        yield {"type": "done", "text": answer, "searched": False, "cache_hit": False}
        return

    yield {"type": "meta", "searched": False, "cache_hit": False, "tool_choice": tool_choice}

    try:
        stream = await client.responses.create(
            model=get_voice_answer_model(),
            instructions=instructions,
            input=input_items,
            tools=get_responses_tools(),
            tool_choice=tool_choice,
            temperature=0.3,
            max_output_tokens=settings.voice_max_output_tokens,
            stream=True,
            store=False,
            timeout=UPSTREAM_TIMEOUT,
        )
    except Exception as e:
        logger.exception("Voice responses.create failed: %s", type(e).__name__)
        yield {"type": "error", "message": "Не удалось получить ответ. Попробуйте ещё раз."}
        return

    buffer = ""
    raw_text = ""
    citations: List[Dict[str, str]] = []
    searched = False
    search_announced = False
    failed = False
    first_segment_pending = True
    emitted: List[str] = []

    try:
        async for event in stream:
            d = _as_dict(event)
            et = d.get("type") or ""
            item = _as_dict(d.get("item"))
            item_type = item.get("type") or ""

            if (et in ("response.output_item.added", "response.output_item.done") and item_type == "web_search_call") or et in (
                "response.web_search_call.in_progress", "response.web_search_call.searching"
            ):
                searched = True
                if not search_announced:
                    search_announced = True
                    yield {"type": "searching"}

            if et == "response.output_text.delta":
                delta = d.get("delta")
                if isinstance(delta, str) and delta:
                    raw_text += delta
                    if len(raw_text) <= 8000:
                        # URL/markdown убираем до разбиения на предложения, иначе
                        # точки в доменах (cikrf.ru) создают ложные границы.
                        buffer = spoken_text(buffer + delta)
                        sentences, buffer = split_sentences(buffer, first_segment=first_segment_pending)
                        for sent in sentences:
                            clean = spoken_text(sent)
                            if clean:
                                first_segment_pending = False
                                emitted.append(clean)
                                yield {"type": "sentence", "text": clean}

            if et in ("response.output_text.done", "response.output_item.done", "response.completed"):
                citations = _merge_citations(citations, _extract_citations(_as_dict(d.get("response")) or d))

            if et in ("response.failed", "response.incomplete", "error"):
                obj = _as_dict(d.get("response")) or d
                err = _as_dict(obj.get("error"))
                details = _as_dict(obj.get("incomplete_details"))
                logger.warning(
                    "Voice responses %s: error=%s reason=%s",
                    et, err.get("message"), details.get("reason"),
                )
                failed = True
                break

            if et == "response.completed":
                break
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.exception("Voice stream interrupted: %s", type(e).__name__)
        failed = True
    finally:
        try:
            await stream.close()
        except Exception:
            pass

    if failed:
        yield {"type": "error", "message": "Не удалось получить ответ. Попробуйте ещё раз."}
        return

    sentences, _ = split_sentences(buffer, final=True, first_segment=first_segment_pending)
    for sent in sentences:
        clean = spoken_text(sent)
        if clean:
            first_segment_pending = False
            emitted.append(clean)
            yield {"type": "sentence", "text": clean}

    full_text = spoken_text(raw_text)
    if not citations and searched:
        citations = _extract_whitelisted_urls(raw_text, parse_search_domains(settings.search_domains))
    _cache_set(key, full_text, citations, q, segments=emitted or answer_sentences(full_text))
    logger.info("Voice answer: searched=%s tool_choice=%s sources=%d chars=%d", searched, tool_choice, len(citations), len(full_text))
    yield {"type": "sources", "items": citations}
    yield {"type": "done", "text": full_text, "searched": searched, "cache_hit": False}


async def search_and_answer(
    question: str, history: Optional[List[Dict[str, str]]] = None
) -> tuple[str, List[Dict[str, str]], bool]:
    """Совместимая обёртка: полный ответ, источники, флаг поиска."""
    text = ""
    sources: List[Dict[str, str]] = []
    searched = False
    async for ev in stream_answer(question, history=history):
        if ev["type"] == "sentence":
            text = (text + " " + ev["text"]).strip()
        elif ev["type"] == "sources":
            sources = ev["items"]
        elif ev["type"] == "done":
            searched = bool(ev.get("searched"))
            text = ev.get("text") or text
        elif ev["type"] == "error":
            raise RuntimeError(ev.get("message") or "voice answer error")
    return text, sources, searched


async def prewarm_cache() -> None:
    """Прогреть кэш топ-вопросами в фоне (не блокирует старт приложения)."""
    sem = asyncio.Semaphore(2)
    answers: List[tuple[str, str, List[Dict[str, str]]]] = []

    async def one(q: str):
        async with sem:
            try:
                text, sources, _searched = await search_and_answer(q)
                if text:
                    answers.append((q, text, sources))
            except Exception as e:
                logger.debug("Prewarm failed for %r: %s", q[:60], type(e).__name__)

    await asyncio.gather(*(one(q) for q in PREWARM_QUESTIONS), return_exceptions=True)
    logger.info("Voice cache prewarmed: %d entries", len(_cache))

    # Сразу синтезируем аудио-версии прогретых ответов в общий audio-кэш TTS.
    # Заодно фиксируем сегменты кэш-ответа, чтобы повтор отдавал те же фразы.
    try:
        from .tts_live import prewarm_phrases

        phrases: List[str] = []
        for q, text, sources in answers:
            key = cache_key(q, None)
            segments = answer_sentences(text)
            _cache_set(key, text, sources, q, segments=segments)
            entry = _cache_get(key)
            if entry is not None and entry[2]:
                phrases.extend(entry[2])
        if phrases:
            await prewarm_phrases(phrases)
    except Exception as e:
        logger.warning("Voice audio prewarm failed: %s", type(e).__name__)
