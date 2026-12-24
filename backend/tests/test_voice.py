import asyncio
from datetime import date
from types import SimpleNamespace

from backend.app import search_answer as sa
from backend.app import tts_live
from backend.app.ai_client import load_system_prompt, load_voice_instructions
from backend.app.config import settings
from backend.app.tts_live import _build_tts_session_update
from backend.app.voice import _build_session_update, _is_web_search_call, _origin_ok


class FakeHeaders(dict):
    def get(self, key, default=None):
        for k, v in self.items():
            if k.lower() == key.lower():
                return v
        return default


class FakeWebSocket:
    def __init__(self, headers):
        self.headers = FakeHeaders(headers)


class FakeStream:
    def __init__(self, iterable):
        self._it = iterable.__aiter__()

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self._it.__anext__()

    async def close(self):
        pass


def test_session_update_payload():
    upd = _build_session_update()
    assert upd["type"] == "session.update"
    s = upd["session"]
    assert s["type"] == "realtime"
    assert s["output_modalities"] == ["audio"]
    assert s["audio"]["input"]["format"]["type"] == "audio/pcm"
    assert s["audio"]["input"]["format"]["rate"] == settings.voice_sample_rate
    vd = s["audio"]["input"]["turn_detection"]
    assert vd["type"] == "server_vad"
    assert vd["threshold"] == settings.vad_threshold
    assert vd["silence_duration_ms"] == settings.vad_silence_ms
    assert vd["prefix_padding_ms"] == 300
    assert s["audio"]["output"]["voice"] == settings.ai_voice
    # STT-сессия не генерирует ответы: поиск и TTS вынесены на бэкенд
    assert "tools" not in s
    assert "tool_choice" not in s
    assert date.today().isoformat() in load_voice_instructions()
    assert date.today().isoformat() in load_system_prompt()


def test_tts_session_update_is_output_only():
    s = _build_tts_session_update()["session"]
    assert s["output_modalities"] == ["audio"]
    assert "input" not in s["audio"]
    assert "turn_detection" not in s["audio"]
    assert s["audio"]["output"]["voice"] == settings.ai_voice
    assert s["audio"]["output"]["format"]["rate"] == settings.voice_sample_rate


def test_sentence_splitting_keeps_abbreviations():
    text = (
        "Выборы прошли в г. Москве и т.д. "
        "См. подробности у И. Иванова. "
        "Единый день голосования — 20 сентября!"
    )
    sentences, rest = sa.split_sentences(text, final=True)
    assert rest == ""
    assert len(sentences) == 3
    assert "г. Москве и т.д." in sentences[0]
    assert "И. Иванова." in sentences[1]
    assert "20 сентября!" in sentences[2]


def test_spoken_text_strips_urls_and_markdown():
    cleaned = sa.spoken_text("См. [сайт ЦИК](https://cikrf.ru/news/1) и http://example.org/page.")
    assert "http" not in cleaned
    assert "](https" not in cleaned
    assert "сайт ЦИК" in cleaned
    assert "()" not in cleaned
    assert sa.spoken_text("Официальный сайт cikrf.ru.") == "Официальный сайт."
    assert "Газета.Ru" in sa.spoken_text("Материалы «Газета.Ru» (https://www.gazeta.ru/a).")


def test_cache_normalization_and_ttl(monkeypatch):
    sa.clear_cache()
    monkeypatch.setattr(sa.settings, "voice_cache_ttl", 60)
    sa._cache_set("Как найти участок?", "Ответ один.", [], "Как найти участок?")
    assert sa._cache_get(sa.normalize_question("как найти, участок?")) is not None
    # Ответ с «сегодня» не кэшируется
    sa._cache_set("q2", "Сегодня 2026-12-24.", [], "новости")
    assert sa._cache_get("q2") is None
    # Новостной вопрос получает короткий TTL
    sa._cache_set("q3", "Прошли выборы.", [], "последние новости")
    assert sa._cache["q3"][3] <= sa._NEWS_TTL_CAP
    monkeypatch.setattr(sa.settings, "voice_cache_ttl", 0)
    assert sa._cache_get("q3") is None
    sa.clear_cache()


