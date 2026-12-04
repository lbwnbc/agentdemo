"""每日免费额度：任务（survey/deep）与自由对话分开计数。

额度状态写入 workspace/users/<user>/quota.json：
{"date": "2026-12-02", "task_used": 0, "chat_used": 3}
使用自有 key 的请求不经过这里。
"""
from __future__ import annotations

import json
import threading
from datetime import date

from litagent.auth import default_quotas
from litagent.workspace import user_root

_lock = threading.Lock()
KINDS = ("task", "chat")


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


def limits_for(record):
    defaults = default_quotas()
    record = record or {}
    task = record.get("daily_task")
    chat = record.get("daily_chat")
    return {
        "task": int(task) if task is not None else defaults["task"],
        "chat": int(chat) if chat is not None else defaults["chat"],
    }


def remaining(user, record):
    limits = limits_for(record)
    data = _load(user)
    return {
        "task_used": data["task_used"],
        "chat_used": data["chat_used"],
        "task_limit": limits["task"],
        "chat_limit": limits["chat"],
        "task_remaining": max(0, limits["task"] - data["task_used"]),
        "chat_remaining": max(0, limits["chat"] - data["chat_used"]),
    }


def consume(user, kind, record=None):
    """原子扣减一次；额度不足返回 False。"""
    if kind not in KINDS:
        raise ValueError("未知额度类型：{}".format(kind))
    limits = limits_for(record)
    limit = limits[kind]
    with _lock:
        data = _load(user)
        field = "{}_used".format(kind)
        if int(data.get(field) or 0) >= limit:
            return False
        data[field] = int(data.get(field) or 0) + 1
        _save(user, data)
        return True


def refund(user, kind):
    """模型返回前失败时退还一次，避免用户白扣。"""
    if kind not in KINDS:
        raise ValueError("未知额度类型：{}".format(kind))
    with _lock:
        data = _load(user)
        field = "{}_used".format(kind)
        data[field] = max(0, int(data.get(field) or 0) - 1)
        _save(user, data)
