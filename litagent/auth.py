"""用户与登录：管理员维护令牌，浏览器用 Cookie 维持身份。

用户文件结构（LITAGENT_USERS_FILE，默认 config/users.json）：
{"users": [{"name": "alice", "token_hash": "...", "daily_task": 3,
            "daily_chat": 5, "admin": false, "enabled": true}]}

令牌只保存 SHA-256 摘要；首次创建用户时打印一次明文，之后无法找回。
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from datetime import datetime
from http.cookies import SimpleCookie
from pathlib import Path

from litagent.config import PROJECT_ROOT
from litagent.context import safe_name

COOKIE_NAME = "litagent_auth"
COOKIE_MAX_AGE = 30 * 24 * 3600
DEFAULT_TASK_FREE = 3
DEFAULT_CHAT_FREE = 5

_lock = threading.Lock()
_login_attempts = {}
LOGIN_WINDOW = 300.0
LOGIN_LIMIT = 10


def users_file():
    path = Path(
        os.environ.get(
            "LITAGENT_USERS_FILE", str(PROJECT_ROOT / "config" / "users.json")
        )
    )
    return path


def default_quotas():
    return {
        "daily_task": int(os.environ.get("LITAGENT_DAILY_TASK_FREE", DEFAULT_TASK_FREE)),
        "daily_chat": int(os.environ.get("LITAGENT_DAILY_CHAT_FREE", DEFAULT_CHAT_FREE)),
    }


def hash_token(token):
    return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()


def _load():
    path = users_file()
    if not path.exists():
        return {"users": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"users": []}
    if not isinstance(data, dict) or not isinstance(data.get("users"), list):
        return {"users": []}
    return data


def _save(data):
    path = users_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(path.parent, 0o700)
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(path)


def list_users():
    return list(_load()["users"])


def find_user(name):
    name = safe_name(name)
    for record in list_users():
        if record.get("name") == name:
            return record
    return None


def create_user(name, daily_task=None, daily_chat=None, admin=False):
    """创建用户并返回一次性明文令牌。"""
    name = safe_name(name)
    if not name:
        raise ValueError("用户名不合法")
    token = secrets.token_urlsafe(24)
    quotas = default_quotas()
    record = {
        "name": name,
        "token_hash": hash_token(token),
        "daily_task": int(daily_task if daily_task is not None else quotas["daily_task"]),
        "daily_chat": int(daily_chat if daily_chat is not None else quotas["daily_chat"]),
        "admin": bool(admin),
        "enabled": True,
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }
    with _lock:
        data = _load()
        users = [item for item in data["users"] if item.get("name") != name]
        users.append(record)
        data["users"] = users
        _save(data)
    return token


def rotate_token(name):
    name = safe_name(name)
    token = secrets.token_urlsafe(24)
    with _lock:
        data = _load()
        target = next((item for item in data["users"] if item.get("name") == name), None)
        if target is None:
            raise ValueError("用户不存在：{}".format(name))
        target["token_hash"] = hash_token(token)
        _save(data)
    return token


def update_quota(name, daily_task=None, daily_chat=None, enabled=None):
    with _lock:
        data = _load()
        target = next(
            (item for item in data["users"] if item.get("name") == safe_name(name)),
            None,
        )
        if target is None:
            raise ValueError("用户不存在：{}".format(name))
        if daily_task is not None:
            target["daily_task"] = int(daily_task)
        if daily_chat is not None:
            target["daily_chat"] = int(daily_chat)
        if enabled is not None:
            target["enabled"] = bool(enabled)
        _save(data)
        return target


def remove_user(name):
    with _lock:
        data = _load()
        before = len(data["users"])
        data["users"] = [
            item for item in data["users"] if item.get("name") != safe_name(name)
        ]
        if len(data["users"]) == before:
            raise ValueError("用户不存在：{}".format(name))
        _save(data)


def verify(name, token):
    record = find_user(name)
    if not record or not record.get("enabled", True):
        return None
    expected = str(record.get("token_hash") or "")
    actual = hash_token(token)
    if expected and hmac.compare_digest(expected, actual):
        return record
    return None


def bootstrap():
    """用户文件不存在或没有任何用户时创建管理员并打印一次令牌。"""
    if users_file().exists() and list_users():
        return None
    token = create_user("admin", admin=True)
    print("[auth] 已创建管理员 admin，一次性访问令牌：{}".format(token))
    print("[auth] 用户文件：{}".format(users_file()))
    return "admin", token


def cookie_value(name, token):
    return "{}:{}".format(safe_name(name), token)


def parse_cookie(header):
    if not header:
        return None, None
    cookie = SimpleCookie()
    try:
        cookie.load(header)
    except Exception:
        return None, None
    morsel = cookie.get(COOKIE_NAME)
    if morsel is None:
        return None, None
    value = str(morsel.value or "")
    if ":" not in value:
        return None, None
    name, _, token = value.partition(":")
    return safe_name(name), token


def auth_cookie(name, token, secure=False):
    parts = [
        "{}={}".format(COOKIE_NAME, cookie_value(name, token)),
        "Path=/",
        "HttpOnly",
        "SameSite=Lax",
        "Max-Age={}".format(COOKIE_MAX_AGE),
    ]
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


def clear_cookie():
    return "{}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0".format(COOKIE_NAME)


def login_rate_limited(ip):
    now = time.time()
    bucket = _login_attempts.setdefault(ip or "-", [])
    bucket[:] = [stamp for stamp in bucket if now - stamp < LOGIN_WINDOW]
    if len(bucket) >= LOGIN_LIMIT:
        return True
    bucket.append(now)
    return False


def _main():
    parser = argparse.ArgumentParser(description="LitAgent 用户管理")
    sub = parser.add_subparsers(dest="command", required=True)

    add = sub.add_parser("add", help="新增用户并打印一次性令牌")
    add.add_argument("name")
    add.add_argument("--task", type=int, default=None)
    add.add_argument("--chat", type=int, default=None)
    add.add_argument("--admin", action="store_true")

    rotate = sub.add_parser("rotate", help="重置用户令牌")
    rotate.add_argument("name")

    quota = sub.add_parser("quota", help="调整每日额度")
    quota.add_argument("name")
    quota.add_argument("--task", type=int, default=None)
    quota.add_argument("--chat", type=int, default=None)
    quota.add_argument("--enable", choices=("on", "off"), default=None)

    remove = sub.add_parser("remove", help="删除用户")
    remove.add_argument("name")

    sub.add_parser("list", help="列出用户")

    args = parser.parse_args()
    if args.command == "add":
        token = create_user(
            args.name, daily_task=args.task, daily_chat=args.chat, admin=args.admin
        )
        print("用户 {} 已创建".format(args.name))
        print("访问令牌（只显示一次）：{}".format(token))
    elif args.command == "rotate":
        print("新令牌（只显示一次）：{}".format(rotate_token(args.name)))
    elif args.command == "quota":
        enabled = None if args.enable is None else args.enable == "on"
        record = update_quota(
            args.name, daily_task=args.task, daily_chat=args.chat, enabled=enabled
        )
        print(json.dumps(record, ensure_ascii=False, indent=2))
    elif args.command == "remove":
        remove_user(args.name)
        print("用户 {} 已删除".format(args.name))
    else:
        for item in list_users():
            print(
                "{}\tadmin={}\tenabled={}\t任务={}\t对话={}".format(
                    item.get("name"),
                    bool(item.get("admin")),
                    bool(item.get("enabled", True)),
                    item.get("daily_task"),
                    item.get("daily_chat"),
                )
            )


if __name__ == "__main__":
    _main()