def test_tool_choice_modes(monkeypatch):
    monkeypatch.setattr(sa.settings, "voice_search_mode", "always")
    assert sa._tool_choice_for("Что такое ДЭГ?") == "required"
    monkeypatch.setattr(sa.settings, "voice_search_mode", "auto")
    assert sa._tool_choice_for("Какие выборы проходили в 2026 году?") == "auto"
    monkeypatch.setattr(sa.settings, "voice_search_mode", "smart")
    assert sa._tool_choice_for("Какие выборы проходили в 2026 году?") == "required"
    assert sa._tool_choice_for("Что такое Мобильный избиратель?") == "auto"


def test_stream_answer_smart_kb_question_no_search(monkeypatch):
    sa.clear_cache()
    captured = {}
    events = [
        {"type": "response.output_text.delta", "delta": "Механизм «Мобильный избиратель» позволяет проголосовать"},
        {"type": "response.output_text.delta", "delta": " на другом участке. Заявление подаётся заранее."},
        {"type": "response.completed"},
    ]

    async def _gen():
        for ev in events:
            yield ev

    class FakeResponses:
        async def create(self, **kwargs):
            captured.update(kwargs)
            return FakeStream(_gen())

    monkeypatch.setattr(sa.settings, "search_enabled", True)
    monkeypatch.setattr(sa.settings, "voice_search_mode", "smart")
    monkeypatch.setattr(sa.settings, "voice_cache_ttl", 0)
    monkeypatch.setattr(sa, "make_chat_client", lambda: SimpleNamespace(responses=FakeResponses()))

    out = asyncio.run(_collect(sa.stream_answer("Что такое Мобильный избиратель?")))
    assert captured["tool_choice"] == "auto"
    assert captured["stream"] is True
    assert captured["store"] is False
    assert captured["max_output_tokens"] == settings.voice_max_output_tokens
    assert [e["type"] for e in out] == ["meta", "sentence", "sentence", "sources", "done"]
    assert out[-1]["searched"] is False
    assert "Мобильный избиратель" in out[1]["text"]


def test_stream_answer_fresh_question_forces_search_and_sources(monkeypatch):
    sa.clear_cache()
    captured = {}

    async def _gen():
        yield {"type": "response.web_search_call.searching"}
        yield {"type": "response.output_text.delta", "delta": "Единый день голосования — 20 сентября. "}
        yield {"type": "response.output_text.delta", "delta": "Подробнее: https://cikrf.ru/news/1"}
        yield {
            "type": "response.completed",
            "response": {
                "output": [{
                    "type": "message",
                    "content": [{
                        "type": "output_text",
                        "text": "Единый день голосования — 20 сентября.",
                        "annotations": [{"type": "url_citation", "url": "https://cikrf.ru/news/1", "title": "ЦИК"}],
                    }],
                }]
            },
        }

    class FakeResponses:
        async def create(self, **kwargs):
            captured.update(kwargs)
            return FakeStream(_gen())

    monkeypatch.setattr(sa.settings, "search_enabled", True)
    monkeypatch.setattr(sa.settings, "voice_search_mode", "smart")
    monkeypatch.setattr(sa.settings, "voice_cache_ttl", 0)
    monkeypatch.setattr(sa.settings, "search_domains", "cikrf.ru,gosuslugi.ru,izbirkom.ru")
    monkeypatch.setattr(sa, "make_chat_client", lambda: SimpleNamespace(responses=FakeResponses()))

    out = asyncio.run(_collect(sa.stream_answer("Какие выборы проходили в 2026 году?")))
    assert captured["tool_choice"] == "required"
    assert captured["tools"][0]["type"] == "web_search"
    assert captured["tools"][0]["filters"]["allowed_domains"] == ["cikrf.ru", "gosuslugi.ru", "izbirkom.ru"]
    assert captured["store"] is False
    assert date.today().isoformat() in captured["instructions"]
    assert "searching" in [e["type"] for e in out]
    assert out[-2]["items"] == [{"url": "https://cikrf.ru/news/1", "title": "ЦИК"}]
    assert out[-1]["searched"] is True
    assert all("https://" not in e.get("text", "") for e in out if e["type"] == "sentence")


def test_cache_hit_skips_search(monkeypatch):
    sa.clear_cache()
    monkeypatch.setattr(sa.settings, "voice_cache_ttl", 3600)
    sa._cache_set("что такое мобильный избиратель", "Это голосование на другом участке.", [{"url": "https://cikrf.ru/a", "title": ""}], "q")
    monkeypatch.setattr(sa, "make_chat_client", lambda: (_ for _ in ()).throw(AssertionError("должен быть cache hit")))
    out = asyncio.run(_collect(sa.stream_answer("Что такое «Мобильный избиратель»?")))
    assert out[0]["cache_hit"] is True
    assert out[1]["text"] == "Это голосование на другом участке."
    assert out[-2]["items"] == [{"url": "https://cikrf.ru/a", "title": ""}]
    assert out[-1]["searched"] is False
    sa.clear_cache()


