"""Instant HTML publication backed by private durable storage or explicit local mode."""
from __future__ import annotations

import hashlib
import os
import re
import stat
import errno
import threading
import time
import uuid
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .self_healing import _SECRET_KEY, healing_engine
from . import website_storage

STATIC_ROOT = Path(__file__).resolve().parents[2] / "static"
INSTANT_DIR = STATIC_ROOT / "instant"
MAX_HTML_BYTES = 524_288
MAX_FILES = 128
MAX_TOTAL_BYTES = 32 * 1024 * 1024
MAX_PENDING = 20
APPROVAL_TTL = 600
_LOCK = threading.RLock()
_PENDING: dict[str, dict[str, Any]] = {}

# Sandbox without allow-same-origin gives inline scripts an opaque origin:
# generated JS cannot read the chat application's storage or make same-origin API calls.
PUBLIC_HEADERS = {
    "Content-Security-Policy": "sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox; default-src 'none'; script-src 'unsafe-inline' https:; "
        "style-src 'unsafe-inline' https:; img-src data: https:; font-src data: https:; "
        "connect-src 'none'; frame-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}


def configure_static_root(root: Path) -> None:
    """Host application binds the actual static mount, never a model/user path."""
    global STATIC_ROOT, INSTANT_DIR
    STATIC_ROOT = root.resolve()
    INSTANT_DIR = STATIC_ROOT / "instant"


def _html_bytes(html_content: str) -> bytes:
    if not isinstance(html_content, str) or not html_content.strip():
        raise ValueError("HTMLコンテンツは空にできません。")
    if len(html_content) > MAX_HTML_BYTES:
        raise ValueError("HTML容量は512 KiB以内にしてください。")
    body = html_content.encode("utf-8")
    if len(body) > MAX_HTML_BYTES or "\x00" in html_content:
        raise ValueError("HTML容量または文字の形式が不正です。")
    for key, value in os.environ.items():
        if _SECRET_KEY.search(key) and value.strip():
            secret = value.strip()
            private = key in {"PARTNER_NAME", "CORE_USER_NAME", "CORE_PRIVATE_CONTEXT"}
            found = secret in html_content if private or len(secret) >= 8 else re.search(
                r"(?<![\w-])" + re.escape(secret) + r"(?![\w-])", html_content)
            if found:
                raise ValueError("公開HTMLに秘密情報または非公開設定値が含まれています。")
    return body


def _filename(filename: str | None, *, overwrite: bool = False) -> str:
    if filename is not None and (not isinstance(filename, str) or len(filename) > 200):
        raise ValueError("ファイル名は200文字以内にしてください。")
    if overwrite and isinstance(filename, str) and website_storage.FILENAME_RE.fullmatch(filename):
        return filename
    stem = re.sub(r"[^A-Za-z0-9_-]", "_", Path(filename or "site").stem).strip("_")[:60] or "site"
    # A full random ID isolates each publication and never overwrites the chat UI
    # or a previous artifact, even when the caller requests index.html.
    return f"{stem}_{uuid.uuid4().hex}.html"


def public_base_url() -> str:
    base = os.getenv("RENDER_EXTERNAL_URL", "https://karry-agent-1.onrender.com").rstrip("/")
    parsed = urlsplit(base)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None or parsed.password is not None:
        raise ValueError("公開ベースURLの形式が不正です。")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment or any(ord(c) <= 32 for c in base):
        raise ValueError("公開ベースURLはHTTP(S)のオリジンを指定してください。")
    return base


def _plan(html_content: str, filename: str | None, *, overwrite: bool = False) -> dict[str, Any]:
    body = _html_bytes(html_content)
    name = _filename(filename, overwrite=overwrite)
    return {"html_content": html_content, "filename": name, "sha256": hashlib.sha256(body).hexdigest(),
            "public_url": public_base_url() + "/static/instant/" + name, "size_bytes": len(body),
            "persistence": "durable" if website_storage.storage_mode() == "s3" else "ephemeral",
            "overwrite": bool(overwrite),
            "_storage_identity": website_storage.storage_identity()}


def _publish(plan: dict[str, Any]) -> dict[str, Any]:
    body = _html_bytes(plan["html_content"])
    if hashlib.sha256(body).hexdigest() != plan["sha256"]:
        raise ValueError("確認済みHTMLと内容が一致しません。")
    # Public destination is also part of the confirmed payload.
    if public_base_url() + "/static/instant/" + plan["filename"] != plan["public_url"]:
        raise ValueError("公開先の設定が変わりました。内容を再確認してください。")
    if plan["_storage_identity"] != website_storage.storage_identity():
        raise ValueError("保存先の設定が変わりました。内容を再確認してください。")
    overwrite = bool(plan.get("overwrite"))
    if website_storage.storage_mode() == "s3":
        with _LOCK:
            website_storage.configured_store().put(
                plan["filename"], body, max_files=MAX_FILES, max_total_bytes=MAX_TOTAL_BYTES, overwrite=overwrite
            )
        return _published_result(plan, len(body), durable=True)
    with _LOCK:
        if INSTANT_DIR.is_symlink():
            raise ValueError("公開ディレクトリの形式が不正です。")
        INSTANT_DIR.mkdir(parents=True, exist_ok=True)
        target = INSTANT_DIR / plan["filename"]
        if target.is_symlink():
            raise ValueError("公開ファイルの形式が不正です。")
        entries = list(INSTANT_DIR.iterdir())
        replacing = overwrite and target.is_file()
        existing_size = target.stat().st_size if replacing else 0
        if (not replacing and len(entries) >= MAX_FILES) or sum(p.stat().st_size for p in entries if p.is_file()) - existing_size + len(body) > MAX_TOTAL_BYTES:
            raise ValueError("一時公開領域の容量上限に達しています。")
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(dir=INSTANT_DIR, prefix=".pending-", suffix=".tmp", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(body)
                stream.flush()
            if overwrite:
                os.replace(temporary, target)
            else:
                # Atomic no-replace link: the preannounced URL never serves a partial
                # write and neither an existing file nor symlink is overwritten.
                os.link(temporary, target)
        except FileExistsError:
            raise ValueError("公開ファイルが既に存在します。再作成してください。") from None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    return _published_result(plan, len(body), durable=False)


def _published_result(plan: dict[str, Any], size: int, *, durable: bool) -> dict[str, Any]:
    return {"success": True, "status": "published", "message": "HTMLの即時公開が完了しました。",
            "filename": plan["filename"], "public_url": plan["public_url"], "sha256": plan["sha256"],
            "size_bytes": size, "persistence": "durable" if durable else "ephemeral",
            "warning": "HTMLは外部オブジェクトストレージに保存済みです。Render再起動では消えません。削除・保持設定・サービス停止は別です。" if durable else
                "Renderの再起動・再デプロイ・インスタンス切替で失われる一時公開です。永続保存ではありません。"}


def _error(exc: Exception) -> dict[str, Any]:
    if isinstance(exc, ValueError):
        message = str(exc)
    else:
        healing_engine.analyze_and_heal(exc, {"source": "instant_website", "operation": "publish"})
        message = "HTMLの即時公開に失敗しました。"
    result = {"success": False, "status": "error", "error": message}
    if isinstance(exc, website_storage.StorageError):
        result["error_code"] = exc.code
    return result


def deploy_instant_website(html_content: str, filename: str | None = None, overwrite: bool = False) -> dict[str, Any]:
    """Publish an exact caller-supplied payload; model registry uses prepare instead."""
    try:
        return _publish(_plan(html_content, filename, overwrite=overwrite))
    except Exception as exc:
        return _error(exc)


def prepare_instant_website(html_content: str, filename: str | None = None, overwrite: bool = False) -> dict[str, Any]:
    """Model calls only stage the exact payload for owner confirmation, never publish."""
    try:
        plan = _plan(html_content, filename, overwrite=overwrite)
        return prepare_plan(plan)
    except Exception as exc:
        return _error(exc)


def prepare_plan(plan: dict[str, Any]) -> dict[str, Any]:
    """Renew confirmation for a persisted exact snapshot without changing its filename."""
    try:
        body = _html_bytes(plan['html_content'])
        if hashlib.sha256(body).hexdigest() != plan['sha256'] or plan['_storage_identity'] != website_storage.storage_identity() or plan['public_url'] != public_base_url() + '/static/instant/' + plan['filename']:
            raise ValueError('保存済み下書きの内容または公開先が変わりました。再作成してください。')
        with _LOCK:
            now = time.monotonic()
            for key in list(_PENDING):
                if _PENDING[key]["expires"] <= now:
                    _PENDING.pop(key)
            identity = tuple(plan[key] for key in ('filename','sha256','public_url','_storage_identity'))
            approval_id = next((key for key, saved in _PENDING.items() if tuple(saved[field] for field in ('filename','sha256','public_url','_storage_identity')) == identity), None)
            if approval_id is None:
                if len(_PENDING) >= MAX_PENDING:
                    raise ValueError("公開確認待ちが上限に達しています。")
                approval_id = uuid.uuid4().hex
            _PENDING[approval_id] = {**plan, "expires": now + APPROVAL_TTL}
        return {"success": False, "status": "needs_user_action", "confirmation_required": True,
                "approval_id": approval_id, "preview": {**{key: value for key, value in plan.items() if not key.startswith("_")}, 'public_url': None, 'planned_public_url': plan['public_url']}, "expires_in_seconds": APPROVAL_TTL,
                "message": "HTMLを作成しました。チャット内の非公開プレビューで確認できます。まだ外部には公開されていません。\nこの内容で外部向けの公開URLを発行（公開）しますか？",
                "confirmation_endpoint": "/api/agent/websites/confirm"}
    except Exception as exc:
        return _error(exc)


def confirm_instant_website(approval_id: str, sha256: str, confirmed: bool) -> dict[str, Any]:
    """Called only by the authenticated owner API, never exposed as a model tool."""
    with _LOCK:
        plan = _PENDING.get(approval_id)
        if plan is None or plan["expires"] <= time.monotonic():
            _PENDING.pop(approval_id, None)
            return _error(ValueError("確認待ちが存在しないか、有効期限が切れています。"))
        if sha256 != plan["sha256"]:
            return _error(ValueError("確認対象のSHA256が一致しません。"))
        if not confirmed:
            _PENDING.pop(approval_id)
            return {"success": False, "status": "cancelled", "message": "公開をキャンセルしました。"}
        # Remove before side effect: concurrent/replayed confirmations cannot publish twice.
        _PENDING.pop(approval_id)
        try:
            return _publish(plan)
        except Exception as exc:
            return _error(exc)


def public_artifact_path(filename: str) -> Path | None:
    if not website_storage.FILENAME_RE.fullmatch(filename) or website_storage.storage_mode() != "local" or INSTANT_DIR.is_symlink():
        return None
    target = INSTANT_DIR / filename
    return target if target.is_file() and not target.is_symlink() else None


def public_artifact_content(filename: str) -> bytes | Path | None:
    if not website_storage.FILENAME_RE.fullmatch(filename):
        return None
    if website_storage.storage_mode() == "local":
        return public_artifact_path(filename)
    try:
        return website_storage.configured_store().get(filename)
    except website_storage.StorageError as exc:
        if exc.code == "not_found":
            return None
        raise


def read_local_artifact(path: Path) -> bytes:
    """Read before response headers; do not follow a replacement symlink."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise FileNotFoundError('unmanaged artifact') from None
        raise
    with os.fdopen(descriptor, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise FileNotFoundError('unmanaged artifact')
        if not 0 < info.st_size <= MAX_HTML_BYTES:
            raise website_storage.StorageError('保存済み成果物の容量が不正です。', 'storage_integrity')
        body = stream.read(MAX_HTML_BYTES + 1)
        if len(body) != info.st_size:
            raise website_storage.StorageError('保存済み成果物の内容検証に失敗しました。', 'storage_integrity')
        body.decode('utf-8')
        return body
