from types import SimpleNamespace

from fastapi.testclient import TestClient

from app import app, get_agent
from karry_agent import agent_loop
from karry_agent.agent_loop import LoopLimits, LoopState, verify_answer, verify_call
from karry_agent.core import AgentCore, AgentMetrics, AgentResult
from karry_agent.tools import ToolRegistry


def part_text(text):
    return SimpleNamespace(text=text, function_call=None)


def part_call(name, args):
    return SimpleNamespace(text=None, function_call=SimpleNamespace(name=name, args=args))


def response(*parts):
    return SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=list(parts)))])


class Scripted:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def generate_content(self, **kwargs):
        self.calls.append(list(kwargs["contents"]))
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        return reply


def agent(replies, tool=None, **kwargs):
    reg = ToolRegistry()
    reg.register("work", "作業", {"type": "object", "properties": {"value": {"type": "string"}}},
                 tool or (lambda value="": {"status": "ok", "value": value}))
    models = Scripted(replies)
    return AgentCore(client=SimpleNamespace(models=models), registry=reg, light_provider=None, **kwargs), models


def texts(contents):
    return "".join(getattr(p, "text", None) or "" for c in contents for p in c.parts)


PLAN = {"goal": "ファイルを作る", "steps": [{"title": "作成", "status": "in_progress"}]}
DONE_PLAN = {"goal": "ファイルを作る", "steps": [{"title": "作成", "status": "done"}]}


def test_plan_execute_complete_reports_progress_and_goal():
    core, _ = agent([
        response(part_call("update_plan", PLAN), part_call("work", {"value": "a"})),
        response(part_call("update_plan", DONE_PLAN)),
        response(part_text("成果物です")),
    ])
    events = []
    token = agent_loop.set_progress_listener(events.append)
    try:
        result = core.run("ファイルを作って")
    finally:
        agent_loop.reset_progress_listener(token)
    assert result.status == "completed"
    assert result.text.startswith("成果物です") and "完了条件「ファイルを作る」" in result.text
    assert result.tool_calls == 1
    messages = [e["message"] for e in events]
    assert "ステップ 1/100: work を実行中…" in messages and messages[-1] == "完了しました。"


def test_failed_step_gets_feedback_and_retry_succeeds():
    outcomes = iter([{"status": "error", "error": "file exists"}, {"status": "ok"}])
    core, models = agent([
        response(part_call("work", {"value": "a"})),
        response(part_call("work", {"value": "b"})),
        response(part_text("できました")),
    ], tool=lambda value="": next(outcomes))
    result = core.run("作業して")
    assert result.status == "completed" and result.text == "できました"
    assert "[自動検証]" in texts(models.calls[1]) and "file exists" in texts(models.calls[1])


def test_same_failure_three_times_stops_with_report():
    core, _ = agent([response(part_call("update_plan", PLAN), part_call("work", {}))],
                    tool=lambda value="": {"status": "error", "error": "permission denied"})
    result = core.run("作業して")
    assert result.status == "limit_reached" and result.steps == 3
    assert "同じエラーが3回続いた" in result.text and "途中で発生した問題" in result.text and "止まった箇所" in result.text and "permission denied" in result.text
    assert "未完了: 作成" in result.text and "次にどうすれば" in result.text


def test_max_ten_steps(monkeypatch):
    monkeypatch.setenv("KARRY_LOOP_MAX_STEPS", "10")
    core, models = agent([response(part_call("work", {"value": "x"}))])
    result = core.run("終わらない")
    assert result.status == "limit_reached" and result.steps == 10 and len(models.calls) == 10
    assert "最大ステップ数（10 ステップ）" in result.text and "✅ 完了したこと: work" in result.text


def test_timeout_stops_the_loop(monkeypatch):
    clock = iter(range(0, 10_000, 200))
    monkeypatch.setattr(agent_loop.time, "monotonic", lambda: next(clock))
    core, models = agent([response(part_call("work", {"value": "x"}))])
    result = core.run("遅い")
    assert result.status == "limit_reached" and "制限時間（300 秒）" in result.text
    assert len(models.calls) < 3


def test_truncated_html_answer_is_fixed_before_returning():
    core, models = agent([
        response(part_text("```html\n<html><body><p>途中")),
        response(part_text("```html\n<!doctype html><html><body><p>完成</p></body></html>\n```")),
    ])
    result = core.run("HTMLを作って")
    assert result.status == "completed" and "完成" in result.text
    assert "途中で切れています" in texts(models.calls[1])


