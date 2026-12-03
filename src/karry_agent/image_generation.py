"""Gemini による画像生成ツール。

生成画像はタスクの非公開画像ストア（R2/S3 またはメモリ）へ保存し、チャットの回答に
画像 ID として添付する。存在しないファイル名・URL を返さない。
"""
from __future__ import annotations

import contextlib
import logging
import contextvars
import io
import os
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

DEFAULT_MODEL = "gemini-2.5-flash-image"
logger = logging.getLogger(__name__)
MAX_IMAGES_PER_RUN = 4
MAX_PROMPT_CHARS = 4000
_SAFE_STORE_ERRORS = {"ImageAttachmentError", "TaskStorageError"}

Store = Callable[[bytes, str, str], dict[str, Any]]


@dataclass
class GenerationContext:
    store: Store
    image_ids: list[str] = field(default_factory=list)
    api_calls: int = 0


_CONTEXT: contextvars.ContextVar[GenerationContext | None] = contextvars.ContextVar("karry_image_generation", default=None)
_REFERENCES: contextvars.ContextVar[tuple[tuple[dict[str, Any], ...], bool]] = contextvars.ContextVar(
    "karry_image_references", default=((), False))
PHOTO_SLOT_INSTRUCTION = (
    "\n\nレイアウト指定: 画面の左側（幅の約40%）には、あとで本物の写真をそのまま貼り付けます。"
    "そこには人物・顔・文字を描かず、写真が映える無地または控えめな装飾の空き領域にしてください。"
    "タイトルや文章・装飾は右側にまとめてください。")
_RATIO_RULES = (("9:16", ("9:16", "縦長", "ストーリー")), ("1:1", ("正方形", "1:1", "アイコン")),
                ("16:9", ("スライド", "16:9", "横長", "プレゼン", "slide")))


@contextlib.contextmanager
def generation_context(store: Store) -> Iterator[GenerationContext]:
    """1 回のチャット実行の間だけ、生成画像の保存先を有効にする。"""
    context = GenerationContext(store)
    token = _CONTEXT.set(context)
    try:
        yield context
    finally:
        _CONTEXT.reset(token)


@contextlib.contextmanager
def references(images: list[dict[str, Any]] | None, keep_photo: bool = False) -> Iterator[None]:
    """この実行で添付された画像を generate_image の参照にする。keep_photo=True なら1枚目を描き直さず合成する。"""
    usable = tuple(image for image in images or () if isinstance(image.get("data"), bytes) and image["data"])
    token = _REFERENCES.set((usable, keep_photo and bool(usable)))
    try:
        yield
    finally:
        _REFERENCES.reset(token)


def aspect_ratio_for(text: str) -> str | None:
    lowered = text.lower()
    return next((ratio for ratio, words in _RATIO_RULES if any(word in lowered for word in words)), None)


def crop_to_ratio(body: bytes, ratio: str) -> bytes:
    """Gemini は 16:9 指定でも 1344×768 などの近い比率で返すため、中央を切り出して指定どおりの比率にする。"""
    from PIL import Image

    rw, rh = (int(v) for v in ratio.split(":"))
    with Image.open(io.BytesIO(body)) as source:
        image = source.convert("RGB")
    width, height = image.size
    target_w, target_h = min(width, round(height * rw / rh)), min(height, round(width * rh / rw))
    if (target_w, target_h) == (width, height):
        return body
    left, top = (width - target_w) // 2, (height - target_h) // 2
    out = io.BytesIO()
    image.crop((left, top, left + target_w, top + target_h)).save(out, format="PNG")
    return out.getvalue()


