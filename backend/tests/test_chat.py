from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from backend.app import chat as chat_module
from backend.app.ai_client import (
    build_chat_messages,
    build_responses_input,
    get_responses_tools,
    get_voice_tools,
)
from backend.app.chat import _extract_citations, _extract_whitelisted_urls, _trim_history, _sse
from backend.app.config import Settings, parse_search_domains


def test_trim_history_strips_system_and_limits_count():
    msgs = [{"role": "system", "content": "secret"}, {"role": "developer", "content": "secret2"}]
    # add 35 user/assistant messages
    for i in range(35):
        role = "user" if i % 2 == 0 else "assistant"
        msgs.append({"role": role, "content": f"msg-{i}"})
    # ensure last is user
    msgs.append({"role": "user", "content": "final"})

    trimmed = _trim_history(msgs)
    assert all(m["role"] in ("user", "assistant") for m in trimmed)
    assert len(trimmed) <= 30
    assert trimmed[-1]["content"] == "final"
    # no system leaked
    assert not any("secret" in m["content"] for m in trimmed)


def test_trim_history_limits_total_chars():
    # build messages that exceed total char limit
    big = "x" * 5000
    msgs = [
        {"role": "user", "content": big + "A"},
        {"role": "assistant", "content": big + "B"},
        {"role": "user", "content": big + "C"},
        {"role": "assistant", "content": big + "D"},
        {"role": "user", "content": "short-last"},
    ]
    trimmed = _trim_history(msgs)
    total = sum(len(m["content"]) for m in trimmed)
    assert total <= 24000
    assert trimmed[-1]["content"] == "short-last"


def test_trim_history_drops_empty_and_trims_to_last_user():
    msgs = [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "   "},
        {"role": "assistant", "content": "reply"},
    ]
    trimmed = _trim_history(msgs)
    # should drop empty assistant and then drop trailing assistant to end with user
    assert trimmed[-1]["role"] == "user"
    assert trimmed[-1]["content"] == "hello"


def test_sse_format():
    s = _sse("delta", {"text": "привет"})
    assert s.startswith("event: delta\n")
    assert "data: " in s
    assert '"text": "привет"' in s
    assert s.endswith("\n\n")

    s2 = _sse("done", {})
    assert "event: done" in s2
    assert "data: {}" in s2


def test_responses_input_and_tools(monkeypatch):
    monkeypatch.setattr(chat_module.settings, "search_domains", "cikrf.ru,gosuslugi.ru")
    items = build_responses_input([
        {"role": "system", "content": "ignore"},
        {"role": "user", "content": "привет"},
        {"role": "assistant", "content": "здравствуйте"},
        {"role": "user", "content": "  "},
    ])
    assert items == [
        {"role": "user", "content": "привет"},
        {"role": "assistant", "content": "здравствуйте"},
    ]
    tools = get_responses_tools()
    assert tools[0]["type"] == "web_search"
    domains = tools[0]["filters"]["allowed_domains"]
    assert 1 <= len(domains) <= 5


def test_responses_and_voice_tools_contract(monkeypatch):
    monkeypatch.setattr(chat_module.settings, "search_enabled", True)
    monkeypatch.setattr(chat_module.settings, "search_domains", "cikrf.ru,gosuslugi.ru")
    monkeypatch.setattr(chat_module.settings, "search_context_size", "low")
    monkeypatch.setattr(chat_module.settings, "search_region", "213")

    tools = get_responses_tools()
    assert tools[0]["type"] == "web_search"
    assert tools[0]["search_context_size"] == "low"
    assert tools[0]["filters"]["allowed_domains"] == ["cikrf.ru", "gosuslugi.ru"]
    assert tools[0]["filters"]["user_location"] == {"region": 213}

    vtools = get_voice_tools()
    assert vtools[0]["name"] == "web_search"
    assert vtools[0]["parameters"] == {"hosts": ["cikrf.ru", "gosuslugi.ru"]}

    # пустой whitelist = весь интернет
    monkeypatch.setattr(chat_module.settings, "search_domains", "")
    monkeypatch.setattr(chat_module.settings, "search_region", "")
    assert not get_responses_tools()[0].get("filters")
    assert get_voice_tools()[0]["parameters"] == {"hosts": []}

    # выключенный поиск
    monkeypatch.setattr(chat_module.settings, "search_enabled", False)
    assert get_responses_tools() == []
    assert get_voice_tools() == []


def test_settings_validate_search_limits():
    base = dict(session_secret="x")
    assert parse_search_domains("a.ru, b.ru ,,c.ru") == ["a.ru", "b.ru", "c.ru"]
    s = Settings(**base, search_domains="a.ru,b.ru,c.ru,d.ru,e.ru", search_context_size="high")
    assert len(parse_search_domains(s.search_domains)) == 5
    with pytest.raises(ValidationError):
        Settings(**base, search_domains="a,b,c,d,e,f")
    with pytest.raises(ValidationError):
        Settings(**base, search_context_size="extreme")


