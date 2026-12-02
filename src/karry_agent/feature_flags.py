"""Public-portfolio gate for experimental features.

Video generation, the media DB API, Optimus self-evolution, the self-correction loop and autonomous runs are still
experimental. They stay off (404, hidden from the UI and /docs) unless the
deployment sets ``KARRY_EXPERIMENTAL_FEATURES=1``, e.g. on a sandbox service.
The novel-to-webtoon pipeline can be published on its own with ``KARRY_WEBTOON=1``.
Video (chat generation, ``/api/video*``) is switched off even then unless ``KARRY_VIDEO=1`` is also set.
"""
from __future__ import annotations

import os

from starlette.responses import JSONResponse

WEBTOON_PREFIX = "/api/webtoon"
VIDEO_PREFIX = "/api/video"
EXPERIMENTAL_PREFIXES = (VIDEO_PREFIX, "/api/media", "/api/optimus", "/api/agent/self-correction", "/api/autonomy", "/monitor", "/companion", "/device-sw.js", WEBTOON_PREFIX)


def _flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _under(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix + "/")


def experimental_enabled() -> bool:
    return _flag("KARRY_EXPERIMENTAL_FEATURES")


def video_enabled() -> bool:
    return experimental_enabled() and _flag("KARRY_VIDEO")


def webtoon_enabled() -> bool:
    return experimental_enabled() or _flag("KARRY_WEBTOON")


def is_experimental_path(path: str) -> bool:
    return any(_under(path, prefix) for prefix in EXPERIMENTAL_PREFIXES)


def path_enabled(path: str) -> bool:
    if _under(path, VIDEO_PREFIX):
        return video_enabled()
    if not is_experimental_path(path) or experimental_enabled():
        return True
    return _under(path, WEBTOON_PREFIX) and webtoon_enabled()


def public_features() -> dict[str, bool]:
    return {"experimental": experimental_enabled(), "webtoon": webtoon_enabled(), "video": video_enabled()}


class ExperimentalFeatureGate:
    """Answer 404 for disabled experimental routes before any other middleware runs."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http" and not path_enabled(scope.get("path", "")):
            return await JSONResponse({"detail": "Not Found"}, status_code=404)(scope, receive, send)
        return await self.app(scope, receive, send)
