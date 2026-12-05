"""Plan → Execute → Verify → Fix bookkeeping and safety stops for the ReAct loop in ``core``."""
from __future__ import annotations

import ast
import json
import logging
import os
import re
import time
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from . import html_repair

logger = logging.getLogger(__name__)

PLAN_TOOL = "update_plan"
PLAN_DECLARATION = {
    "name": PLAN_TOOL,
    "description": "複数の作業が必要な依頼で、最初に完了条件と手順を登録し、手順を終えるたびに状態を更新する。ツール不要の短い質問では使わない",
    "parameters": {
        "type": "object",
        "properties": {
            "goal": {"type": "string", "description": "完了条件（何ができていれば完了か）"},
            "steps": {"type": "array", "items": {"type": "object", "properties": {
                "title": {"type": "string"},
                "status": {"type": "string", "enum": ["pending", "in_progress", "done", "skipped"]}},
                "required": ["title", "status"]}},
        },
        "required": ["steps"],
    },
}
LOOP_INSTRUCTION = """複数の作業が必要な依頼では、最初の応答で update_plan に完了条件（goal）と具体的な手順（steps）を登録し、同じ応答で最初の手順のツールも呼んでください。
各ツール結果が期待通りか確認し、エラーや不備があれば原因を特定して修正・再試行してください。手順を終えたら update_plan で status=done に更新し、すべての完了条件を満たすまで次の手順へ進んでください。
コマンドが許可されていない・ツールが失敗した場合も作業全体を止めず、エラー内容（hint があればそれ）を踏まえて許可された別のツールやコマンドに切り替えてください。代替できない手順は update_plan で status=skipped（保留）にし、次の手順へ進んでください。
上書き確認・ワークスペース外・秘密ファイル・権限などの安全上の拒否は、同じことを別の手段で強行せず保留にし、最終回答で何がユーザーの確認待ちかを伝えてください。
最終回答には成果物（コード・HTML・回答本文）を省略せずに含めてください。"""
_SAFETY_REFUSAL_RE = re.compile(r"ask the user|allowlist|refus|not allowed|permission|forbidden|確認|許可", re.IGNORECASE)
_SKIP_NOTE = "（安全上の拒否です。同じことを別手段で強行せず、許可された代替手段に切り替えるか、この手順を保留して次へ進んでください）"
_PROGRESS: ContextVar[Callable[[dict[str, Any]], None] | None] = ContextVar("agent_loop_progress", default=None)
_FENCE_RE = re.compile(r"```(html|python|py|json)\s*\n([\s\S]*?)(?:```|\Z)", re.IGNORECASE)


def _env_int(name: str, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(os.getenv(name, str(default)))))
    except ValueError:
        return default


@dataclass(frozen=True)
class LoopLimits:
    max_steps: int = 100
    max_consecutive_failures: int = 5
    timeout_seconds: float = 300.0
    max_same_error: int = 3

    @classmethod
    def from_env(cls) -> LoopLimits:
        return cls(_env_int("KARRY_LOOP_MAX_STEPS", 100, 1, 200),
                   _env_int("KARRY_LOOP_MAX_FAILURES", 5, 1, 10),
                   float(_env_int("KARRY_LOOP_TIMEOUT_SECONDS", 300, 10, 3600)),
                   _env_int("KARRY_LOOP_MAX_REPEATS", 3, 1, 10))


def set_progress_listener(listener: Callable[[dict[str, Any]], None] | None) -> Any:
    return _PROGRESS.set(listener)


def reset_progress_listener(token: Any) -> None:
    _PROGRESS.reset(token)


def _code_problem(kind: str, text: str, label: str) -> str | None:
    kind = kind.lower()
    if kind == "html":
        if not html_repair.is_complete(text.strip()):
            return f"{label} のHTMLが途中で切れています（</html> まで閉じていません）"
    elif kind in {"python", "py"}:
        try:
            ast.parse(text)
        except SyntaxError as exc:
            return f"{label} のPythonに構文エラーがあります（{exc.lineno}行目: {exc.msg}）"
    elif kind == "json":
        try:
            json.loads(text)
        except ValueError as exc:
            return f"{label} のJSONが不正です（{exc}）"
    return None


