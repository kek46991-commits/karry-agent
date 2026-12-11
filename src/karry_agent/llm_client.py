"""LLM provider selection (Groq / Ollama / Gemini) and an OpenAI-compatible chat client.

``LLM_PROVIDER`` picks the agent's main model: ``groq``, ``ollama``, ``gemini`` or ``auto`` (default:
GROQ_API_KEY / OPENAI_API_KEY -> OpenAI-compatible, otherwise Gemini). Groq and Ollama go through
the OpenAI-compatible client below behind the ``client.models.generate_content`` interface.

AgentCore and the JSON generators keep building google-genai ``types`` objects; this adapter
translates them to ``/chat/completions`` and returns a response shaped like the genai one.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import httpx
from google.genai import errors, types

DEFAULT_BASE_URL = "https://api.groq.com/openai/v1"
DEFAULT_MODEL = "llama-3.3-70b-versatile"
_PLACEHOLDERS = {"", "YOUR_GROQ_API_KEY", "YOUR_OPENAI_API_KEY"}
PROVIDERS = ("auto", "groq", "ollama", "gemini")
DEFAULT_OLLAMA_BASE_URL = "http://localhost:11434/v1"
DEFAULT_OLLAMA_MODEL = "llama3.1"
OLLAMA_DUMMY_KEY = "ollama"
logger = logging.getLogger(__name__)
_rate_limited_until: dict[str, float] = {}
# Gemini's documented placeholder for function calls it did not generate itself (no real thought signature).
_SKIP_THOUGHT_SIGNATURE = base64.urlsafe_b64decode("skip_thought_signature_validator")
_FINISH = {"length": "MAX_TOKENS", "stop": "STOP", "tool_calls": "STOP", "content_filter": "SAFETY"}


def llm_api_key() -> str:
    for name in ("GROQ_API_KEY", "OPENAI_API_KEY"):
        key = os.getenv(name, "").strip()
        if key not in _PLACEHOLDERS:
            return key
    return ""


def llm_base_url() -> str:
    return (os.getenv("OPENAI_BASE_URL") or os.getenv("GROQ_BASE_URL") or DEFAULT_BASE_URL).strip().rstrip("/")


def llm_model() -> str:
    return (os.getenv("LLM_MODEL") or os.getenv("GROQ_MODEL") or DEFAULT_MODEL).strip()


def gemini_model() -> str:
    return os.getenv("GEMINI_MODEL", "gemini-3.5-flash")


def _env(*names: str) -> str:
    for name in names:
        value = os.getenv(name, "").strip()
        if value not in _PLACEHOLDERS:
            return value
    return ""


def llm_provider() -> str:
    name = os.getenv("LLM_PROVIDER", "").strip().lower() or "auto"
    if name not in PROVIDERS:
        logger.warning("Ignoring unknown LLM_PROVIDER (use one of %s)", ", ".join(PROVIDERS))
        return "auto"
    return name


def ollama_base_url() -> str:
    """OLLAMA_BASE_URL (or OLLAMA_HOST) normalized to the OpenAI-compatible ``.../v1`` endpoint."""
    url = (_env("OLLAMA_BASE_URL", "OLLAMA_HOST") or DEFAULT_OLLAMA_BASE_URL).rstrip("/")
    if "://" not in url:
        url = f"http://{url}"
    return url if url.endswith("/v1") else f"{url}/v1"


def ollama_timeout_ms() -> int:
    """Local models are slow on CPU: OLLAMA_TIMEOUT_MS, 5–600 s, default 300 s."""
    try:
        value = int(os.getenv("OLLAMA_TIMEOUT_MS", "300000"))
    except ValueError:
        value = 300_000
    return max(5_000, min(value, 600_000))


def fallback_enabled() -> bool:
    """LLM_FALLBACK=off keeps every request on the chosen provider (no Gemini on 429 / connection errors)."""
    return os.getenv("LLM_FALLBACK", "gemini").strip().lower() not in {"off", "none", "0", "false"}


@dataclass(frozen=True)
class LLMSettings:
    provider: str
    model: str
    base_url: str = ""
    api_key: str = ""
    timeout_ms: int | None = None


def llm_settings() -> LLMSettings:
    provider = llm_provider()
    if provider == "ollama":
        return LLMSettings("ollama", _env("OLLAMA_MODEL", "LLM_MODEL") or DEFAULT_OLLAMA_MODEL, ollama_base_url(),
                           _env("OLLAMA_API_KEY") or OLLAMA_DUMMY_KEY, ollama_timeout_ms())
    if provider == "groq":
        if key := _env("GROQ_API_KEY"):
            return LLMSettings("groq", _env("LLM_MODEL", "GROQ_MODEL") or DEFAULT_MODEL,
                               (_env("GROQ_BASE_URL") or DEFAULT_BASE_URL).rstrip("/"), key)
        logger.warning("LLM_PROVIDER=groq but GROQ_API_KEY is empty; using Gemini")
    elif provider == "auto" and (key := llm_api_key()):
        return LLMSettings("openai_compatible", llm_model(), llm_base_url(), key)
    return LLMSettings("gemini", gemini_model())


def llm_status() -> dict[str, Any]:
    """Active provider / model / endpoint for diagnostics; never includes the API key."""
    settings = llm_settings()
    return {"provider": settings.provider, "model": settings.model, "base_url": settings.base_url or None,
            "requested": llm_provider(), "fallback": "gemini" if fallback_enabled() else "off"}


def get_llm_client() -> "OpenAICompatibleClient | None":
    """The OpenAI-compatible client for Groq / Ollama / OPENAI_*, or None to use Gemini."""
    settings = llm_settings()
    if settings.provider == "gemini":
        return None
    return OpenAICompatibleClient(settings.api_key, settings.base_url, timeout_ms=settings.timeout_ms,
                                  model=settings.model, provider=settings.provider)


def model_for(client: Any) -> str:
    if isinstance(client, OpenAICompatibleClient):
        return client.model or llm_model()
    return gemini_model()


def _for_gemini(contents: Any) -> Any:
    """Add the placeholder thought signature to function calls produced by the other provider."""
    if isinstance(contents, str):
        return contents
    out = []
    for content in contents or []:
        if isinstance(content, types.Content) and content.role == "model" and content.parts:
            parts = [p.model_copy(update={"thought_signature": _SKIP_THOUGHT_SIGNATURE})
                     if p.function_call is not None and not p.thought_signature else p for p in content.parts]
            content = content.model_copy(update={"parts": parts})
        out.append(content)
    return out


def _retry_after(response: httpx.Response) -> float:
    try:
        seconds = float(response.headers.get("retry-after", "60"))
    except ValueError:
        seconds = 60.0
    return max(5.0, min(seconds, 300.0))


def _dump(value: Any) -> Any:
    return value.model_dump(exclude_none=True) if hasattr(value, "model_dump") else value


def _text(parts: list[Any]) -> str:
    return "".join(p.text for p in parts if isinstance(getattr(p, "text", None), str) and not getattr(p, "thought", False))


def _messages(contents: Any, system: str | None) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = [{"role": "system", "content": system}] if system else []
    if isinstance(contents, str):
        return [*messages, {"role": "user", "content": contents}]
    pending_ids: list[str] = []
    for content in contents or []:
        if isinstance(content, str):
            messages.append({"role": "user", "content": content})
            continue
        if isinstance(content, types.Part):
            content = types.Content(role="user", parts=[content])
        parts = list(getattr(content, "parts", None) or [])
        if getattr(content, "role", "user") == "model":
            calls = [p.function_call for p in parts if getattr(p, "function_call", None)]
            pending_ids = [call.id or f"call_{uuid.uuid4().hex[:12]}" for call in calls]
            message: dict[str, Any] = {"role": "assistant", "content": _text(parts) or None}
            if calls:
                message["tool_calls"] = [{"id": call_id, "type": "function", "function": {
                    "name": call.name, "arguments": json.dumps(call.args or {}, ensure_ascii=False, default=str)}}
                    for call, call_id in zip(calls, pending_ids)]
            messages.append(message)
            continue
        user_parts: list[dict[str, Any]] = []
        for part in parts:
            response = getattr(part, "function_response", None)
            if response is not None:
                call_id = response.id or (pending_ids.pop(0) if pending_ids else f"call_{uuid.uuid4().hex[:12]}")
                if call_id in pending_ids:
                    pending_ids.remove(call_id)
                messages.append({"role": "tool", "tool_call_id": call_id,
                                 "content": json.dumps(response.response, ensure_ascii=False, default=str)})
            elif getattr(part, "inline_data", None) is not None:
                data = base64.b64encode(part.inline_data.data).decode()
                user_parts.append({"type": "image_url", "image_url": {"url": f"data:{part.inline_data.mime_type};base64,{data}"}})
            elif isinstance(getattr(part, "text", None), str) and not getattr(part, "thought", False):
                user_parts.append({"type": "text", "text": part.text})
        if user_parts:
            only_text = all(p["type"] == "text" for p in user_parts)
            messages.append({"role": "user", "content": "".join(p["text"] for p in user_parts) if only_text else user_parts})
    return messages


_SCHEMA_KEYS = {"any_of": "anyOf", "min_items": "minItems", "max_items": "maxItems", "min_length": "minLength",
                "max_length": "maxLength", "min_properties": "minProperties", "max_properties": "maxProperties"}


def _json_schema(schema: Any) -> Any:
    """Gemini Schema dump (``Type.OBJECT``, snake_case keys) -> standard JSON Schema for OpenAI-compatible APIs."""
    if isinstance(schema, list):
        return [_json_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    out: dict[str, Any] = {}
    for key, value in schema.items():
        if key == "property_ordering":
            continue
        if key == "type":
            value = str(getattr(value, "value", value)).lower()
        elif key == "properties" and isinstance(value, dict):
            value = {name: _json_schema(prop) for name, prop in value.items()}
        elif key in {"items", "any_of"}:
            value = _json_schema(value)
        out[_SCHEMA_KEYS.get(key, key)] = value
    if out.pop("nullable", False) and isinstance(out.get("type"), str):
        out["type"] = [out["type"], "null"]
    return out


def _tools(config: Any) -> list[dict[str, Any]]:
    declarations = []
    for tool in getattr(config, "tools", None) or []:
        declarations.extend(getattr(tool, "function_declarations", None) or [])
    out = []
    for declaration in declarations:
        d = _dump(declaration)
        out.append({"type": "function", "function": {"name": d["name"], "description": d.get("description", ""),
                    "parameters": _json_schema(d.get("parameters") or d.get("parameters_json_schema") or {"type": "object", "properties": {}})}})
    return out


class _Models:
    def __init__(self, owner: "OpenAICompatibleClient") -> None:
        self._owner = owner

    def generate_content(self, *, model: str, contents: Any, config: Any = None) -> Any:
        return self._owner.generate_content(model=model, contents=contents, config=config)


class OpenAICompatibleClient:
    def __init__(self, api_key: str, base_url: str | None = None, timeout_ms: int | None = None,
                 http: httpx.Client | None = None, fallback: Any | None = None, model: str | None = None,
                 provider: str = "openai_compatible") -> None:
        from .core import gemini_timeout_ms
        self.api_key = api_key
        self.base_url = (base_url or llm_base_url()).rstrip("/")
        self.model = model
        self.provider = provider
        self.timeout = (timeout_ms or gemini_timeout_ms()) / 1000
        # Ollama runs locally and may be much slower than the per-call budget the agent asks for.
        self.min_timeout = self.timeout if provider == "ollama" else 0.0
        self.http = http or httpx.Client()
        self.models = _Models(self)
        self._fallback = fallback

    def _gemini(self) -> Any | None:
        """Gemini client used while the OpenAI-compatible provider is unavailable (None without GEMINI_API_KEY)."""
        if not fallback_enabled():
            return None
        if self._fallback is None:
            from .core import get_client
            try:
                self._fallback = get_client()
            except ValueError:
                return None
        return self._fallback

    def generate_content(self, *, model: str, contents: Any, config: Any = None) -> Any:
        if time.monotonic() < _rate_limited_until.get(self.base_url, 0.0) and (gemini := self._gemini()) is not None:
            return gemini.models.generate_content(model=gemini_model(), contents=_for_gemini(contents), config=config)
        system = getattr(config, "system_instruction", None)
        body: dict[str, Any] = {"model": model, "messages": _messages(contents, system if isinstance(system, str) else None)}
        if getattr(config, "temperature", None) is not None:
            body["temperature"] = config.temperature
        if getattr(config, "max_output_tokens", None):
            body["max_tokens"] = config.max_output_tokens
        if tools := _tools(config):
            body["tools"], body["tool_choice"] = tools, "auto"
        if getattr(config, "response_mime_type", None) == "application/json":
            body["response_format"] = {"type": "json_object"}
        http_options = getattr(config, "http_options", None)
        timeout = (http_options.timeout / 1000) if http_options is not None and http_options.timeout else self.timeout
        try:
            response = self.http.post(f"{self.base_url}/chat/completions", json=body, timeout=max(timeout, self.min_timeout),
                                      headers={"Authorization": f"Bearer {self.api_key}"})
        except httpx.ConnectError:
            if (gemini := self._gemini()) is None:
                raise
            _rate_limited_until[self.base_url] = time.monotonic() + 60.0
            logger.warning("LLM provider %s unreachable; using Gemini for 60s", self.provider)
            return gemini.models.generate_content(model=gemini_model(), contents=_for_gemini(contents), config=config)
        # 429: rate limited; 413: one request exceeds the per-minute token budget (Groq free tier).
        if response.status_code in {413, 429} and (gemini := self._gemini()) is not None:
            cooldown = _retry_after(response)
            _rate_limited_until[self.base_url] = time.monotonic() + cooldown
            logger.warning("LLM provider rate limited (%s); using Gemini for %.0fs", response.status_code, cooldown)
            return gemini.models.generate_content(model=gemini_model(), contents=_for_gemini(contents), config=config)
        if response.status_code >= 400:
            try:
                payload = response.json()
            except ValueError:
                payload = {"error": {"message": response.text[:500]}}
            raise errors.APIError(response.status_code, payload, response)
        return self._response(response.json())

    @staticmethod
    def _response(data: dict[str, Any]) -> Any:
        choice = (data.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        parts = [types.Part(text=message["content"])] if message.get("content") else []
        for call in message.get("tool_calls") or []:
            raw = call.get("function", {}).get("arguments") or "{}"
            try:
                args = json.loads(raw) if isinstance(raw, str) else raw
            except ValueError:
                args = {}
            parts.append(types.Part(function_call=types.FunctionCall(
                id=call.get("id"), name=call["function"]["name"], args=args if isinstance(args, dict) else {})))
        usage = data.get("usage") or {}
        return SimpleNamespace(
            candidates=[SimpleNamespace(content=types.Content(role="model", parts=parts),
                                        finish_reason=_FINISH.get(choice.get("finish_reason"), choice.get("finish_reason")))],
            usage_metadata={"prompt_token_count": usage.get("prompt_tokens"), "candidates_token_count": usage.get("completion_tokens"),
                            "total_token_count": usage.get("total_tokens")},
            text=message.get("content") or "")
