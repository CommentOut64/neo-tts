import mimetypes
from pathlib import Path

from fastapi.testclient import TestClient

from backend.app.core.settings import AppSettings
from backend.app.main import create_app


def _build_frontend_dist(root: Path) -> Path:
    frontend_dir = root / "frontend-dist"
    assets_dir = frontend_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    (frontend_dir / "index.html").write_text(
        '<!doctype html><html><body><script type="module" src="/assets/index-test.js"></script></body></html>',
        encoding="utf-8",
    )
    (assets_dir / "index-test.js").write_text("console.log('ok');\n", encoding="utf-8")
    (assets_dir / "chunk-test.mjs").write_text("export const ok = true;\n", encoding="utf-8")
    (assets_dir / "index-test.css").write_text("body { margin: 0; }\n", encoding="utf-8")
    return frontend_dir


def test_frontend_spa_overrides_polluted_windows_js_mime_types(tmp_path: Path, monkeypatch) -> None:
    _build_frontend_dist(tmp_path)

    # 先确保 mimetypes 已完成初始化，再模拟 Windows 注册表将 .js/.mjs/.css 污染为 text/plain。
    mimetypes.init()
    monkeypatch.setitem(mimetypes.types_map, ".js", "text/plain")
    monkeypatch.setitem(mimetypes.types_map, ".mjs", "text/plain")
    monkeypatch.setitem(mimetypes.types_map, ".css", "text/plain")

    settings = AppSettings(
        project_root=tmp_path,
        voices_config_path=tmp_path / "voices.json",
        resources_root=tmp_path,
        distribution_kind="portable",
    )
    app = create_app(settings=settings)
    client = TestClient(app)

    js_resp = client.get("/assets/index-test.js")
    assert js_resp.status_code == 200
    assert js_resp.headers["content-type"].startswith(("text/javascript", "application/javascript"))

    mjs_resp = client.get("/assets/chunk-test.mjs")
    assert mjs_resp.status_code == 200
    assert mjs_resp.headers["content-type"].startswith(("text/javascript", "application/javascript"))

    css_resp = client.get("/assets/index-test.css")
    assert css_resp.status_code == 200
    assert css_resp.headers["content-type"].startswith("text/css")

    html_resp = client.get("/")
    assert html_resp.status_code == 200
    assert html_resp.headers["content-type"].startswith("text/html")