def verify_call(name: str, args: dict[str, Any], result: Any) -> list[str]:
    """Problems an Observation shows, in plain words the model can act on (empty = as expected)."""
    problems: list[str] = []
    if isinstance(result, dict):
        if result.get("error") or result.get("status") in {"error", "failed"}:
            error = str(result.get("error") or result.get("message") or "error")[:300]
            note = _SKIP_NOTE if _SAFETY_REFUSAL_RE.search(error) else ""
            hint = f"（ヒント: {str(result['hint'])[:300]}）" if result.get("hint") else ""
            problems.append(f"{name} が失敗しました: {error}{hint}{note}")
        code = result.get("returncode", result.get("exit_code"))
        if isinstance(code, int) and code != 0:
            problems.append(f"{name} の終了コードが {code} です")
    if name == "deploy_instant_website" and isinstance(args.get("html_content"), str):
        problem = _code_problem("html", args["html_content"], "html_content")
        problems += [problem] if problem else []
    for key in ("content", "html_content"):
        path = str(args.get("path") or args.get("filepath") or args.get("filename") or "")
        text = args.get(key)
        ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
        if isinstance(text, str) and ext in {"html", "htm", "py", "json"} and name != "deploy_instant_website":
            problem = _code_problem("html" if ext.startswith("htm") else ext, text, path)
            problems += [problem] if problem else []
    return problems


def verify_answer(text: str) -> list[str]:
    problems = []
    for kind, body in _FENCE_RE.findall(text):
        problem = _code_problem(kind, body, "回答内のコード")
        if problem:
            problems.append(problem)
    if not text.strip():
        problems.append("最終回答が空です")
    return problems


