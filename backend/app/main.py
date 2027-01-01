import mimetypes
from pathlib import Path
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse
from starlette.staticfiles import StaticFiles

from backend.app.api.router import api_router
from backend.app.core.exceptions import register_exception_handlers
from backend.app.core.lifespan import app_lifespan
from backend.app.core.logging import configure_logging
from backend.app.core.settings import AppSettings, get_settings


_FRONTEND_MIME_TYPES: tuple[tuple[str, str], ...] = (
    (".js", "text/javascript"),
    (".mjs", "text/javascript"),
    (".css", "text/css"),
    (".html", "text/html"),
    (".htm", "text/html"),
    (".json", "application/json"),
    (".svg", "image/svg+xml"),
    (".wasm", "application/wasm"),
    (".ico", "image/x-icon"),
    (".woff2", "font/woff2"),
)


def _ensure_frontend_mime_types() -> None:
    """显式锁定前端静态资源的标准 MIME 类型。

    Windows 下 Python `mimetypes` 默认会读取注册表 `HKEY_CLASSES_ROOT\\<ext>\\Content Type`，
    当 `.js` 被第三方软件改写为 `text/plain` 时，Chromium 对 ES Module 的严格 MIME 校验会拒载脚本并导致白屏。
    """
    for ext, media_type in _FRONTEND_MIME_TYPES:
        mimetypes.add_type(media_type, ext, strict=True)


def _mount_frontend_spa(app: FastAPI, frontend_dir: Path) -> None:
    """非开发模式下，由后端托管前端 SPA 静态资源。

    挂载顺序在所有 API 路由之后，确保 /health、/v1/* 等 API 路由优先匹配。
    """
    _ensure_frontend_mime_types()
    assets_dir = frontend_dir / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="frontend-assets")

    index_html = frontend_dir / "index.html"

    @app.get("/{full_path:path}", include_in_schema=False)
    async def spa_fallback(full_path: str) -> FileResponse:
        # 请求路径在 frontend-dist/ 下对应实际文件时直接返回（如 512.ico）
        candidate = (frontend_dir / full_path).resolve()
        if candidate.is_file() and candidate.is_relative_to(frontend_dir.resolve()):
            return FileResponse(str(candidate))
        # 否则返回 index.html，由前端 Vue Router 处理 SPA 路由
        return FileResponse(str(index_html))


def create_app(settings: AppSettings | None = None) -> FastAPI:
    app_settings = settings or get_settings()
    configure_logging(project_root=app_settings.project_root)
    app = FastAPI(title="GPT-SoVITS Rebuild Backend", lifespan=app_lifespan)
    app.state.settings = app_settings

    @app.middleware("http")
    async def request_id_middleware(request: Request, call_next):
        request_id = request.headers.get("x-request-id") or uuid4().hex
        request.state.request_id = request_id
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response

    register_exception_handlers(app)
    app.include_router(api_router)

    if app_settings.distribution_kind != "development":
        frontend_dir = app_settings.resources_root / "frontend-dist"
        if frontend_dir.is_dir():
            _mount_frontend_spa(app, frontend_dir)

    return app


def __getattr__(name: str):
    if name == "app":
        return create_app()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
