"""工作区与会话目录。

默认布局：workspace/<session>/，可用 LITAGENT_WORKSPACE / LITAGENT_SESSION 覆盖。
会话元数据写在 session.json：title 为展示名，temporary 标记“新建但还没发过言”。
"""
from __future__ import annotations

import json
import os
import re
import shutil
from datetime import datetime
from pathlib import Path

META_NAME = "session.json"
SESSION_NAME_RE = re.compile(r"[^A-Za-z0-9_.-]")
MAX_SESSION_NAME = 64


def workspace_root():
    return Path(
        os.environ.get("LITAGENT_WORKSPACE", str(Path.cwd() / "workspace"))
    )


def session_id():
    """会话名会被直接拼进路径，这里统一过滤非法字符，防止路径穿越。"""
    raw = str(os.environ.get("LITAGENT_SESSION", "default") or "default")
    name = SESSION_NAME_RE.sub("", raw)[:MAX_SESSION_NAME]
    if name in ("", ".", ".."):
        return "default"
    return name


def session_dir():
    path = workspace_root() / session_id()
    path.mkdir(parents=True, exist_ok=True)
    return path


def session_path(name):
    return workspace_root() / name


def read_session_meta(name):
    path = session_path(name) / META_NAME
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_session_meta(name, **fields):
    path = session_path(name)
    path.mkdir(parents=True, exist_ok=True)
    meta = read_session_meta(name)
    meta.update(fields)
    meta.setdefault("created_at", datetime.now().isoformat(timespec="seconds"))
    (path / META_NAME).write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return meta


def delete_session(name):
    """删除 workspace 下的一级会话目录；越界路径一律拒绝。"""
    root = workspace_root().resolve()
    target = (root / str(name or "")).resolve()
    if target == root or target.parent != root or not target.is_dir():
        return False
    shutil.rmtree(target)
    return True