@dataclass
class LoopState:
    """One task's plan, progress and stop conditions."""

    limits: LoopLimits = field(default_factory=LoopLimits)
    started: float = field(default_factory=lambda: time.monotonic())
    goal: str = ""
    steps: list[dict[str, str]] = field(default_factory=list)
    failures: int = 0
    last_problem: str = ""
    repeats: int = 0
    stop_reason: str = ""
    stop_detail: str = ""
    problems: list[str] = field(default_factory=list)
    nudged: bool = False
    incidents: list[str] = field(default_factory=list)

    def take_problems(self) -> list[str]:
        problems, self.problems = self.problems, []
        return problems

    def remaining(self) -> float:
        return self.limits.timeout_seconds - (time.monotonic() - self.started)

    def update_plan(self, args: dict[str, Any]) -> dict[str, Any]:
        steps = [{"title": str(s.get("title", ""))[:200], "status": str(s.get("status", "pending"))}
                 for s in (args.get("steps") or []) if isinstance(s, dict) and s.get("title")][:20]
        if not steps:
            return {"status": "error", "error": "steps に1件以上の手順を指定してください"}
        self.goal = str(args.get("goal") or self.goal)[:500]
        self.steps = steps
        return {"status": "ok", "goal": self.goal, "remaining": [s["title"] for s in steps if s["status"] != "done"]}

    def unfinished(self) -> list[str]:
        return [s["title"] for s in self.steps if s["status"] not in {"done", "skipped"}]

    def skipped(self) -> list[str]:
        return [s["title"] for s in self.steps if s["status"] == "skipped"]

    def record(self, problems: list[str]) -> bool:
        """Register one step's verification; True when the consecutive-failure stop fires."""
        if not problems:
            self.failures, self.last_problem, self.repeats = 0, "", 0
            return False
        signature = problems[0]
        self.repeats = self.repeats + 1 if signature == self.last_problem else 1
        self.failures += 1
        self.last_problem = signature
        for problem in problems:
            logger.warning("agent loop problem recorded: %s", problem[:300])
            if problem not in self.incidents and len(self.incidents) < 20:
                self.incidents.append(problem)
        if self.repeats >= self.limits.max_same_error:
            self.stop("repeats", signature)
            return True
        if self.failures >= self.limits.max_consecutive_failures:
            self.stop("errors", signature)
            return True
        return False

    def check(self, step: int) -> bool:
        """True when the loop must stop before running ``step``."""
        if step > self.limits.max_steps:
            self.stop("max_steps", f"{self.limits.max_steps} ステップ")
        elif self.remaining() <= 0:
            self.stop("timeout", f"{self.limits.timeout_seconds:.0f} 秒")
        return bool(self.stop_reason)

    def stop(self, reason: str, detail: str) -> None:
        if not self.stop_reason:
            self.stop_reason, self.stop_detail = reason, detail

    def progress(self, step: int, message: str, **extra: Any) -> None:
        event = {"step": step, "max_steps": self.limits.max_steps, "message": message,
                 "elapsed_seconds": round(time.monotonic() - self.started, 1), **extra}
        logger.info("agent loop step %s/%s: %s", step, self.limits.max_steps, message)
        listener = _PROGRESS.get()
        if listener is not None:
            try:
                listener(event)
            except Exception:
                logger.debug("progress listener failed", exc_info=True)

    def feedback(self, problems: list[str]) -> str:
        return ("[自動検証] 期待通りではありません:\n- " + "\n- ".join(problems)
                + "\n原因を特定し、修正してから再試行してください。同じ操作をそのまま繰り返さないでください。"
                + "許可されていない操作は hint の代替手段に切り替え、代替できなければ update_plan でその手順を skipped にして次の手順へ進んでください。"
                + "安全上の拒否を別の方法で強行してはいけません。")

    def incident_note(self, limit: int = 5) -> str:
        if not self.incidents:
            return ""
        shown = [p[:200] for p in self.incidents[:limit]]
        more = f"（ほか{len(self.incidents) - limit}件）" if len(self.incidents) > limit else ""
        return "\n📝 途中で発生した問題（記録）:\n- " + "\n- ".join(shown) + more

    def completion_note(self) -> str:
        notes = ""
        if self.steps:
            if self.unfinished():
                notes = "\n\n⏸ 未完了の手順: " + "、".join(self.unfinished())
            else:
                notes = "\n\n✅ 完了条件" + (f"「{self.goal}」" if self.goal else "") + "を満たしました（" + \
                    " → ".join(s["title"] for s in self.steps if s["status"] == "done") + "）"
            if self.skipped():
                notes += "\n⏭ 保留した手順: " + "、".join(self.skipped())
        # Recovered problems stay in the log; the answer lists them only when work was left behind.
        incidents = self.incident_note() if self.skipped() or self.unfinished() else ""
        return notes + incidents

    def stop_report(self, completed_actions: list[str], last_text: str = "") -> str:
        reason = {"max_steps": f"最大ステップ数（{self.stop_detail}）に達した",
                  "timeout": f"制限時間（{self.stop_detail}）を超えた",
                  "errors": f"失敗が{self.limits.max_consecutive_failures}回続いた",
                  "repeats": f"同じエラーが{self.limits.max_same_error}回続いた"}.get(self.stop_reason, self.stop_detail)
        lines = [f"⚠ 安全装置で途中停止しました（{reason}ため）。"]
        done = [s["title"] for s in self.steps if s["status"] == "done"] or completed_actions
        lines.append("✅ 完了したこと: " + ("、".join(done) if done else "まだありません"))
        stopped = self.unfinished()
        if self.stop_reason in {"errors", "repeats"}:
            lines.append(f"⛔ 止まった箇所: {self.stop_detail}")
        if stopped:
            lines.append("⏸ 未完了: " + "、".join(stopped))
        if self.skipped():
            lines.append("⏭ 保留: " + "、".join(self.skipped()))
        incidents = self.incident_note()
        if incidents:
            lines.append(incidents.lstrip("\n"))
        hint = {"max_steps": "依頼を小さく分けるか、「続きをやって」と送ると残りから再開します。",
                "timeout": "「続きをやって」と送ると残りから再開します。重い処理は依頼を分けてください。",
                "errors": "上のエラー内容（入力・ファイル名・権限など）を直してから、もう一度依頼してください。",
                "repeats": "同じ操作が同じエラーで失敗し続けました。原因（入力・ファイル名・権限など）を直すか、別のやり方を指示してください。"}
        lines.append("➡ 次にどうすれば: " + hint.get(self.stop_reason, "内容を確認して再度依頼してください。"))
        if last_text.strip():
            lines.append("\n途中までの回答:\n" + last_text.strip())
        return "\n".join(lines)
