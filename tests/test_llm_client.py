import json

import httpx
import pytest
from google.genai import types

from karry_agent import llm_client
from karry_agent.core import AgentCore
from karry_agent.tools import ToolRegistry


def _clear(monkeypatch):
    for key in ("GROQ_API_KEY", "OPENAI_API_KEY", "OPENAI_BASE_URL", "GROQ_BASE_URL", "LLM_MODEL", "GROQ_MODEL", "LLM_PROVIDER",
                "OLLAMA_BASE_URL", "OLLAMA_HOST", "OLLAMA_MODEL", "OLLAMA_API_KEY", "OLLAMA_TIMEOUT_MS", "LLM_FALLBACK"):
        monkeypatch.delenv(key, raising=False)


def test_settings_default_to_groq_and_env_overrides(monkeypatch):
    _clear(monkeypatch)
    assert llm_client.get_llm_client() is None
    monkeypatch.setenv("GROQ_API_KEY", "YOUR_GROQ_API_KEY")
    assert llm_client.get_llm_client() is None
    monkeypatch.setenv("GROQ_API_KEY", "k1")
    client = llm_client.get_llm_client()
    assert client.base_url == "https://api.groq.com/openai/v1" and client.api_key == "k1"
    assert llm_client.model_for(client) == "llama-3.3-70b-versatile"
    monkeypatch.delenv("GROQ_API_KEY")
    monkeypatch.setenv("OPENAI_API_KEY", "k2")
    monkeypatch.setenv("GROQ_BASE_URL", "http://groq-proxy/v1")
    monkeypatch.setenv("GROQ_MODEL", "g-model")
    assert llm_client.llm_base_url() == "http://groq-proxy/v1" and llm_client.llm_model() == "g-model"
    monkeypatch.setenv("OPENAI_BASE_URL", "http://localhost:11434/v1/")
    monkeypatch.setenv("LLM_MODEL", "llama3")
    client = llm_client.get_llm_client()
    assert client.base_url == "http://localhost:11434/v1" and client.api_key == "k2"
    assert llm_client.model_for(client) == "llama3"
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    assert llm_client.model_for(object()) == "gemini-3.5-flash"


