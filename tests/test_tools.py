from pathlib import Path

import pytest

from karry_agent import tools
from karry_agent.tools import ToolRegistry, _safe_path, build_default_registry, get_weather


def test_write_then_read(tmp_path, monkeypatch):
    monkeypatch.setenv("KARRY_WORKSPACE", str(tmp_path))
    registry = build_default_registry()
    created = registry.execute("write_file", {"path": "hello.txt", "content": "こんにちは"})
    assert created["bytes"] > 0
    assert registry.execute("read_file", {"path": "hello.txt"})["content"] == "こんにちは"
    assert "error" in registry.execute("write_file", {"path": "hello.txt", "content": "上書き"})


def test_path_traversal_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv("KARRY_WORKSPACE", str(tmp_path))
    with pytest.raises(PermissionError):
        _safe_path("../secret.txt")


def test_unknown_tool_returns_error():
    assert "error" in ToolRegistry().execute("missing", {})


def test_weather_tool_uses_geocoding_and_forecast(monkeypatch):
    class Response:
        def __init__(self, payload):
            self.payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            import json
            return json.dumps(self.payload).encode()

    responses = iter([
        Response({"results": [{"name": "枚方市", "country": "日本", "latitude": 34.81, "longitude": 135.65}]}),
        Response({"timezone": "Asia/Tokyo", "current": {"time": "2026-10-13T18:00", "temperature_2m": 22.1, "apparent_temperature": 22.0, "relative_humidity_2m": 60, "wind_speed_10m": 8.2, "weather_code": 1}}),
    ])
    monkeypatch.setattr(tools, "urlopen", lambda request, timeout=10: next(responses))

    result = get_weather("枚方市")

    assert result["location"] == "枚方市"
    assert result["current"]["condition"] == "晴れ"
    assert result["current"]["temperature_c"] == 22.1


def test_weather_tool_is_registered():
    registry = build_default_registry()
    assert "get_weather" in registry.tools
    assert "location" in registry.tools["get_weather"].declaration["parameters"]["required"]


def test_missing_workspace_root_is_created_without_directory_not_found(tmp_path, monkeypatch):
    from karry_agent import agent_core
    missing_root = tmp_path / "fresh-karry-workspace"
    assert not missing_root.exists()
    monkeypatch.setenv("KARRY_WORKSPACE", str(missing_root))

    listed = tools.list_workspace(".")
    assert "error" not in listed and listed["entries"] == []
    assert missing_root.is_dir()

    browsed = tools.browse_path(" . ")
    assert "error" not in browsed and browsed["entries"] == []

    dir_result = agent_core.list_dir(".")
    assert dir_result["status"] == "success" and dir_result["items"] == []

    created = tools.write_file("index.html", "<h1>Hello</h1>")
    assert "error" not in created and (missing_root / "index.html").is_file()

    cmd = tools.run_command("pwd")
    assert cmd["returncode"] == 0 and str(missing_root.resolve()) in cmd["stdout"]


def test_write_file_overwrite_and_update_file(tmp_path, monkeypatch):
    monkeypatch.setenv("KARRY_WORKSPACE", str(tmp_path))
    registry = build_default_registry()
    assert "update_file" in registry.tools
    assert "overwrite" in registry.tools["write_file"].declaration["parameters"]["properties"]

    first = registry.execute("write_file", {"path": "page.html", "content": "<h1>v1</h1>"})
    assert first["overwritten"] is False
    assert (tmp_path / "page.html").read_text(encoding="utf-8") == "<h1>v1</h1>"

    refused = registry.execute("write_file", {"path": "page.html", "content": "<h1>v2</h1>"})
    assert "error" in refused
    assert (tmp_path / "page.html").read_text(encoding="utf-8") == "<h1>v1</h1>"

    overwritten = registry.execute("write_file", {"path": "page.html", "content": "<h1>v2</h1>", "overwrite": True})
    assert "error" not in overwritten and overwritten["overwritten"] is True
    assert (tmp_path / "page.html").read_text(encoding="utf-8") == "<h1>v2</h1>"

    updated = registry.execute("update_file", {"path": "page.html", "content": "<h1>v3</h1>"})
    assert "error" not in updated and updated["overwritten"] is True
    assert (tmp_path / "page.html").read_text(encoding="utf-8") == "<h1>v3</h1>"
    assert [p.name for p in tmp_path.iterdir()] == ["page.html"]

    created_via_update = registry.execute("update_file", {"filepath": "new.html", "content": "<p>created</p>"})
    assert "error" not in created_via_update and created_via_update["overwritten"] is False
    assert (tmp_path / "new.html").read_text(encoding="utf-8") == "<p>created</p>"
