"""第一阶段用户工作台的静态资源白名单。

静态页面放在包内 ``issuelens/resources/web``，这样本机 ``workbench`` 与安装后的
wheel 都能提供同一份 HTML/CSS/ES Modules；GitHub Pages 由构建脚本只复制这里列出的
白名单文件并生成 ``release_manifest.json``。服务端只按固定路由表读取文件，不接受
任意路径参数，避免把 ``data/private`` 或真实工单语料带进静态发布。
"""

from __future__ import annotations

from pathlib import Path
from typing import Dict, Tuple

from . import config

WEB_ROOT = config.PACKAGE_DIR / "resources" / "web"

# (相对路径, Content-Type)；顺序固定，也是静态发布清单的 UI 文件白名单。
STATIC_FILES: Tuple[Tuple[str, str], ...] = (
    ("index.html", "text/html; charset=utf-8"),
    ("styles.css", "text/css; charset=utf-8"),
    ("app.js", "text/javascript; charset=utf-8"),
    ("lib/sha256.js", "text/javascript; charset=utf-8"),
    ("lib/contract.js", "text/javascript; charset=utf-8"),
    ("lib/static-source.js", "text/javascript; charset=utf-8"),
    ("lib/live-source.js", "text/javascript; charset=utf-8"),
)

GENERATED_FILES: Tuple[Tuple[str, str], ...] = (
    ("data/demo_bundle.json", "application/json; charset=utf-8"),
    ("release_manifest.json", "application/json; charset=utf-8"),
)

# 发布清单中计算 SHA-256 的文件（清单自身不写入自身哈希）。
RELEASE_HASHED_FILES: Tuple[str, ...] = tuple(
    path for path, _content_type in STATIC_FILES
) + ("data/demo_bundle.json",)

# manifest 之外允许存在于发布目录的唯一文件。
RELEASE_FILE_PATHS = frozenset(RELEASE_HASHED_FILES + ("release_manifest.json",))

CONTENT_TYPES: Dict[str, str] = {
    path: content_type
    for path, content_type in (*STATIC_FILES, *GENERATED_FILES)
}

# 服务端 GET 路由 -> 固定文件，不拼接请求路径片段。
ROUTE_TO_FILE: Dict[str, str] = {
    "/": "index.html",
    "/index.html": "index.html",
    "/styles.css": "styles.css",
    "/app.js": "app.js",
    "/lib/sha256.js": "lib/sha256.js",
    "/lib/contract.js": "lib/contract.js",
    "/lib/static-source.js": "lib/static-source.js",
    "/lib/live-source.js": "lib/live-source.js",
    "/data/demo_bundle.json": "data/demo_bundle.json",
    "/release_manifest.json": "release_manifest.json",
}

STATIC_ROUTE_PATHS = frozenset(ROUTE_TO_FILE)


def web_root() -> Path:
    return WEB_ROOT