def test_voice_date_question_uses_current_date():
    out = asyncio.run(_collect(sa.stream_answer("Какая сегодня дата?")))
    assert date.today().isoformat() in out[1]["text"]
    assert out[-1]["searched"] is False


def test_filler_bank_uses_same_voice(monkeypatch):
    monkeypatch.setattr(tts_live, "filler_bank", {0: "AAAA"})
    monkeypatch.setattr(tts_live.settings, "fillers_enabled", True)
    assert tts_live.get_filler(5) == "AAAA"
    monkeypatch.setattr(tts_live.settings, "fillers_enabled", False)
    assert tts_live.get_filler(0) is None


def test_synthesize_phrase_joins_pcm_without_breaking_base64(monkeypatch):
    import base64

    chunks = [b"a" * 100, b"b" * 50, b"c" * 1]

    class FakeConn:
        def __init__(self, on_delta=None):
            pass

        async def speak(self, phrase, on_delta=None):
            for c in chunks:
                await on_delta(base64.b64encode(c).decode("ascii"))
            return True

        async def close(self):
            pass

    monkeypatch.setattr(tts_live, "LiveTTSConnection", FakeConn)
    out = asyncio.run(tts_live._synthesize_phrase("тест"))
    # Строковая склейка base64 потеряла бы всё после первого «=»
    assert base64.b64decode(out) == b"".join(chunks)


def test_tts_waits_for_configured_voice(monkeypatch):
    monkeypatch.setattr(tts_live.settings, "ai_voice", "sofia")
    conn = tts_live.LiveTTSConnection()
    # Голос по умолчанию (denis) не должен считаться готовностью
    conn._check_voice_ready({"session": {"audio": {"output": {"voice": "denis"}}}})
    assert not conn._voice_ready.is_set()
    conn._check_voice_ready({"session": {"audio": {"output": {"voice": "sofia"}}}})
    assert conn._voice_ready.is_set()


def test_audio_cache_hit_returns_chunks_without_tts():
    import base64

    tts_live.clear_audio_cache()
    text = "Проверка аудио-кэша."
    chunks = [b"\x01\x00" * 10, b"\x02\x00" * 5]

    class NoTTSConnection(tts_live.LiveTTSConnection):
        async def connect(self):  # noqa: D401
            raise AssertionError("TTS не должен вызываться при cache hit")

    async def scenario():
        await tts_live._audio_cache_set(tts_live._audio_key(text), chunks)
        got = []

        async def on_delta(delta):
            got.append(base64.b64decode(delta))

        ok = await NoTTSConnection().speak(text, on_delta=on_delta)
        return ok, got

    ok, got = asyncio.run(scenario())
    assert ok is True
    assert got == chunks
    tts_live.clear_audio_cache()


def test_audio_cache_lru_evicts_oldest():
    tts_live.clear_audio_cache()

    async def fill():
        for i in range(tts_live.AUDIO_CACHE_MAX + 1):
            await tts_live._audio_cache_set(tts_live._audio_key(f"text-{i}"), [b"x"])
        return list(tts_live._audio_cache.keys())

    keys = asyncio.run(fill())
    assert len(keys) == tts_live.AUDIO_CACHE_MAX
    assert tts_live._audio_key("text-0") not in keys
    assert tts_live._audio_key(f"text-{tts_live.AUDIO_CACHE_MAX}") in keys
    tts_live.clear_audio_cache()


def test_audio_cache_key_depends_on_voice(monkeypatch):
    monkeypatch.setattr(tts_live.settings, "ai_voice", "sofia")
    a = tts_live._audio_key("текст")
    monkeypatch.setattr(tts_live.settings, "ai_voice", "denis")
    b = tts_live._audio_key("текст")
    assert a != b


def test_warmup_opens_connection(monkeypatch):
    conn = tts_live.LiveTTSConnection()
    calls = []

    async def fake_connect():
        calls.append(1)

    monkeypatch.setattr(conn, "connect", fake_connect)
    asyncio.run(conn.warmup())
    assert calls == [1]


