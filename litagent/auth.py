"""用户、密码与邀请码。

用户文件结构（LITAGENT_USERS_FILE，默认 config/users.json）：
{
  "users": [{"name": "alice", "password": "pbkdf2_sha256$...", "admin": false,
             "enabled": true, "sessions": ["<sha256>"], "created_at": "..."}],
  "invites": [{"code_hash": "<sha256>", "uses_left": 1, "note": "", "created_at": "..."}]
}

密码只保存 PBKDF2-HMAC-SHA256 摘要；邀请码只保存 SHA-256 摘要，
明文都只在生成时打印一次。登录成功后签发随机会话令牌，存在 Cookie 里，
服务端只保存该令牌的摘要。
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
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
PASSWORD_ITERATIONS = 160000
PASSWORD_MIN = 8
PASSWORD_MAX = 128
SESSION_LIMIT = 8
USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{1,31}$")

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


def hash_password(password):
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        str(password).encode("utf-8"),
        salt.encode("utf-8"),
        PASSWORD_ITERATIONS,
    )
    return "pbkdf2_sha256${}${}${}".format(
        PASSWORD_ITERATIONS, salt, digest.hex()
    )


def check_password(password, stored):
    parts = str(stored or "").split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        return False
    try:
        iterations = int(parts[1])
        salt = parts[2]
        expected = parts[3]
        digest = hashlib.pbkdf2_hmac(
            "sha256",
            str(password).encode("utf-8"),
            salt.encode("utf-8"),
            iterations,
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(expected, digest.hex())


def name_problem(name):
    name = str(name or "").strip()
    if not name:
        return "用户名不能为空"
    if not USERNAME_RE.match(name):
        return "用户名需 2-32 位，只能用字母、数字、下划线、短横线和点，且以字母或数字开头"
    return ""


def password_problem(password):
    password = str(password or "")
    if len(password) < PASSWORD_MIN:
        return "密码至少 {} 位".format(PASSWORD_MIN)
    if len(password) > PASSWORD_MAX:
        return "密码不能超过 {} 位".format(PASSWORD_MAX)
    return ""


def _load():
    path = users_file()
    if not path.exists():
        return {"users": [], "invites": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"users": [], "invites": []}
    if not isinstance(data, dict) or not isinstance(data.get("users"), list):
        return {"users": [], "invites": []}
    if not isinstance(data.get("invites"), list):
        data["invites"] = []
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
    wanted = str(name or "").strip().lower()
    if not wanted:
        return None
    for record in list_users():
        if str(record.get("name") or "").lower() == wanted:
            return record
    return None


def _new_user(name, password, admin=False):
    return {
        "name": name,
        "password": hash_password(password),
        "admin": bool(admin),
        "enabled": True,
        "sessions": [],
        "daily_task": default_quotas()["daily_task"],
        "daily_chat": default_quotas()["daily_chat"],
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }


def create_user(name, password=None, admin=False):
    """创建用户，返回 (record, 明文密码)；未给密码时自动生成。"""
    name = str(name or "").strip()
    problem = name_problem(name)
    if problem:
        raise ValueError(problem)
    password = str(password or "") or secrets.token_urlsafe(9)
    problem = password_problem(password)
    if problem:
        raise ValueError(problem)
    record = _new_user(name, password, admin=admin)
    with _lock:
        data = _load()
        if any(
            str(item.get("name") or "").lower() == name.lower()
            for item in data["users"]
        ):
            raise ValueError("用户名已被占用：{}".format(name))
        data["users"].append(record)
        _save(data)
    return record, password


def register(name, password, invite):
    """用邀请码自助注册；返回新用户记录。"""
    name = str(name or "").strip()
    problem = name_problem(name)
    if problem:
        raise ValueError(problem)
    password = str(password or "")
    problem = password_problem(password)
    if problem:
        raise ValueError(problem)
    code = str(invite or "").strip()
    if not code:
        raise ValueError("请填写邀请码")
    code_hash = hash_token(code)
    password_hash = hash_password(password)

    with _lock:
        data = _load()
        if any(
            str(item.get("name") or "").lower() == name.lower()
            for item in data["users"]
        ):
            raise ValueError("用户名已被占用，请换一个")
        matched = None
        for entry in data["invites"]:
            if int(entry.get("uses_left") or 0) <= 0:
                continue
            if hmac.compare_digest(str(entry.get("code_hash") or ""), code_hash):
                matched = entry
                break
        if matched is None:
            raise ValueError("邀请码无效或已用完")
        matched["uses_left"] = int(matched.get("uses_left") or 0) - 1
        record = _new_user(name, password)
        data["users"].append(record)
        _save(data)
    return record


INVITE_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")


def create_invite(uses=1, note="", code=None):
    """生成邀请码并返回明文；只保存摘要。

    code 为空时随机生成，也可以手动指定（4-64 位字母/数字/下划线/短横线）。
    """
    uses = max(1, int(uses or 1))
    code = str(code or "").strip()
    if code:
        if not INVITE_RE.match(code):
            raise ValueError("邀请码需 4-64 位，只能用字母、数字、下划线、短横线")
        code_hash = hash_token(code)
        with _lock:
            data = _load()
            if any(
                hmac.compare_digest(str(item.get("code_hash") or ""), code_hash)
                for item in data["invites"]
            ):
                raise ValueError("邀请码已存在，请换一个")
            data["invites"].append(
                {
                    "code_hash": code_hash,
                    "uses_left": uses,
                    "note": str(note or "")[:60],
                    "created_at": datetime.now().isoformat(timespec="seconds"),
                }
            )
            _save(data)
        return code

    code = "inv_" + secrets.token_urlsafe(12)
    entry = {
        "code_hash": hash_token(code),
        "uses_left": uses,
        "note": str(note or "")[:60],
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }
    with _lock:
        data = _load()
        data["invites"].append(entry)
        _save(data)
    return code


def list_invites():
    return [
        {
            "uses_left": int(item.get("uses_left") or 0),
            "note": item.get("note") or "",
            "created_at": item.get("created_at") or "",
        }
        for item in _load()["invites"]
    ]


def authenticate(name, password):
    """用户名 + 密码校验；成功返回用户记录。"""
    record = find_user(name)
    if not record or not record.get("enabled", True):
        return None
    if not check_password(password, record.get("password")):
        return None
    return record


def start_session(name):
    """登录成功后签发会话令牌；只保存摘要。"""
    record = find_user(name)
    if record is None:
        raise ValueError("用户不存在：{}".format(name))
    token = secrets.token_urlsafe(32)
    digest = hash_token(token)
    with _lock:
        data = _load()
        target = next(
            (
                item
                for item in data["users"]
                if str(item.get("name") or "").lower() == str(record["name"]).lower()
            ),
            None,
        )
        if target is None:
            raise ValueError("用户不存在：{}".format(name))
        sessions = target.setdefault("sessions", [])
        sessions.append(digest)
        del sessions[:-SESSION_LIMIT]
        _save(data)
    return token


def revoke_session(name, token):
    record = find_user(name)
    if record is None:
        return
    digest = hash_token(token)
    with _lock:
        data = _load()
        for item in data["users"]:
            if str(item.get("name") or "").lower() != str(record["name"]).lower():
                continue
            sessions = item.get("sessions") or []
            item["sessions"] = [
                value for value in sessions if not hmac.compare_digest(str(value), digest)
            ]
            _save(data)
            return


def revoke_sessions(name):
    record = find_user(name)
    if record is None:
        raise ValueError("用户不存在：{}".format(name))
    with _lock:
        data = _load()
        for item in data["users"]:
            if str(item.get("name") or "").lower() == str(record["name"]).lower():
                item["sessions"] = []
                _save(data)
                return


def set_password(name, password=None):
    """重置密码并让所有已有登录失效；返回明文密码。"""
    record = find_user(name)
    if record is None:
        raise ValueError("用户不存在：{}".format(name))
    password = str(password or "") or secrets.token_urlsafe(9)
    problem = password_problem(password)
    if problem:
        raise ValueError(problem)
    digest = hash_password(password)
    with _lock:
        data = _load()
        for item in data["users"]:
            if str(item.get("name") or "").lower() == str(record["name"]).lower():
                item["password"] = digest
                item["sessions"] = []
                _save(data)
                break
    return password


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
    record = find_user(name)
    if record is None:
        raise ValueError("用户不存在：{}".format(name))
    with _lock:
        data = _load()
        data["users"] = [
            item
            for item in data["users"]
            if str(item.get("name") or "").lower() != str(record["name"]).lower()
        ]
        _save(data)


def verify(name, token):
    """校验 Cookie 里的会话令牌；返回用户记录。"""
    record = find_user(name)
    if not record or not record.get("enabled", True):
        return None
    digest = hash_token(token)
    for value in record.get("sessions") or []:
        if hmac.compare_digest(str(value), digest):
            return record
    return None


def bootstrap():
    """初始化用户文件：无用户时建 admin；旧用户缺密码时补一个随机密码。"""
    data = _load()
    changed = False
    if not data["users"]:
        password = secrets.token_urlsafe(9)
        data["users"].append(_new_user("admin", password, admin=True))
        changed = True
        print("[auth] 已创建管理员 admin，初始密码：{}".format(password))
        print("[auth] 用户文件：{}".format(users_file()))
    else:
        for record in data["users"]:
            if not record.get("password"):
                password = secrets.token_urlsafe(9)
                record["password"] = hash_password(password)
                record["sessions"] = []
                changed = True
                print(
                    "[auth] 用户 {} 还没有密码，已生成随机密码：{}".format(
                        record.get("name"), password
                    )
                )
    if changed:
        _save(data)
    return None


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

    add = sub.add_parser("add", help="新增用户（不给密码则随机生成并打印）")
    add.add_argument("name")
    add.add_argument("--password", default=None)
    add.add_argument("--admin", action="store_true")

    passwd = sub.add_parser("passwd", help="设置或重置用户密码")
    passwd.add_argument("name")
    passwd.add_argument("--password", default=None)

    invite = sub.add_parser("invite", help="生成邀请码（明文只显示一次）")
    invite.add_argument("--uses", type=int, default=1)
    invite.add_argument("--note", default="")
    invite.add_argument("--code", default=None, help="手动指定邀请码；不填则随机生成")

    sub.add_parser("invites", help="列出邀请码使用状态")

    logout = sub.add_parser("logout", help="让该用户所有登录失效")
    logout.add_argument("name")

    quota = sub.add_parser("quota", help="调整每日额度/启停（额度已不生效）")
    quota.add_argument("name")
    quota.add_argument("--task", type=int, default=None)
    quota.add_argument("--chat", type=int, default=None)
    quota.add_argument("--enable", choices=("on", "off"), default=None)

    remove = sub.add_parser("remove", help="删除用户")
    remove.add_argument("name")

    sub.add_parser("list", help="列出用户")

    args = parser.parse_args()
    if args.command == "add":
        record, password = create_user(
            args.name, password=args.password, admin=args.admin
        )
        print("用户 {} 已创建".format(record["name"]))
        print("密码（只显示一次）：{}".format(password))
    elif args.command == "passwd":
        print("密码（只显示一次）：{}".format(set_password(args.name, args.password)))
    elif args.command == "invite":
        try:
            code = create_invite(args.uses, args.note, args.code)
        except ValueError as exc:
            raise SystemExit(str(exc))
        print("邀请码（只显示一次）：{}".format(code))
    elif args.command == "invites":
        for item in list_invites():
            print(
                "剩余 {uses_left} 次 | {created_at} | {note}".format(**item)
            )
    elif args.command == "logout":
        revoke_sessions(args.name)
        print("已让 {} 的所有登录失效".format(args.name))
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
                "{}\tadmin={}\tenabled={}\tsessions={}".format(
                    item.get("name"),
                    bool(item.get("admin")),
                    bool(item.get("enabled", True)),
                    len(item.get("sessions") or []),
                )
            )


if __name__ == "__main__":
    _main()
