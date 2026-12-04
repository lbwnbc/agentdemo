"""请求与任务级的用户/会话/运行上下文。

Web 服务每个连接线程、每个后台任务线程各自绑定一套上下文，
不再使用进程级环境变量，避免并发时串用户、串会话。
"""
from __future__ import annotations

import re
from contextlib import contextmanager
from contextvars import ContextVar

NAME_RE = re.compile(r"[^A-Za-z0-9_.-]")
MAX_NAME = 64

_user = ContextVar("litagent_user", default=None)
_session = ContextVar("litagent_session", default=None)
_run = ContextVar("litagent_run", default=None)


def safe_name(value, default=""):
    """用户名/会话名会被拼进路径，统一过滤非法字符。"""
    name = NAME_RE.sub("", str(value or "").strip())[:MAX_NAME]
    if not name or name in (".", ".."):
        return default
    return name


def current_user():
    return _user.get()


def current_session():
    return _session.get()


def current_run():
    return _run.get()


@contextmanager
def bind(user=None, session=None, run=None):
    """在 with 块内绑定上下文，退出时自动还原。"""
    tokens = []
    if user is not None:
        tokens.append((_user, _user.set(safe_name(user))))
    if session is not None:
        tokens.append((_session, _session.set(safe_name(session, "default"))))
    if run is not None:
        tokens.append((_run, _run.set(safe_name(run))))
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)