def test_first_segment_cuts_on_comma_after_eight_words():
    text = (
        "Первое второе третье четвёртое пятое шестое седьмое восьмое, "
        "девятое десятое одиннадцатое"
    )
    out, rest = sa.split_sentences(text, first_segment=True)
    assert out == ["Первое второе третье четвёртое пятое шестое седьмое восьмое,"]
    assert rest.lstrip().startswith("девятое")
    # Без флага раннего сегмента не режем
    out2, _ = sa.split_sentences(text)
    assert out2 == []


def test_first_segment_requires_ten_words():
    out, _ = sa.split_sentences("Один, два, три", first_segment=True)
    assert out == []


def test_short_answer_batched_into_one_sentence():
    text = "Первое предложение. Второе предложение."
    assert len(text) < sa.SHORT_ANSWER_CHARS
    assert sa.answer_sentences(text) == [text]
    # Длинный ответ по-прежнему режется по предложениям
    long_text = " ".join(["Это предложение номер один."] * 12)
    assert len(sa.answer_sentences(long_text)) > 1


def test_needs_fresh_data():
    assert sa.needs_fresh_data("Какие выборы проходят в 2026 году?") is True
    assert sa.needs_fresh_data("Что такое Мобильный избиратель?") is False


def test_prewarm_cache_also_warms_audio(monkeypatch):
    monkeypatch.setattr(sa, "PREWARM_QUESTIONS", ["тестовый вопрос"])
    monkeypatch.setattr(sa, "_cache", {})

    async def fake_search(question, history=None):
        return "Короткий ответ для прогрева.", [], False

    monkeypatch.setattr(sa, "search_and_answer", fake_search)

    captured = {}

    async def fake_prewarm(phrases):
        captured["phrases"] = list(phrases)
        return len(phrases)

    monkeypatch.setattr(tts_live, "prewarm_phrases", fake_prewarm)
    asyncio.run(sa.prewarm_cache())
    assert captured["phrases"] == ["Короткий ответ для прогрева."]


def test_cache_hit_reuses_streamed_segments(monkeypatch):
    sa.clear_cache()
    monkeypatch.setattr(sa.settings, "voice_cache_ttl", 3600)
    sa._cache_set(
        "повторный вопрос",
        "Первый сегмент, который резали раньше. Второй сегмент.",
        [],
        "повторный вопрос",
        segments=["Первый сегмент, который резали раньше,", "Второй сегмент."],
    )
    out = asyncio.run(_collect(sa.stream_answer("повторный вопрос")))
    sentences = [e["text"] for e in out if e["type"] == "sentence"]
    assert sentences == ["Первый сегмент, который резали раньше,", "Второй сегмент."]
    sa.clear_cache()


def test_repeat_same_question_uses_cache(monkeypatch):
    sa.clear_cache()
    monkeypatch.setattr(sa.settings, "voice_cache_ttl", 3600)
    q = "Как проголосовать в Москве?"
    sa._cache_set(sa.cache_key(q, None), "Нужен Мобильный избиратель.", [], q)
    history = [
        {"role": "user", "content": q},
        {"role": "assistant", "content": "Нужен Мобильный избиратель."},
    ]

    def no_model():
        raise AssertionError("для повтора вопроса модель вызываться не должна")

    monkeypatch.setattr(sa, "make_chat_client", no_model)
    out = asyncio.run(_collect(sa.stream_answer(q, history=history)))
    assert out[0]["cache_hit"] is True
    assert [e["text"] for e in out if e["type"] == "sentence"] == ["Нужен Мобильный избиратель."]
    sa.clear_cache()


def test_web_search_call_detection():
    assert _is_web_search_call("response.output_item.added", {
        "item": {"type": "function_call", "name": "web_search"}
    }) is True
    assert _is_web_search_call("response.web_search_call.searching", {}) is True
    assert _is_web_search_call("response.output_item.added", {
        "item": {"type": "function_call", "name": "other_tool"}
    }) is False
    assert _is_web_search_call("response.audio_transcript.delta", {"delta": "привет"}) is False


def test_origin_ok():
    assert _origin_ok(FakeWebSocket({"origin": "http://localhost:8080", "host": "localhost:8080"})) is True
    assert _origin_ok(FakeWebSocket({"origin": "https://demo.example.com", "host": "demo.example.com"})) is True
    assert _origin_ok(FakeWebSocket({"origin": "https://evil.example", "host": "demo.example.com"})) is False
    assert _origin_ok(FakeWebSocket({"host": "localhost:8080"})) is True


async def _collect(agen):
    return [ev async for ev in agen]
