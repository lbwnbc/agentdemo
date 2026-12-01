"""网络访问基础设施：代理探测、限速、磁盘缓存、带重试的 JSON 请求。

文献检索工具（第 5 步）统一走这里，避免每个工具各写一套重试和缓存。
arXiv 在国内直连容易超时：默认探测本机 Clash 的混合端口（7897/7890/7898/1080），
也可以用 LITAGENT_PROXY 显式指定（设为 off 强制直连）。
"""
from __future__ import annotations

import hashlib
import json
import os
import socket
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import requests

CLASH_PORTS = (7897, 7890, 7898, 1080)
PROXY_ENV_KEYS = (
    "HTTPS_PROXY",
    "https_proxy",
    "HTTP_PROXY",
    "http_proxy",
    "ALL_PROXY",
    "all_proxy",
)
PROBE_TTL = 30.0
_probe_state = {"checked_at": 0.0, "proxy": None}
_probe_lock = threading.Lock()
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")


def _port_open(port, host="127.0.0.1", timeout=0.25):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _normalize(raw):
    raw = str(raw or "").strip()
    if not raw:
        return None
    return raw if "://" in raw else "http://" + raw


def detect_proxy():
    """返回代理 URL（如 http://127.0.0.1:7897），None 表示直连。

    优先级：LITAGENT_PROXY > 标准代理环境变量 > 本机 Clash 端口探测。
    LITAGENT_PROXY=off/none/0/false 时强制直连。
    """
    raw = os.environ.get("LITAGENT_PROXY", "").strip()
    if raw.lower() in ("off", "none", "0", "false"):
        return None
    if raw:
        return _normalize(raw)
    for key in PROXY_ENV_KEYS:
        value = os.environ.get(key)
        if value:
            return _normalize(value)

    now = time.monotonic()
    with _probe_lock:
        if now - _probe_state["checked_at"] < PROBE_TTL:
            return _probe_state["proxy"]
        proxy = None
        for port in CLASH_PORTS:
            if _port_open(port):
                proxy = "http://127.0.0.1:{}".format(port)
                break
        _probe_state["checked_at"] = now
        _probe_state["proxy"] = proxy
        return proxy


def proxy_map(url=""):
    """requests 的 proxies 参数；本机地址不走代理。"""
    host = urlsplit(url).hostname if url else None
    if host in LOCAL_HOSTS:
        return None
    proxy = detect_proxy()
    if not proxy:
        return None
    return {"http": proxy, "https": proxy}


class HttpError(Exception):
    """请求失败：网络异常、重试耗尽或非 2xx 响应。

    retryable=False 表示重试也无用（如 4xx 或响应格式错误），调用方应换策略而不是重试。
    """

    def __init__(self, message, retryable=True):
        super().__init__(message)
        self.retryable = retryable


class RateLimiter:
    """按最小间隔串行放行请求；多线程下同样生效。"""

    def __init__(self, min_interval):
        self.min_interval = min_interval
        self._lock = threading.Lock()
        self._last_at = 0.0

    def wait(self):
        with self._lock:
            now = time.monotonic()
            delay = self._last_at + self.min_interval - now
            if delay > 0:
                time.sleep(delay)
                now = time.monotonic()
            self._last_at = now


class DiskCache:
    """以 URL 为键的 JSON 磁盘缓存；ttl 为 0 表示不过期。"""

    def __init__(self, root, ttl=0):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.ttl = ttl

    def _path(self, key):
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self.root / "{}.json".format(digest)

    def get(self, key):
        path = self._path(key)
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if self.ttl and time.time() - payload.get("created_at", 0) > self.ttl:
            return None
        return payload.get("value")

    def set(self, key, value):
        payload = {"created_at": time.time(), "value": value}
        self._path(key).write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )


class HttpClient:
    def __init__(
        self,
        cache=None,
        limiter=None,
        timeout=30.0,
        retries=2,
        backoff=1.0,
        session=None,
    ):
        self.cache = cache
        self.limiter = limiter
        self.timeout = timeout
        self.retries = retries
        self.backoff = backoff
        self.session = session or requests.Session()

    def get_json(self, url, params=None, headers=None):
        return self._get(url, params, headers, as_json=True)

    def get_text(self, url, params=None, headers=None):
        return self._get(url, params, headers, as_json=False)

    def _get(self, url, params, headers, as_json):
        key = "{}?{}".format(url, json.dumps(params or {}, sort_keys=True))
        if self.cache is not None:
            cached = self.cache.get(key)
            if cached is not None:
                return cached

        last_error = None
        for attempt in range(self.retries + 1):
            if self.limiter is not None:
                self.limiter.wait()
            try:
                response = self.session.get(
                    url,
                    params=params,
                    headers=headers,
                    timeout=self.timeout,
                    proxies=proxy_map(url),
                )
            except requests.RequestException as exc:
                last_error = exc
            else:
                if response.status_code == 200:
                    if as_json:
                        try:
                            value = response.json()
                        except ValueError:
                            raise HttpError(
                                "响应不是合法 JSON: {}".format(url), retryable=False
                            )
                    else:
                        value = response.text
                    if self.cache is not None:
                        self.cache.set(key, value)
                    return value
                if response.status_code == 429 or response.status_code >= 500:
                    last_error = HttpError("HTTP {}".format(response.status_code))
                else:
                    raise HttpError(
                        "HTTP {}: {}".format(response.status_code, response.text[:200]),
                        retryable=False,
                    )
            if attempt < self.retries:
                time.sleep(self.backoff * (2 ** attempt))

        raise HttpError("请求失败 {}: {}".format(url, last_error))
