"""配置加载：只保留运行参数（超时、重试、压缩阈值）。

模型凭据不再由服务器保存：Web 端每个请求必须自带 API Key / Base URL / 模型。
命令行（--eval 等）仍可用环境变量或 .env 提供凭据。
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv(path=PROJECT_ROOT / ".env"):
    """极简 .env 解析，不覆盖已存在的环境变量。"""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


@dataclass(frozen=True)
class Settings:
    api_key: str
    base_url: str = "https://api.ystool.top/v1"
    model: str = "deepseek-v4.1-flash-1017"
    temperature: float = 0.2
    timeout: float = 120.0
    max_retries: int = 3
    compact_threshold: int = 60000

    @property
    def chat_url(self):
        return "{}/chat/completions".format(self.base_url.rstrip("/"))


def env_settings():
    """环境变量 / .env 提供的兜底配置；没有密钥时 api_key 为空串。"""
    _load_dotenv()
    return Settings(
        api_key=os.environ.get("LLM_API_KEY", ""),
        base_url=os.environ.get("LLM_BASE_URL", Settings.base_url),
        model=os.environ.get("LLM_MODEL", Settings.model),
        temperature=float(os.environ.get("LLM_TEMPERATURE", Settings.temperature)),
        timeout=float(os.environ.get("LLM_TIMEOUT", Settings.timeout)),
        max_retries=int(os.environ.get("LLM_MAX_RETRIES", Settings.max_retries)),
        compact_threshold=int(
            os.environ.get("LITAGENT_COMPACT_THRESHOLD", Settings.compact_threshold)
        ),
    )


def load_settings():
    """命令行使用的配置：只从环境变量 / .env 读取，不涉及服务器共享配置。"""
    env = env_settings()
    if not env.api_key:
        raise RuntimeError("缺少 LLM_API_KEY（命令行运行需要，Web 端请在 ⚙ 里填写自己的 Key）")
    return env
