"""每日免费额度：任务（survey/deep 共用）与自由对话分开计数。

额度状态写入 workspace/users/<user>/quota.json：
{"date": "2026-12-25", "task_used": 0, "chat_used": 3}
仅未配置自有 Key、使用服务器 token 的请求经过这里。
"""
from __future__ import annotations

import json
import os
import threading
from datetime import date

from litagent.workspace import user_root

_lock = threading.Lock()
KINDS = ("task", "chat")
DEFAULT_TASK_LIMIT = 5
DEFAULT_CHAT_LIMIT = 20


def _path(user):
    root = user_root(user)
    root.mkdir(parents=True, exist_ok=True)
    return root / "quota.json"


def _today():
    return date.today().isoformat()


def _normalise(data):
    if not isinstance(data, dict) or data.get("date") != _today():
        return {"date": _today(), "task_used": 0, "chat_used": 0}
    return {
        "date": _today(),
        "task_used": int(data.get("task_used") or 0),
        "chat_used": int(data.get("chat_used") or 0),
    }


def _env_limit(name, default):
    try:
        value = int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default
    return max(0, value)


def limits():
    """每日免费上限：任务两个模式共用 5 次，对话 20 轮。"""
    return {
        "task": _env_limit("LITAGENT_DAILY_TASK_FREE", DEFAULT_TASK_LIMIT),
        "chat": _env_limit("LITAGENT_DAILY_CHAT_FREE", DEFAULT_CHAT_LIMIT),
    }


def _load(user):
    path = _path(user)
    if not path.exists():
        return _normalise({})
    try:
        return _normalise(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return _normalise({})


def _save(user, data):
    path = _path(user)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def remaining(user):
    limit = limits()
    data = _load(user)
    return {
        "date": data["date"],
        "task_used": data["task_used"],
        "chat_used": data["chat_used"],
        "task_limit": limit["task"],
        "chat_limit": limit["chat"],
        "task_remaining": max(0, limit["task"] - data["task_used"]),
        "chat_remaining": max(0, limit["chat"] - data["chat_used"]),
    }


def consume(user, kind):
    """原子扣减一次；额度不足返回 False。"""
    if kind not in KINDS:
        raise ValueError("未知额度类型：{}".format(kind))
    limit = limits()[kind]
    with _lock:
        data = _load(user)
        field = "{}_used".format(kind)
        if int(data.get(field) or 0) >= limit:
            return False
        data[field] = int(data.get(field) or 0) + 1
        _save(user, data)
        return True


def refund(user, kind):
    """模型未回复等未实际消耗场景退还一次。"""
    if kind not in KINDS:
        raise ValueError("未知额度类型：{}".format(kind))
    with _lock:
        data = _load(user)
        field = "{}_used".format(kind)
        data[field] = max(0, int(data.get(field) or 0) - 1)
        _save(user, data)
