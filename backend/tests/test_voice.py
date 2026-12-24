from backend.app import search_answer as search_answer_module
from backend.app.ai_client import load_system_prompt, load_voice_instructions
from backend.app.config import settings
from backend.app.voice import _build_session_update, _is_web_search_call, _origin_ok
from datetime import date
from types import SimpleNamespace


class FakeHeaders(dict):
    def get(self, key, default=None):
        for k, v in self.items():
            if k.lower() == key.lower():
                return v
        return default


class FakeWebSocket:
    def __init__(self, headers):
        self.headers = FakeHeaders(headers)


def test_session_update_payload():
    upd = _build_session_update()
    assert upd['type'] == 'session.update'
    s = upd['session']
    assert s['type'] == 'realtime'
    assert s['output_modalities'] == ['audio']
    assert s['audio']['input']['format']['type'] == 'audio/pcm'
    assert s['audio']['input']['format']['rate'] == settings.voice_sample_rate
    vd = s['audio']['input']['turn_detection']
    assert vd['type'] == 'server_vad'
    assert vd['threshold'] >= 0.7
    assert vd['silence_duration_ms'] >= 1500
    assert vd['prefix_padding_ms'] >= 250
    assert s['audio']['output']['voice'] == settings.ai_voice
    # Realtime только озвучивает готовый ответ, поиск выполняется на бэкенде
    assert 'дословно' in s['instructions']
    assert 'tools' not in s
    assert 'tool_choice' not in s
    assert date.today().isoformat() in load_voice_instructions()
    assert date.today().isoformat() in load_system_prompt()


def test_voice_search_uses_forced_web_search(monkeypatch):
    captured = {}

    class FakeResponses:
        async def create(self, **kwargs):
            captured.update(kwargs)
            return {
                "output": [
                    {"type": "web_search_call"},
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": "По данным сайта ЦИК России состоялись выборы. http://cikrf.ru/news/1"}],
                    },
                ]
            }

    monkeypatch.setattr(search_answer_module.settings, "search_enabled", True)
    monkeypatch.setattr(search_answer_module.settings, "search_domains", "cikrf.ru,gosuslugi.ru,izbirkom.ru")
    monkeypatch.setattr(search_answer_module, "make_chat_client", lambda: SimpleNamespace(responses=FakeResponses()))

    answer, sources, searched = __import__("asyncio").run(search_answer_module.search_and_answer("Какие выборы проходили в 2026 году?"))
    assert captured["tool_choice"] == "required"
    assert captured["tools"][0]["type"] == "web_search"
    assert captured["tools"][0]["filters"]["allowed_domains"] == ["cikrf.ru", "gosuslugi.ru", "izbirkom.ru"]
    assert captured["store"] is False
    assert date.today().isoformat() in captured["instructions"]
    assert searched is True
    assert "http://" not in answer
    assert "ЦИК России" in answer
    assert sources == [{"url": "http://cikrf.ru/news/1", "title": ""}]


def test_voice_date_question_uses_current_date():
    answer, _sources, searched = __import__("asyncio").run(search_answer_module.search_and_answer("Какая сегодня дата?"))
    assert date.today().isoformat() in answer
    assert searched is False


def test_web_search_call_detection():
    assert _is_web_search_call('response.output_item.added', {
        'item': {'type': 'function_call', 'name': 'web_search'}
    }) is True
    assert _is_web_search_call('response.web_search_call.searching', {}) is True
    assert _is_web_search_call('response.output_item.added', {
        'item': {'type': 'function_call', 'name': 'other_tool'}
    }) is False
    assert _is_web_search_call('response.audio_transcript.delta', {'delta': 'привет'}) is False


def test_origin_ok():
    assert _origin_ok(FakeWebSocket({'origin': 'http://localhost:8080', 'host': 'localhost:8080'})) is True
    assert _origin_ok(FakeWebSocket({'origin': 'https://demo.example.com', 'host': 'demo.example.com'})) is True
    assert _origin_ok(FakeWebSocket({'origin': 'https://evil.example', 'host': 'demo.example.com'})) is False
    assert _origin_ok(FakeWebSocket({'host': 'localhost:8080'})) is True
