"""本地 Web 交互界面：零依赖 HTTP 服务 + SSE 实时事件流。

浏览器端完成三件事：
- 填写研究主题与会话，启动 Plan → Collect → Synthesize 工作流；
- 四个阶段卡片与日志面板实时接收 on_event / on_phase 回调；
- 结束后在同一页面查看报告、大纲、证据库与计划，并下载产物。

不引入 FastAPI/Flask：ThreadingHTTPServer 负责路由，SSE 负责推送，
单任务串行执行，避免多个请求同时改环境变量与工作区产物。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from litagent.config import (
    PROJECT_ROOT,
    _load_dotenv,
    env_settings,
    load_config,
    load_settings,
    save_config,
    settings_file,
)
from litagent.llm.openai_compat import OpenAICompatClient
from litagent.naming import survey_title, topic_label
from litagent.run_spec import PRESETS, resolve
from litagent.survey import read_index
from litagent.tools import build_default_registry
from litagent.types import AgentEvent
from litagent.workflow import WorkflowCancelled, WorkflowError, run_workflow
from litagent.workspace import (
    delete_session,
    read_session_meta,
    session_path,
    workspace_root,
    write_session_meta,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"
PHASES = ("plan", "collect", "outline", "report")


def _mask_key(key):
    """密钥只回传首尾 4 位，避免页面拿到明文。"""
    key = str(key or "")
    if not key:
        return ""
    return key[:4] + "…" + key[-4:] if len(key) > 8 else "已配置"
SURVEY_PHASES = ("plan", "collect")
MODE_PHASES = {"deep": PHASES, "survey": SURVEY_PHASES}
ARTIFACTS = {
    "plan": ("plan.json", "application/json"),
    "evidence": ("evidence.jsonl", "application/x-ndjson"),
    "outline": ("outline.md", "text/markdown"),
    "report": ("report.md", "text/markdown"),
}
SESSION_RE = re.compile(r"[^A-Za-z0-9_.-]")
SURVEY_ID_RE = re.compile(r"^sv_[A-Za-z0-9_]+$")


def safe_session(value):
    """会话名只允许字母数字与 _.-，防止跨目录写文件。"""
    name = SESSION_RE.sub("", str(value or "").strip())[:64]
    if not name or name in (".", ".."):
        return "default"
    return name


def workflow_paths(session):
    return workspace_root() / session / "workflow"


def _read_json(path):
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return None


def _read_jsonl(path):
    records = []
    if not path.exists():
        return records
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _read_text(path):
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8")


def _clip(text, limit):
    text = " ".join(str(text or "").split())
    return text[:limit] + ("…" if len(text) > limit else "")


def read_artifacts(session):
    """读取会话已落盘的工作流产物，用于页面直接预览历史结果。"""
    base = workflow_paths(session)
    plan = _read_json(base / "plan.json")
    evidence = _read_jsonl(base / "evidence.jsonl")
    outline = _read_text(base / "outline.md")
    report = _read_text(base / "report.md")
    if not any((plan, evidence, outline, report)):
        return None
    paths = {}
    for key, (filename, _) in ARTIFACTS.items():
        path = base / filename
        paths[key] = str(path) if path.exists() else ""
    usage = _read_json(base / "usage.json") or {}
    return {
        "topic": usage.get("topic", ""),
        "session": session,
        "plan": plan,
        "evidence": evidence,
        "outline": outline,
        "report": report,
        "issues": [],
        "usage": usage,
        "stages": [],
        "paths": paths,
        "stats": {
            "tokens": usage.get("total_tokens", 0),
            "steps": usage.get("steps", 0),
            "evidence": len(evidence),
            "issues": 0,
        },
        "source": "disk",
    }


def _session_has_artifacts(path):
    base = path / "workflow"
    return (
        (base / "plan.json").exists()
        or (base / "evidence.jsonl").exists()
        or (base / "report.md").exists()
        or (path / "surveys").exists()
        or (path / "session.jsonl").exists()
    )


def list_sessions():
    root = workspace_root()
    items = []
    if not root.exists():
        return items
    now = time.time()
    for path in root.iterdir():
        if not path.is_dir():
            continue
        meta = read_session_meta(path.name)
        temporary = bool(meta.get("temporary"))
        has_artifacts = _session_has_artifacts(path)
        if temporary and not has_artifacts:
            # 新建后一直没发言的临时会话：超过 2 小时自动清理。
            try:
                age = now - path.stat().st_mtime
            except OSError:
                age = 0
            if age > 7200:
                delete_session(path.name)
                continue
        if not has_artifacts and not temporary:
            continue
        base = path / "workflow"
        report = base / "report.md"
        evidence = base / "evidence.jsonl"
        count = 0
        if evidence.exists():
            count = sum(
                1 for line in evidence.read_text(encoding="utf-8").splitlines() if line.strip()
            )
        surveys = [
            item for item in read_index(path / "surveys").get("surveys") or []
            if item.get("survey_id")
        ]
        items.append(
            {
                "name": path.name,
                "title": meta.get("title") or path.name,
                "temporary": temporary,
                "plan": (base / "plan.json").exists(),
                "outline": (base / "outline.md").exists(),
                "report": report.exists(),
                "evidence": count,
                "surveys": len(surveys),
                "survey_papers": sum(
                    int(item.get("count") or 0) for item in surveys
                ),
                "mtime": report.stat().st_mtime if report.exists() else path.stat().st_mtime,
            }
        )
    items.sort(key=lambda item: item["mtime"], reverse=True)
    return items


def surveys_paths(session):
    return workspace_root() / session / "surveys"


def _read_jsonl_any(path):
    records = []
    if not path.exists():
        return records
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def list_surveys(session):
    """列出会话下的仅搜集清单（第 14 步）：读 surveys/index.json。"""
    index = read_index(surveys_paths(session))
    items = []
    for entry in index.get("surveys") or []:
        survey_id = entry.get("survey_id")
        if not survey_id or not SURVEY_ID_RE.match(str(survey_id)):
            continue
        target_min = entry.get("target_min")
        target_max = entry.get("target_max")
        if not target_min:
            # 旧清单没有写入档位下限，按 mode/level 从预设补齐。
            preset = PRESETS.get((entry.get("mode"), entry.get("level")))
            if preset:
                target_min, target_max = preset[0], preset[1]
        items.append(
            {
                "survey_id": survey_id,
                "topic": entry.get("topic") or "",
                "title": entry.get("title") or survey_title(entry.get("topic") or ""),
                "mode": entry.get("mode") or "survey",
                "level": entry.get("level") or "",
                "count": entry.get("count") or 0,
                "status": entry.get("status") or "",
                "stopped": bool(entry.get("stopped")),
                "shortfall": entry.get("shortfall") or 0,
                "target_min": int(target_min or 0),
                "target_max": int(target_max or 0),
                "max_level": entry.get("max_level") or "",
                "created_at": entry.get("created_at") or "",
            }
        )
    items.sort(key=lambda item: item["created_at"], reverse=True)
    return items


def read_survey(session, survey_id):
    """读取单份清单的注册信息与论文列表。"""
    survey_id = str(survey_id or "").strip()
    if not SURVEY_ID_RE.match(survey_id):
        raise ValueError("清单 id 不合法")
    entry = None
    for item in list_surveys(session):
        if item["survey_id"] == survey_id:
            entry = item
            break
    if entry is None:
        raise ValueError("清单不存在：{}".format(survey_id))
    papers = _read_jsonl_any(surveys_paths(session) / survey_id / "papers.jsonl")
    return entry, papers


def delete_survey(session, survey_id):
    """删除单份清单：先摘掉索引，再删目录；只允许当前会话下的合法 id。"""
    survey_id = str(survey_id or "").strip()
    if not SURVEY_ID_RE.match(survey_id):
        raise ValueError("清单 id 不合法")
    root = surveys_paths(session)
    index = read_index(root)
    items = index.get("surveys") or []
    remaining = [item for item in items if item.get("survey_id") != survey_id]
    if len(remaining) == len(items):
        raise ValueError("清单不存在：{}".format(survey_id))
    index["surveys"] = remaining
    (root / "index.json").write_text(
        json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    target = (root / survey_id).resolve()
    if target.parent == root.resolve() and target.is_dir():
        shutil.rmtree(target, ignore_errors=True)
    return {"survey_id": survey_id}


def _describe_event(event, tool_names):
    """把 Event 转成前端可渲染的小体积 JSON，避免把完整消息塞进 SSE。"""
    kind = event.type
    data = event.data or {}

    if kind == AgentEvent.AGENT_START:
        return {"kind": "agent_start", "messages": len(data.get("messages") or [])}

    if kind == AgentEvent.TURN_START:
        return {"kind": "turn", "step": data.get("step", 0)}

    if kind == AgentEvent.MESSAGE:
        message = data.get("message") or {}
        calls = [
            (call.get("function") or {}).get("name", "")
            for call in message.get("tool_calls") or []
        ]
        return {
            "kind": "message",
            "content": _clip(message.get("content"), 420),
            "tool_calls": calls,
            "usage": data.get("usage") or {},
        }

    if kind == AgentEvent.COMPACTED:
        return {
            "kind": "compacted",
            "before": data.get("before", 0),
            "after": data.get("after", 0),
        }

    if kind == AgentEvent.TOOL_START:
        call = data.get("call")
        tool_names[call.id] = call.name
        return {
            "kind": "tool_start",
            "tool": call.name,
            "arguments": _clip(call.arguments, 260),
        }

    if kind == AgentEvent.TOOL_END:
        result = data.get("result")
        return {
            "kind": "tool_end",
            "tool": tool_names.get(result.tool_call_id, "tool"),
            "error": bool(result.is_error),
            "content": _clip(result.content, 360),
        }

    if kind == AgentEvent.AGENT_END:
        return {
            "kind": "agent_end",
            "stop_reason": data.get("stop_reason", ""),
            "steps": data.get("steps", 0),
            "usage": data.get("usage") or {},
        }

    return {"kind": "unknown", "type": str(kind)}


class Job:
    """一次工作流执行：缓存全部事件，供迟到的浏览器从 0 回放。"""

    def __init__(self, topic, session, resume, spec):
        self.id = uuid.uuid4().hex[:10]
        self.topic = topic
        self.session = session
        self.resume = resume
        self.spec = spec
        self.events = []
        self.stages = {
            name: "pending" for name in MODE_PHASES.get(spec.mode, PHASES)
        }
        self.result = None
        self.error = None
        self.done = False
        self.stopped = False
        self.created = time.time()
        self._cancel = threading.Event()
        self._cond = threading.Condition()

    def request_stop(self):
        """请求停止：由工作流在阶段/轮次边界检查。"""
        self.stopped = True
        self._cancel.set()

    def should_stop(self):
        return self._cancel.is_set()

    def push(self, payload):
        with self._cond:
            payload["seq"] = len(self.events)
            self.events.append(payload)
            if payload.get("kind") == "phase":
                self.stages[payload["phase"]] = payload["status"]
            if payload.get("kind") == "finished":
                self.done = True
            self._cond.notify_all()

    def count(self):
        with self._cond:
            return len(self.events)

    def wait_events(self, index, timeout=10.0):
        with self._cond:
            if index >= len(self.events) and not self.done:
                self._cond.wait(timeout)
            return list(self.events[index:]), self.done

    def snapshot(self):
        return {
            "id": self.id,
            "topic": self.topic,
            "session": self.session,
            "resume": self.resume,
            "mode": self.spec.mode,
            "level": self.spec.level,
            "target_min": self.spec.target_min,
            "survey_ids": list(self.spec.survey_ids),
            "stages": dict(self.stages),
            "done": self.done,
            "stopping": self.stopped,
            "error": self.error,
        }


class JobManager:
    """单任务管理器：同一时间只跑一个工作流。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._jobs = {}
        self._current = None

    def get(self, job_id):
        if not job_id:
            return None
        return self._jobs.get(job_id)

    def current(self):
        return self._current

    def start(self, topic, session, resume, spec):
        with self._lock:
            if self._current is not None and not self._current.done:
                raise RuntimeError("已有调研任务在运行，请等待完成")
            job = Job(topic, session, resume, spec)
            self._jobs[job.id] = job
            self._current = job
            thread = threading.Thread(target=self._run, args=(job,), daemon=True)
            thread.start()
            return job

    def _run(self, job):
        previous_session = os.environ.get("LITAGENT_SESSION")
        os.environ["LITAGENT_SESSION"] = job.session
        tool_names = {}
        current_phase = {"name": "plan"}
        active_phase = {"name": None}

        def on_event(event):
            payload = _describe_event(event, tool_names)
            payload["phase"] = current_phase["name"]
            job.push(payload)

        def on_phase(name, status, info):
            if status == "start":
                current_phase["name"] = name
                active_phase["name"] = name
            elif status in ("done", "failed", "degraded", "skipped", "stopped"):
                if active_phase["name"] == name:
                    active_phase["name"] = None
            payload = {
                "kind": "phase",
                "phase": name,
                "status": status,
                "info": info or {},
            }
            job.push(payload)

        try:
            settings = load_settings()
            client = OpenAICompatClient(settings)
            result = run_workflow(
                client,
                build_default_registry(),
                job.spec,
                on_event=on_event,
                on_phase=on_phase,
                resume=job.resume,
                should_stop=job.should_stop,
            )
            job.result = {
                "topic": result.topic,
                "session": job.session,
                "mode": result.mode,
                "level": result.level,
                "target_min": result.target_min,
                "target_max": result.target_max,
                "read_k": result.read_k,
                "plan": result.plan,
                "survey": result.survey,
                "partial": result.partial,
                "evidence": result.evidence,
                "outline": result.outline,
                "report": result.report,
                "issues": result.issues,
                "usage": result.usage,
                "stages": result.stages,
                "paths": result.paths,
                "stats": {
                    "tokens": result.usage.get("total_tokens", 0),
                    "steps": sum(stage.get("steps", 0) for stage in result.stages),
                    "evidence": len(result.evidence),
                    "issues": len(result.issues),
                },
                "source": "run",
                "stopped": bool(result.survey and result.survey.get("stopped")),
            }
            job.push(
                {
                    "kind": "finished",
                    "ok": True,
                    "stopped": job.result["stopped"],
                    "stats": job.result["stats"],
                }
            )
        except WorkflowCancelled as exc:
            # 深度模式中途停止：已完成的阶段产物保留，当前阶段产物已在
            # run_workflow 里丢弃，这里只负责收尾事件。
            job.stopped = True
            job.push({"kind": "finished", "ok": False, "stopped": True, "error": str(exc)})
        except Exception as exc:
            if isinstance(exc, WorkflowError):
                job.error = str(exc)
            else:
                job.error = "{}: {}".format(type(exc).__name__, exc)
            # 阶段内部抛异常（如 LLM 网络失败）不会走 validator 的 failed 回调，
            # 这里补一条 phase failed，避免界面一直停在“进行中”
            if active_phase["name"]:
                job.push(
                    {
                        "kind": "phase",
                        "phase": active_phase["name"],
                        "status": "failed",
                        "info": {"problems": [job.error]},
                    }
                )
            job.push({"kind": "error", "message": job.error})
            job.push({"kind": "finished", "ok": False, "error": job.error})
        finally:
            if previous_session is None:
                os.environ.pop("LITAGENT_SESSION", None)
            else:
                os.environ["LITAGENT_SESSION"] = previous_session