def test_unfinished_plan_is_nudged_once():
    core, models = agent([
        response(part_call("update_plan", PLAN)),
        response(part_text("終わりました")),
        response(part_text("本当に終わりました")),
    ])
    result = core.run("作業して")
    assert result.status == "completed" and result.text.startswith("本当に終わりました")
    assert "未完了の手順: 作成" in result.text
    assert "未完了の手順があります: 作成" in texts(models.calls[2])


def test_verify_call_and_answer_detect_code_problems():
    assert verify_call("write_file", {"path": "a.py", "content": "def f(:\n"}, {"status": "ok"})[0].startswith("a.py のPython")
    assert verify_call("write_file", {"path": "a.json", "content": "{"}, {"status": "ok"})
    assert verify_call("deploy_instant_website", {"html_content": "<html><body>"}, {"status": "ok"})
    assert verify_call("run_command", {}, {"returncode": 1}) == ["run_command の終了コードが 1 です"]
    assert verify_call("write_file", {"path": "a.py", "content": "x = 1\n"}, {"status": "ok"}) == []
    assert verify_answer("```python\nprint('ok')\n```") == []
    assert verify_answer("```python\nprint(\n```")


def test_same_error_signature_counts_and_success_resets():
    state = LoopState(LoopLimits(max_steps=10, max_consecutive_failures=2))
    assert state.record(["e1"]) is False
    assert state.record([]) is False
    assert state.record(["e2"]) is False
    assert state.record(["e2"]) is True and state.stop_reason == "errors"


def test_limits_from_env(monkeypatch):
    monkeypatch.setenv("KARRY_LOOP_MAX_STEPS", "999")
    monkeypatch.setenv("KARRY_LOOP_TIMEOUT_SECONDS", "bad")
    assert LoopLimits.from_env() == LoopLimits(200, 5, 300.0, 3)
    monkeypatch.delenv("KARRY_LOOP_MAX_STEPS")
    assert LoopLimits.from_env().max_steps == 100


def test_different_failures_continue_until_consecutive_cap():
    errors = iter(f"error {i}" for i in range(100))
    core, _ = agent([response(part_call("work", {}))], tool=lambda value="": {"status": "error", "error": next(errors)})
    result = core.run("作業して")
    assert result.status == "limit_reached" and result.steps == 5
    assert "失敗が5回続いた" in result.text and "error 0" in result.text


def test_refused_command_is_recorded_and_work_continues_to_next_step():
    plan = {"goal": "調べてまとめる", "steps": [{"title": "curlで取得", "status": "in_progress"}, {"title": "まとめ", "status": "pending"}]}
    skipped = {"goal": "調べてまとめる", "steps": [{"title": "curlで取得", "status": "skipped"}, {"title": "まとめ", "status": "done"}]}
    outcomes = iter([{"status": "error", "error": "command is not allowed: curl", "hint": "web_search を使う"}, {"status": "ok"}])
    core, models = agent([
        response(part_call("update_plan", plan), part_call("work", {"value": "curl"})),
        response(part_call("work", {"value": "search"})),
        response(part_call("update_plan", skipped)),
        response(part_text("まとめました")),
    ], tool=lambda value="": next(outcomes))
    result = core.run("調べて")
    assert result.status == "completed" and result.text.startswith("まとめました")
    feedback = texts(models.calls[1])
    assert "web_search を使う" in feedback and "skipped" in feedback
    assert "保留した手順: curlで取得" in result.text and "command is not allowed: curl" in result.text


class ProgressAgent:
    def run(self, prompt):
        agent_loop._PROGRESS.get()({"step": 1, "max_steps": 10, "message": "ステップ 1/10: work を実行中…"})
        return AgentResult(text="ok", steps=1, tool_calls=0, metrics=AgentMetrics())


def test_chat_stream_sends_live_progress_before_completed():
    app.dependency_overrides[get_agent] = lambda: ProgressAgent()
    try:
        body = TestClient(app).post("/chat", json={"prompt": "進捗", "stream": True}).text
    finally:
        app.dependency_overrides.clear()
    assert "event: progress" in body and "work を実行中" in body
    assert body.index("event: progress") < body.index("event: completed")


def test_safety_refusals_are_not_worked_around():
    problems = verify_call("write_file", {"path": "a.py", "content": "x = 1\n"},
                           {"status": "error", "error": "refusing to overwrite existing file; ask the user first"})
    assert "別手段で強行せず" in problems[0]