def _transport(replies, requests):
    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=replies.pop(0))
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_agent_core_tool_loop_over_openai_compatible_api(monkeypatch):
    replies = [
        {"choices": [{"finish_reason": "tool_calls", "message": {"content": None, "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "echo", "arguments": '{"text": "hi"}'}}]}}],
         "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}},
        {"choices": [{"finish_reason": "stop", "message": {"content": "完了: hi"}}],
         "usage": {"prompt_tokens": 20, "completion_tokens": 3, "total_tokens": 23}},
    ]
    requests = []
    client = llm_client.OpenAICompatibleClient("k", base_url="http://llm.test/v1", http=_transport(replies, requests))
    registry = ToolRegistry()
    registry.register("echo", "echo text", {"type": "object", "properties": {"text": {"type": "string"}}}, lambda text: {"echo": text})
    agent = AgentCore(client=client, model_id="m", registry=registry, light_provider=None)
    result = agent.run("echo hi")
    assert result.text.startswith("完了: hi") and result.tool_calls == 1
    assert result.metrics.total_tokens == 35
    first, second = requests
    assert first["model"] == "m" and first["messages"][0]["role"] == "system"
    echo_tool = next(t for t in first["tools"] if t["function"]["name"] == "echo")
    assert echo_tool["function"]["parameters"] == {"type": "object", "properties": {"text": {"type": "string"}}}
    tool_message = next(m for m in second["messages"] if m["role"] == "tool")
    assert tool_message["tool_call_id"] == "call_1" and json.loads(tool_message["content"]) == {"result": {"echo": "hi"}}
    assistant = next(m for m in second["messages"] if m["role"] == "assistant")
    assert assistant["tool_calls"][0]["function"]["name"] == "echo"


def test_json_mode_images_and_http_errors(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    requests = []
    client = llm_client.OpenAICompatibleClient("k", base_url="http://llm.test/v1", http=_transport(
        [{"choices": [{"finish_reason": "length", "message": {"content": '{"ok": true}'}}]}], requests))
    config = types.GenerateContentConfig(temperature=0, response_mime_type="application/json", max_output_tokens=64)
    contents = [types.Content(role="user", parts=[types.Part.from_text(text="Return JSON"),
                                                 types.Part.from_bytes(data=b"img", mime_type="image/png")])]
    response = client.models.generate_content(model="m", contents=contents, config=config)
    assert json.loads(response.text) == {"ok": True} and response.candidates[0].finish_reason == "MAX_TOKENS"
    body = requests[0]
    assert body["response_format"] == {"type": "json_object"} and body["max_tokens"] == 64
    assert body["messages"][0]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")

    failing = llm_client.OpenAICompatibleClient("k", base_url="http://llm.test/v1", http=httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(429, json={"error": {"message": "rate"}}))))
    from google.genai import errors
    try:
        failing.models.generate_content(model="m", contents="hi")
    except errors.APIError as exc:
        assert exc.code == 429
    else:
        raise AssertionError("expected APIError")


def test_tool_schemas_are_standard_json_schema():
    from karry_agent import agent_loop
    from karry_agent.tools import build_default_registry

    declarations = [tool.declaration for tool in build_default_registry().tools.values()] + [agent_loop.PLAN_DECLARATION]
    tools = llm_client._tools(types.GenerateContentConfig(tools=[types.Tool(function_declarations=declarations)]))
    valid = {"object", "string", "integer", "number", "boolean", "array", "null"}

    def walk(schema):
        assert schema["type"] in valid, schema
        for prop in schema.get("properties", {}).values():
            walk(prop)
        if "items" in schema:
            walk(schema["items"])

    for tool in tools:
        walk(tool["function"]["parameters"])
    nullable = types.Schema(type=types.Type.STRING, nullable=True, min_length=1)
    assert llm_client._json_schema(nullable.model_dump(exclude_none=True)) == {"type": ["string", "null"], "minLength": 1}


@pytest.mark.parametrize("status", [413, 429])
def test_rate_limit_falls_back_to_gemini_and_cools_down(monkeypatch, status):
    monkeypatch.setattr(llm_client, "_rate_limited_until", {})
    monkeypatch.setenv("GEMINI_MODEL", "gemini-test")
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(status, headers={"retry-after": "30"}, json={"error": {"message": "rate"}})

    gemini_calls = []

    class _GeminiModels:
        def generate_content(self, *, model, contents, config=None):
            gemini_calls.append(model)
            return "gemini-response"

    gemini = type("Gemini", (), {"models": _GeminiModels()})()
    client = llm_client.OpenAICompatibleClient("k", base_url="http://llm.test/v1",
                                               http=httpx.Client(transport=httpx.MockTransport(handler)), fallback=gemini)
    assert client.models.generate_content(model="m", contents="hi") == "gemini-response"
    assert client.models.generate_content(model="m", contents="again") == "gemini-response"
    assert len(calls) == 1 and gemini_calls == ["gemini-test", "gemini-test"]


def test_gemini_fallback_adds_placeholder_thought_signature():
    call = types.Part(function_call=types.FunctionCall(id="fc_1", name="echo", args={}))
    signed = types.Part(function_call=types.FunctionCall(name="echo", args={}), thought_signature=b"real")
    contents = [types.Content(role="user", parts=[types.Part(text="hi")]), types.Content(role="model", parts=[call, signed])]
    converted = llm_client._for_gemini(contents)
    assert converted[1].parts[0].thought_signature == llm_client._SKIP_THOUGHT_SIGNATURE
    assert converted[1].parts[1].thought_signature == b"real"
    assert contents[1].parts[0].thought_signature is None and converted[0] is contents[0]


def test_llm_provider_switches_between_groq_ollama_and_gemini(monkeypatch):
    _clear(monkeypatch)
    monkeypatch.setenv("GROQ_API_KEY", "gk")
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    assert llm_client.get_llm_client() is None and llm_client.llm_status()["provider"] == "gemini"

    monkeypatch.setenv("LLM_PROVIDER", "groq")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://ignored/v1")
    client = llm_client.get_llm_client()
    assert (client.provider, client.base_url, client.api_key) == ("groq", "https://api.groq.com/openai/v1", "gk")
    assert llm_client.model_for(client) == "llama-3.3-70b-versatile"

    monkeypatch.setenv("LLM_PROVIDER", "Ollama")
    client = llm_client.get_llm_client()
    assert (client.provider, client.base_url, client.api_key) == ("ollama", "http://localhost:11434/v1", "ollama")
    assert llm_client.model_for(client) == "llama3.1" and client.min_timeout == 300
    monkeypatch.setenv("OLLAMA_BASE_URL", "gpu-box:11434/")
    monkeypatch.setenv("OLLAMA_MODEL", "qwen2.5:7b")
    monkeypatch.setenv("OLLAMA_TIMEOUT_MS", "60000")
    client = llm_client.get_llm_client()
    assert client.base_url == "http://gpu-box:11434/v1" and client.model == "qwen2.5:7b" and client.min_timeout == 60
    status = llm_client.llm_status()
    assert status == {"provider": "ollama", "model": "qwen2.5:7b", "base_url": "http://gpu-box:11434/v1",
                      "requested": "ollama", "fallback": "gemini"}
    assert "gk" not in json.dumps(status)

    monkeypatch.setenv("LLM_PROVIDER", "groq")
    monkeypatch.delenv("GROQ_API_KEY")
    assert llm_client.get_llm_client() is None
    monkeypatch.setenv("LLM_PROVIDER", "nope")
    monkeypatch.setenv("OPENAI_API_KEY", "ok")
    assert llm_client.get_llm_client().provider == "openai_compatible"


def test_ollama_request_uses_long_timeout_and_falls_back_when_unreachable(monkeypatch):
    _clear(monkeypatch)
    monkeypatch.setattr(llm_client, "_rate_limited_until", {})
    seen = []

    def ok(request):
        seen.append((json.loads(request.content)["model"], request.extensions["timeout"]["read"]))
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": "hi"}}]})

    client = llm_client.OpenAICompatibleClient("ollama", "http://ollama.test/v1", timeout_ms=300000, model="llama3.1",
                                               provider="ollama", http=httpx.Client(transport=httpx.MockTransport(ok)))
    config = types.GenerateContentConfig(http_options=types.HttpOptions(timeout=10000))
    assert client.models.generate_content(model="llama3.1", contents="hi", config=config).text == "hi"
    assert seen == [("llama3.1", 300.0)]

    def down(request):
        raise httpx.ConnectError("refused", request=request)

    gemini_calls = []
    gemini = type("G", (), {"models": type("M", (), {"generate_content": lambda self, **kw: gemini_calls.append(kw["model"]) or "g"})()})()
    client = llm_client.OpenAICompatibleClient("ollama", "http://ollama.test/v1", provider="ollama", fallback=gemini,
                                               http=httpx.Client(transport=httpx.MockTransport(down)))
    assert client.models.generate_content(model="llama3.1", contents="hi") == "g" and len(gemini_calls) == 1

    monkeypatch.setattr(llm_client, "_rate_limited_until", {})
    monkeypatch.setenv("LLM_FALLBACK", "off")
    with pytest.raises(httpx.ConnectError):
        client.models.generate_content(model="llama3.1", contents="hi")