def place_photo(canvas: bytes, photo: bytes) -> bytes:
    """生成した背景の左側に、添付写真を描き直さず（切り抜き・縮小のみで）白枠付きで配置する。"""
    from PIL import Image, ImageOps

    with Image.open(io.BytesIO(canvas)) as source:
        background = source.convert("RGB")
    with Image.open(io.BytesIO(photo)) as source:
        picture = ImageOps.exif_transpose(source).convert("RGB")
    width, height = background.size
    box_h = int(height * 0.72)
    box_w = min(int(box_h * 3 / 4), int(width * 0.36))
    box_h = min(box_h, int(box_w * 4 / 3))
    fitted = ImageOps.fit(picture, (box_w, box_h), Image.Resampling.LANCZOS, centering=(0.5, 0.4))
    border = max(4, width // 160)
    frame = Image.new("RGB", (box_w + 2 * border, box_h + 2 * border), "white")
    frame.paste(fitted, (border, border))
    background.paste(frame, (int(width * 0.06), (height - frame.height) // 2))
    out = io.BytesIO()
    background.save(out, format="JPEG", quality=95)
    return out.getvalue()


def generated_ids() -> list[str]:
    context = _CONTEXT.get()
    return list(context.image_ids) if context else []


def api_calls() -> int:
    context = _CONTEXT.get()
    return context.api_calls if context else 0


def _client() -> Any:
    from .core import get_client

    return get_client()


def _inline_image(response: Any) -> tuple[bytes, str] | None:
    for candidate in getattr(response, "candidates", None) or []:
        content = getattr(candidate, "content", None)
        for part in getattr(content, "parts", None) or []:
            inline = getattr(part, "inline_data", None)
            data = getattr(inline, "data", None)
            if isinstance(data, bytes) and data:
                return data, getattr(inline, "mime_type", None) or "image/png"
    return None


def finish_reasons(response: Any) -> list[str]:
    return [str(getattr(c, "finish_reason", "")) for c in getattr(response, "candidates", None) or []][:3]


def _to_jpeg(body: bytes) -> bytes:
    from PIL import Image

    with Image.open(io.BytesIO(body)) as source:
        rgb = source.convert("RGB")
    try:
        out = io.BytesIO()
        rgb.save(out, format="JPEG", quality=90)
        return out.getvalue()
    finally:
        rgb.close()


def _api_error(exc: Exception) -> dict[str, Any]:
    code = getattr(exc, "code", None)
    if code == 429:
        message = "画像生成の利用上限に達しました。時間を置くか、Gemini API の利用枠・課金設定を確認してください。"
    elif code in {400, 403, 404}:
        message = "画像生成モデルを利用できません。GEMINI_IMAGE_MODEL と Gemini API キーの利用設定を確認してください。"
    else:
        message = "画像生成 API が一時的に応答しませんでした。少し待ってから再度依頼してください。"
    return {"status": "error", "error": message, "error_code": "generation_failed"}


SCENE_STYLE = ("Photorealistic, cinematic still frame, natural lighting, rich detail, shallow depth of field. "
               "No text, no letters, no captions, no watermark, no logo.")


def scene_image(prompt: str, aspect_ratio: str = "16:9") -> bytes | None:
    """One Gemini-generated JPEG for a video scene, or None (no key, API error, filtered) so callers fall back."""
    text = prompt.strip() if isinstance(prompt, str) else ""
    if not text:
        return None
    from google.genai import types

    try:
        client = _client()  # keep a reference: a collected Client closes its HTTP session mid-request
        response = client.models.generate_content(
            model=os.getenv("GEMINI_IMAGE_MODEL", DEFAULT_MODEL),
            contents=f"{text[:MAX_PROMPT_CHARS - 300]}\n\n{SCENE_STYLE}",
            config=types.GenerateContentConfig(response_modalities=["IMAGE"],
                                               image_config=types.ImageConfig(aspect_ratio=aspect_ratio)),
        )
        found = _inline_image(response)
        if not found:
            logger.warning("Gemini scene image: no image returned (finish=%s)", finish_reasons(response))
        return _to_jpeg(found[0]) if found else None
    except Exception as exc:  # noqa: BLE001 - a missing scene image must never fail the video
        logger.warning("Gemini scene image failed: %s %s", type(exc).__name__, getattr(exc, "code", ""))
        return None


def generate_image(prompt: str, aspect_ratio: str | None = None) -> dict[str, Any]:
    """プロンプトから画像を 1 枚生成し、タスクに保存してチャットに表示する。添付画像があれば参照する。"""
    text = prompt.strip() if isinstance(prompt, str) else ""
    if not text:
        return {"status": "error", "error": "生成したい画像の内容を指定してください。"}
    context = _CONTEXT.get()
    if context is None:
        return {"status": "error", "error": "画像生成は Web チャットのタスク内でのみ利用できます。"}
    if len(context.image_ids) >= MAX_IMAGES_PER_RUN:
        return {"status": "error", "error": f"1 回の依頼で生成できる画像は {MAX_IMAGES_PER_RUN} 枚までです。"}

    from google.genai import errors, types

    refs, keep_photo = _REFERENCES.get()
    ratio = aspect_ratio if aspect_ratio in {"16:9", "9:16", "1:1", "4:3", "3:4"} else aspect_ratio_for(text)
    if keep_photo:
        contents: Any = text[:MAX_PROMPT_CHARS - len(PHOTO_SLOT_INSTRUCTION)] + PHOTO_SLOT_INSTRUCTION
    elif refs:
        contents = [types.Part.from_text(text=text[:MAX_PROMPT_CHARS]),
                    *[types.Part.from_bytes(data=image["data"], mime_type=image.get("mime_type") or "image/jpeg") for image in refs]]
    else:
        contents = text[:MAX_PROMPT_CHARS]
    try:
        client = _client()
        context.api_calls += 1
        response = client.models.generate_content(
            model=os.getenv("GEMINI_IMAGE_MODEL", DEFAULT_MODEL),
            contents=contents,
            config=types.GenerateContentConfig(response_modalities=["IMAGE"],
                                               image_config=types.ImageConfig(aspect_ratio=ratio) if ratio else None),
        )
    except errors.APIError as exc:
        return _api_error(exc)
    except ValueError:
        return {"status": "error", "error": "GEMINI_API_KEY が設定されていないため画像を生成できません。"}
    except Exception:
        return {"status": "error", "error": "画像生成 API に接続できませんでした。", "error_code": "generation_failed"}

    found = _inline_image(response)
    if found is None:
        return {"status": "error", "error": "画像が返されませんでした。安全フィルター等の可能性があります。内容を変えて再度依頼してください。",
                "error_code": "output_missing"}
    try:
        canvas = crop_to_ratio(found[0], ratio) if ratio else found[0]
        body = place_photo(canvas, refs[0]["data"]) if keep_photo else _to_jpeg(canvas)
        meta = context.store(body, "image/jpeg", f"generated-{len(context.image_ids) + 1}.jpg")
    except Exception as exc:
        message = str(exc) if type(exc).__name__ in _SAFE_STORE_ERRORS else "生成画像を保存できませんでした。"
        return {"status": "error", "error": message, "error_code": "storage_failed"}
    context.image_ids.append(meta["id"])
    return {
        "status": "success",
        "image_id": meta["id"],
        "width": meta["width"],
        "height": meta["height"],
        "photo_kept": keep_photo,
        "message": ("画像を生成して保存しました。" + ("添付写真は描き直さずそのまま配置しました。" if keep_photo else "")
                    + "画像はこの回答に自動で表示されます。URL・ファイルパス・Markdown の画像リンクは書かないでください。"),
    }