class Handler(BaseHTTPRequestHandler):
    server_version = "LitAgentWeb/1.0"
    protocol_version = "HTTP/1.1"

    @property
    def manager(self):
        return self.server.manager

    def log_message(self, fmt, *args):
        print("[web] {}".format(fmt % args))

    def do_GET(self):
        parsed = urlparse(self.path)
        route = parsed.path
        query = {key: values[0] for key, values in parse_qs(parsed.query).items()}

        if route in ("/", "/index.html"):
            return self._send_static(STATIC_DIR / "index.html")
        if route == "/favicon.ico":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if route == "/api/status":
            return self._send_json(self._status())
        if route == "/api/settings":
            return self._send_json(self._settings_info())
        if route == "/api/sessions":
            return self._send_json({"ok": True, "sessions": list_sessions()})
        if route == "/api/surveys":
            job = self.manager.current()
            default_session = (
                job.session
                if job is not None and not job.done and getattr(job, "session", None)
                else os.environ.get("LITAGENT_SESSION", "default")
            )
            session = safe_session(query.get("session") or default_session)
            return self._send_json(
                {"ok": True, "session": session, "surveys": list_surveys(session)}
            )
        if route == "/api/survey":
            job = self.manager.current()
            default_session = (
                job.session
                if job is not None and not job.done and getattr(job, "session", None)
                else os.environ.get("LITAGENT_SESSION", "default")
            )
            session = safe_session(query.get("session") or default_session)
            try:
                entry, papers = read_survey(session, query.get("id"))
            except ValueError as exc:
                return self._send_json({"ok": False, "error": str(exc)}, 404)
            return self._send_json(
                {"ok": True, "session": session, "survey": entry, "papers": papers}
            )
        if route == "/api/artifacts":
            session = safe_session(query.get("session"))
            return self._send_json(
                {"ok": True, "result": read_artifacts(session)}
            )
        if route == "/api/result":
            return self._result(query)
        if route == "/api/file":
            return self._download(query)
        if route == "/api/events":
            return self._stream(query)
        return self._send_json({"ok": False, "error": "接口不存在"}, 404)

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path not in (
            "/api/run",
            "/api/stop",
            "/api/settings",
            "/api/session/create",
            "/api/session/discard",
            "/api/survey/delete",
        ):
            return self._send_json({"ok": False, "error": "接口不存在"}, 404)
        try:
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            return self._send_json({"ok": False, "error": "请求体不是合法 JSON"}, 400)
        if not isinstance(payload, dict):
            return self._send_json({"ok": False, "error": "请求体必须是对象"}, 400)
        if parsed.path == "/api/stop":
            return self._stop(payload)
        if parsed.path == "/api/settings":
            return self._save_settings(payload)
        if parsed.path == "/api/session/create":
            return self._create_session(payload)
        if parsed.path == "/api/session/discard":
            return self._discard_session(payload)
        if parsed.path == "/api/survey/delete":
            return self._delete_survey(payload)

        topic = " ".join(str(payload.get("topic") or "").split())
        if not topic:
            return self._send_json({"ok": False, "error": "研究主题不能为空"}, 400)
        if len(topic) > 2000:
            return self._send_json({"ok": False, "error": "研究主题过长（上限 2000 字）"}, 400)
        session = safe_session(payload.get("session"))
        resume = bool(payload.get("resume"))
        survey_ids = payload.get("survey_ids") or []
        if isinstance(survey_ids, str):
            survey_ids = [survey_ids]
        if not isinstance(survey_ids, list):
            return self._send_json({"ok": False, "error": "survey_ids 必须是数组"}, 400)
        survey_ids = [str(item).strip() for item in survey_ids if str(item).strip()]
        try:
            spec = resolve(
                topic,
                mode=payload.get("mode") or "deep",
                level=payload.get("level") or "low",
                survey_ids=survey_ids,
            )
        except ValueError as exc:
            return self._send_json({"ok": False, "error": str(exc)}, 400)
        if read_session_meta(session).get("temporary"):
            # 临时会话第一次发言：按内容生成主题，转为正常会话。
            write_session_meta(session, title=topic_label(topic), temporary=False)
        title = read_session_meta(session).get("title") or session
        try:
            job = self.manager.start(topic, session, resume, spec)
        except RuntimeError as exc:
            return self._send_json({"ok": False, "error": str(exc)}, 409)
        return self._send_json(
            {
                "ok": True,
                "job": {
                    "id": job.id,
                    "session": session,
                    "title": title,
                    "resume": resume,
                    "mode": job.spec.mode,
                    "level": job.spec.level,
                    "target_min": job.spec.target_min,
                    "survey_ids": list(job.spec.survey_ids),
                },
            }
        )

    # ---- 各接口实现 ----

    def _status(self):
        model = None
        try:
            model = load_settings().model
        except RuntimeError:
            model = None
        job = self.manager.current()
        session = (
            job.session
            if job is not None and not job.done and getattr(job, "session", None)
            else os.environ.get("LITAGENT_SESSION", "default")
        )
        return {
            "ok": True,
            "model": model,
            "session": session,
            "running": bool(job and not job.done),
            "job": job.snapshot() if job else None,
        }

    def _settings_info(self):
        """返回全部模型配置；密钥只给掩码，绝不回传明文。"""
        config = load_config()
        env = env_settings()
        profiles = []
        for item in config["profiles"]:
            key = item.get("api_key") or ""
            profiles.append(
                {
                    "id": item["id"],
                    "name": item.get("name") or item.get("model"),
                    "base_url": item.get("base_url"),
                    "model": item.get("model"),
                    "api_key_set": bool(key),
                    "api_key_hint": _mask_key(key),
                }
            )
        active = next(
            (item for item in profiles if item["id"] == config["active"]), None
        )
        fallback = {
            "model": env.model,
            "base_url": env.base_url,
            "api_key_set": bool(env.api_key),
            "api_key_hint": _mask_key(env.api_key),
        }
        current = active or fallback
        return {
            "ok": True,
            "active": config["active"],
            "profiles": profiles,
            "fallback": fallback,
            "model": current["model"],
            "base_url": current["base_url"],
            "api_key_set": current["api_key_set"],
            "api_key_hint": current["api_key_hint"],
            "settings_file": str(settings_file()),
        }

    def _save_settings(self, payload):
        current = self.manager.current()
        if current is not None and not current.done:
            return self._send_json(
                {"ok": False, "error": "任务运行中，完成或停止后再修改模型配置"}, 409
            )
        action = str(payload.get("action") or "").strip()
        config = load_config()
        profiles = config["profiles"]
        active = config["active"]

        if action == "create":
            base_url = str(payload.get("base_url") or "").strip().rstrip("/")
            model = str(payload.get("model") or "").strip()
            api_key = str(payload.get("api_key") or "").strip()
            name = str(payload.get("name") or "").strip()
            if not model:
                return self._send_json({"ok": False, "error": "模型名不能为空"}, 400)
            if len(model) > 120:
                return self._send_json({"ok": False, "error": "模型名过长"}, 400)
            if not re.match(r"^https?://[^\s]+$", base_url):
                return self._send_json(
                    {"ok": False, "error": "Base URL 必须是 http(s) 地址"}, 400
                )
            if len(api_key) > 400:
                return self._send_json({"ok": False, "error": "API Key 过长"}, 400)
            profile = {
                "id": "p_" + uuid.uuid4().hex[:8],
                "name": name or model,
                "base_url": base_url,
                "model": model,
                "api_key": api_key,
                "temperature": 0.2,
            }
            profiles.append(profile)
            active = profile["id"]
        elif action == "update":
            profile_id = str(payload.get("id") or "").strip()
            profile = next(
                (item for item in profiles if item["id"] == profile_id), None
            )
            if profile is None:
                return self._send_json({"ok": False, "error": "配置不存在"}, 404)
            base_url = str(payload.get("base_url") or "").strip().rstrip("/")
            model = str(payload.get("model") or "").strip()
            api_key = str(payload.get("api_key") or "").strip()
            name = str(payload.get("name") or "").strip()
            if model:
                if len(model) > 120:
                    return self._send_json({"ok": False, "error": "模型名过长"}, 400)
                profile["model"] = model
            if base_url:
                if not re.match(r"^https?://[^\s]+$", base_url):
                    return self._send_json(
                        {"ok": False, "error": "Base URL 必须是 http(s) 地址"}, 400
                    )
                profile["base_url"] = base_url
            if api_key:
                if len(api_key) > 400:
                    return self._send_json({"ok": False, "error": "API Key 过长"}, 400)
                profile["api_key"] = api_key
            if name:
                profile["name"] = name
        elif action == "delete":
            profile_id = str(payload.get("id") or "").strip()
            if not any(item["id"] == profile_id for item in profiles):
                return self._send_json({"ok": False, "error": "配置不存在"}, 404)
            profiles = [item for item in profiles if item["id"] != profile_id]
            if active == profile_id:
                active = profiles[0]["id"] if profiles else ""
        elif action == "activate":
            profile_id = str(payload.get("id") or "").strip()
            if not any(item["id"] == profile_id for item in profiles):
                return self._send_json({"ok": False, "error": "配置不存在"}, 404)
            active = profile_id
        else:
            return self._send_json(
                {"ok": False, "error": "未知操作，支持 create / update / delete / activate"}, 400
            )

        save_config({"active": active, "profiles": profiles})
        return self._send_json(self._settings_info())

    def _create_session(self, payload):
        """新建临时会话：先分配默认名，首次发言后再按主题命名。"""
        now = datetime.now()
        name = "chat-{}-{}".format(now.strftime("%Y%m%d-%H%M%S"), uuid.uuid4().hex[:3])
        title = str(payload.get("title") or "").strip()[:40]
        if not title:
            title = "新会话 " + now.strftime("%H:%M")
        write_session_meta(name, title=title, temporary=True)
        return self._send_json(
            {"ok": True, "name": name, "title": title, "temporary": True}
        )

    def _discard_session(self, payload):
        """清理未发言的临时会话；有产物或已转正的一律保留。"""
        session = safe_session(payload.get("session"))
        if not read_session_meta(session).get("temporary"):
            return self._send_json({"ok": True, "removed": False})
        if _session_has_artifacts(session_path(session)):
            return self._send_json({"ok": True, "removed": False})
        removed = delete_session(session)
        return self._send_json({"ok": True, "removed": removed})

    def _delete_survey(self, payload):
        job = self.manager.current()
        if job is not None and not job.done:
            return self._send_json(
                {"ok": False, "error": "任务运行中，结束后再删除清单"}, 409
            )
        session = safe_session(payload.get("session"))
        try:
            removed = delete_survey(session, payload.get("id"))
        except ValueError as exc:
            return self._send_json({"ok": False, "error": str(exc)}, 404)
        return self._send_json({"ok": True, "session": session, "removed": removed})

    def _stop(self, payload):
        """手动停止：返回 202，真正停下发生在工作流的下一个检查点。"""
        job = self.manager.get(payload.get("job")) or self.manager.current()
        if job is None:
            return self._send_json({"ok": False, "error": "没有可停止的任务"}, 404)
        if job.done:
            return self._send_json({"ok": False, "error": "任务已经结束"}, 409)
        job.request_stop()
        return self._send_json({"ok": True, "job": job.id})

    def _result(self, query):
        job = self.manager.get(query.get("job"))
        if job is None:
            return self._send_json({"ok": False, "error": "任务不存在"}, 404)
        if not job.done:
            return self._send_json({"ok": False, "error": "任务仍在运行"}, 202)
        if job.error:
            return self._send_json({"ok": False, "error": job.error}, 500)
        return self._send_json({"ok": True, "result": job.result})

    def _download(self, query):
        session = safe_session(query.get("session"))
        name = query.get("name")
        if name == "survey":
            survey_id = str(query.get("id") or "").strip()
            if not SURVEY_ID_RE.match(survey_id):
                return self._send_json({"ok": False, "error": "清单 id 不合法"}, 404)
            path = surveys_paths(session) / survey_id / "papers.jsonl"
            if not path.exists():
                return self._send_json({"ok": False, "error": "清单不存在"}, 404)
            return self._send_file(
                path.read_bytes(),
                "application/x-ndjson",
                "{}-{}.jsonl".format(session, survey_id),
            )
        if name not in ARTIFACTS:
            return self._send_json({"ok": False, "error": "未知产物"}, 404)
        filename, content_type = ARTIFACTS[name]
        path = workflow_paths(session) / filename
        if not path.exists():
            return self._send_json({"ok": False, "error": "产物不存在，请先运行"}, 404)
        return self._send_file(
            path.read_bytes(), content_type, "{}-{}".format(session, filename)
        )

    def _send_file(self, body, content_type, filename):
        self.send_response(200)
        self.send_header("Content-Type", content_type + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header(
            "Content-Disposition", 'attachment; filename="{}"'.format(filename)
        )
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _stream(self, query):
        job = self.manager.get(query.get("job"))
        if job is None:
            return self._send_json({"ok": False, "error": "任务不存在"}, 404)
        try:
            index = int(query.get("from") or 0)
        except ValueError:
            index = 0

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True

        try:
            while True:
                events, done = job.wait_events(index, timeout=10.0)
                for payload in events:
                    data = json.dumps(payload, ensure_ascii=False)
                    self.wfile.write(("data: {}\n\n".format(data)).encode("utf-8"))
                index += len(events)
                if not events and not done:
                    self.wfile.write(b": ping\n\n")
                self.wfile.flush()
                if done and index >= job.count():
                    break
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _send_json(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_static(self, path):
        if not path.exists():
            return self._send_json({"ok": False, "error": "页面缺失"}, 500)
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


class LitAgentServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address):
        super().__init__(address, Handler)
        self.manager = JobManager()


def serve(host="127.0.0.1", port=8000):
    """启动本地服务；默认只监听回环地址。"""
    # 先读 .env，避免下面两个默认值覆盖用户在 .env 里的配置
    _load_dotenv()
    os.environ.setdefault("LITAGENT_WORKSPACE", str(PROJECT_ROOT / "workspace"))
    # 报告阶段输出长，读超时默认放宽到 300 秒（.env 里显式设置可覆盖）
    os.environ.setdefault("LLM_TIMEOUT", "300")

    server = LitAgentServer((host, port))
    print("LitAgent Web 已启动: http://{}:{}".format(host, port))
    print("工作区: {}".format(workspace_root()))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止服务")
    finally:
        server.server_close()
