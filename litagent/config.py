"""配置加载：Web 界面保存的多套模型配置，选中哪套就用哪套。

优先级：界面选中并保存的配置 > 环境变量 > .env > 默认值。
配置文件默认 `.litagent_settings.json`，可用 LITAGENT_SETTINGS_FILE 改位置。
"""
from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PROFILE_FIELDS = ("name", "base_url", "model", "api_key", "temperature")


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


def settings_file():
    """Web 界面写入的模型配置；可用 LITAGENT_SETTINGS_FILE 改位置。"""
    return Path(
        os.environ.get(
            "LITAGENT_SETTINGS_FILE", str(PROJECT_ROOT / ".litagent_settings.json")
        )
    )


def _normalize_profile(item):
    """把配置文件里的一条记录补成完整 profile；缺模型名视为无效。"""
    model = str(item.get("model") or "").strip()
    if not model:
        return None
    try:
        temperature = float(item.get("temperature") or Settings.temperature)
    except (TypeError, ValueError):
        temperature = Settings.temperature
    return {
        "id": str(item.get("id") or "").strip() or "p_" + uuid.uuid4().hex[:8],
        "name": str(item.get("name") or "").strip() or model,
        "base_url": str(item.get("base_url") or "").strip() or Settings.base_url,
        "model": model,
        "api_key": str(item.get("api_key") or "").strip(),
        "temperature": temperature,
    }


def load_config():
    """返回 {"active": id, "profiles": [...]}；兼容旧的扁平单配置格式。"""
    path = settings_file()
    payload = {}
    if path.exists():
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            payload = {}
    if not isinstance(payload, dict):
        payload = {}

    if isinstance(payload.get("profiles"), list):
        profiles = [_normalize_profile(item) for item in payload["profiles"]]
        profiles = [item for item in profiles if item]
        active = str(payload.get("active") or "").strip()
        if active not in [item["id"] for item in profiles]:
            active = profiles[0]["id"] if profiles else ""
        return {"active": active, "profiles": profiles}

    # 旧格式：{api_key, base_url, model, temperature} → 迁移成一套“原有配置”。
    legacy = {
        key: payload.get(key)
        for key in ("api_key", "base_url", "model", "temperature")
        if payload.get(key) not in (None, "")
    }
    if legacy:
        profile = _normalize_profile(
            {
                "id": "p_legacy",
                "name": legacy.get("model") or "原有配置",
                "base_url": legacy.get("base_url"),
                "model": legacy.get("model") or Settings.model,
                "api_key": legacy.get("api_key"),
                "temperature": legacy.get("temperature"),
            }
        )
        return {"active": profile["id"], "profiles": [profile]}
    return {"active": "", "profiles": []}


def save_config(config):
    path = settings_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "active": config.get("active") or "",
        "profiles": [
            {
                "id": profile.get("id"),
                "name": profile.get("name"),
                "base_url": profile.get("base_url"),
                "model": profile.get("model"),
                "api_key": profile.get("api_key"),
                "temperature": profile.get("temperature"),
            }
            for profile in config.get("profiles") or []
        ],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def active_profile():
    config = load_config()
    for profile in config["profiles"]:
        if profile["id"] == config["active"]:
            return profile
    return None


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
    """按「选中配置 > 环境变量」的顺序组装运行参数。"""
    _load_dotenv()
    env = env_settings()
    profile = active_profile()
    api_key = (profile or {}).get("api_key") or env.api_key
    if not api_key:
        raise RuntimeError("缺少 LLM_API_KEY，请在界面右上角 ⚙ 里新增模型配置")
    return Settings(
        api_key=api_key,
        base_url=(profile or {}).get("base_url") or env.base_url,
        model=(profile or {}).get("model") or env.model,
        temperature=float((profile or {}).get("temperature") or env.temperature),
        timeout=env.timeout,
        max_retries=env.max_retries,
        compact_threshold=env.compact_threshold,
    )
