"""工作区与会话目录。

默认布局：
- 命令行（无用户上下文）：workspace/<session>/
- Web 多用户：workspace/users/<user>/<session>/
- 每次工作流运行：<session>/runs/<run_id>/
可用 LITAGENT_WORKSPACE 覆盖根目录，LITAGENT_SESSION 作为无上下文时的会话名。
"""
from __future__ import annotations

import json
import os
import re
import shutil
from datetime import datetime
from pathlib import Path

from litagent.context import current_session, current_user, safe_name

META_NAME = "session.json"
RUN_RE = re.compile(r"^[A-Za-z0-9_-]{4,40}$")


def workspace_base():
    """所有用户共享的根目录。"""
    return Path(
        os.environ.get("LITAGENT_WORKSPACE", str(Path.cwd() / "workspace"))
    )


def user_root(user=None):
    """指定用户的根目录；不传时使用当前上下文，CLI 无用户则退回根目录。"""
    name = safe_name(user) if user is not None else current_user()
    if not name:
        return workspace_base()
    return workspace_base() / "users" / name


def workspace_root():
    return user_root()


def session_id():
    """会话名会被直接拼进路径，这里统一过滤非法字符，防止路径穿越。"""
    raw = current_session() or os.environ.get("LITAGENT_SESSION", "default") or "default"
    return safe_name(raw, "default")


def session_dir():
    path = workspace_root() / session_id()
    path.mkdir(parents=True, exist_ok=True)
    return path


def session_path(name):
    return workspace_root() / safe_name(name, "default")


def runs_root():
    path = session_dir() / "runs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def run_dir(run_id):
    """一次工作流的独立目录；无 run 上下文时由调用方显式传入。"""
    name = safe_name(run_id)
    if not RUN_RE.match(name):
        raise ValueError("run_id 不合法")
    path = runs_root() / name
    path.mkdir(parents=True, exist_ok=True)
    return path


def safe_run_id(run_id):
    name = safe_name(run_id)
    return name if RUN_RE.match(name) else ""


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
    """删除当前用户工作区下的一级会话目录；越界路径一律拒绝。"""
    root = workspace_root().resolve()
    target = (root / safe_name(name, "default")).resolve()
    if target == root or target.parent != root or not target.is_dir():
        return False
    shutil.rmtree(target)
    return True