def test_extract_citations_dedupes_urls():
    obj = {
        "output": [
            {
                "type": "message",
                "content": [
                    {
                        "type": "output_text",
                        "annotations": [
                            {"type": "url_citation", "url": "https://cikrf.ru/a", "title": "A"},
                            {"type": "url_citation", "url": "https://cikrf.ru/a", "title": "A"},
                            {"type": "url_citation", "url": "https://gosuslugi.ru/b", "title": ""},
                            {"type": "other", "url": "https://ignored.ru"},
                        ],
                    }
                ],
            },
            {"type": "web_search_call"},
        ]
    }
    assert _extract_citations(obj) == [
        {"url": "https://cikrf.ru/a", "title": "A"},
        {"url": "https://gosuslugi.ru/b", "title": ""},
    ]
    assert _extract_whitelisted_urls(
        "См. http://cikrf.ru/news/1 и https://evil.example/x", ["cikrf.ru"]
    ) == [{"url": "http://cikrf.ru/news/1", "title": ""}]


def test_chat_streams_responses_api_events(auth_client, monkeypatch):
    captured = {}

    class FakeResponses:
        async def create(self, **kwargs):
            captured.update(kwargs)

            class Stream:
                def __aiter__(inner):
                    async def gen():
                        yield SimpleNamespace(type="response.created")
                        yield SimpleNamespace(type="response.output_text.delta", delta="Привет")
                        yield SimpleNamespace(type="response.output_text.delta", delta=" мир")
                        yield SimpleNamespace(type="response.completed")
                    return gen()

                async def close(inner):
                    pass

            return Stream()

    monkeypatch.setattr(chat_module.settings, "ai_api_key", "test-key")
    monkeypatch.setattr(chat_module.settings, "ai_folder_id", "test-folder")
    monkeypatch.setattr(chat_module, "make_chat_client", lambda: SimpleNamespace(responses=FakeResponses()))

    r = auth_client.post("/api/chat", json={"messages": [{"role": "user", "content": "Здравствуйте"}]})
    assert r.status_code == 200
    assert "event: delta" in r.text
    assert '"text": "Привет"' in r.text
    assert '"text": " мир"' in r.text
    assert "event: done" in r.text
    assert captured["input"] == [{"role": "user", "content": "Здравствуйте"}]
    assert captured["store"] is False
    assert captured["stream"] is True
    assert captured["tools"][0]["type"] == "web_search"
    assert captured["store"] is False
    assert "ЦИК" in captured["instructions"] or "избирател" in captured["instructions"].lower()


def test_chat_emits_search_status_and_sources(auth_client, monkeypatch):
    events = [
        {"type": "response.created"},
        {"type": "response.output_item.added", "item": {"type": "web_search_call"}},
        {"type": "response.web_search_call.searching"},
        {"type": "response.web_search_call.completed"},
        {"type": "response.output_item.added", "item": {"type": "message"}},
        {"type": "response.output_text.delta", "delta": "Новости"},
        {
            "type": "response.completed",
            "output": [
                {
                    "type": "message",
                    "content": [
                        {
                            "type": "output_text",
                            "annotations": [
                                {"type": "url_citation", "url": "https://cikrf.ru/news/1", "title": "Новость"},
                                {"type": "url_citation", "url": "https://cikrf.ru/news/1", "title": "Новость"},
                            ],
                        }
                    ],
                }
            ],
        },
    ]

    class FakeResponses:
        async def create(self, **kwargs):
            class Stream:
                def __aiter__(inner):
                    async def gen():
                        for e in events:
                            yield SimpleNamespace(**e)
                    return gen()

                async def close(inner):
                    pass

            return Stream()

    monkeypatch.setattr(chat_module.settings, "ai_api_key", "test-key")
    monkeypatch.setattr(chat_module.settings, "ai_folder_id", "test-folder")
    monkeypatch.setattr(chat_module, "make_chat_client", lambda: SimpleNamespace(responses=FakeResponses()))

    r = auth_client.post("/api/chat", json={"messages": [{"role": "user", "content": "Новости?"}]})
    assert r.status_code == 200
    assert "event: status\ndata: {\"state\": \"searching\"}" in r.text
    assert "event: status\ndata: {\"state\": \"answering\"}" in r.text
    assert '"url": "https://cikrf.ru/news/1"' in r.text
    assert r.text.count("https://cikrf.ru/news/1") == 1
    assert r.text.index("event: sources") < r.text.index("event: done")


def test_chat_fallback_completions_without_search(auth_client, monkeypatch):
    captured = {}

    class FakeCompletions:
        async def create(self, **kwargs):
            captured.update(kwargs)

            class Stream:
                def __aiter__(inner):
                    async def gen():
                        yield {"choices": [{"delta": {"content": "Ответ "}}]}
                        yield {"choices": [{"delta": {"content": "из БЗ"}}]}
                    return gen()

                async def close(inner):
                    pass

            return Stream()

    monkeypatch.setattr(chat_module.settings, "ai_api_key", "test-key")
    monkeypatch.setattr(chat_module.settings, "ai_folder_id", "test-folder")
    monkeypatch.setattr(chat_module.settings, "search_enabled", False)
    monkeypatch.setattr(chat_module, "make_chat_client", lambda: SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions())))

    r = auth_client.post("/api/chat", json={"messages": [{"role": "user", "content": "Что такое ДЭГ?"}]})
    assert r.status_code == 200
    assert "event: delta" in r.text
    assert '"text": "Ответ "' in r.text
    assert "event: done" in r.text
    assert "event: status" not in r.text
    assert "event: sources" not in r.text
    assert captured["max_tokens"] == 1500
    assert captured["messages"][0]["role"] == "system"
    assert build_chat_messages([{"role": "user", "content": "hi"}])[-1] == {"role": "user", "content": "hi"}
