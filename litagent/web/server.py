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
from dataclasses import replace
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from litagent import auth, quota
from litagent.chat import run_chat
from litagent.compaction import compact_messages
from litagent.config import (
    PROJECT_ROOT,
    _load_dotenv,
    env_settings,
    load_config,
    load_settings,
    save_config,
    settings_file,
)
from litagent.context import bind
from litagent.llm.base import LLMError
from litagent.llm.openai_compat import OpenAICompatClient
from litagent.naming import survey_title, topic_label
from litagent.runs import (
    append_record,
    latest_workflow_dir,
    new_run_id,
    read_records,
)
from litagent.run_spec import PRESETS, resolve
from litagent.session import load_messages
from litagent.survey import read_index
from litagent.tools import build_default_registry
from litagent.types import AgentEvent
from litagent.workflow import WorkflowCancelled, WorkflowError, run_workflow
from litagent.workspace import (
    delete_session,
    read_session_meta,
    run_dir,
    safe_run_id,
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


def workflow_paths(session, run_id=None):
    """指定 run 的产物目录；不传时取最近一次运行（兼容旧的 workflow/）。"""
    if run_id:
        return session_path(session) / "runs" / run_id / "workflow"
    return latest_workflow_dir(session)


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


def read_artifacts(session, run_id=None):
    """读取会话已落盘的工作流产物，用于页面直接预览历史结果。"""
    base = workflow_paths(session, run_id)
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
        "run_id": run_id or "",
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


def _latest_workflow_for(path):
    """会话目录下的最近一次 workflow；兼容旧布局。"""
    runs = path / "runs"
    candidates = []
    if runs.is_dir():
        for item in runs.iterdir():
            workflow = item / "workflow"
            report = workflow / "report.md"
            if report.exists():
                candidates.append((report.stat().st_mtime, workflow))
    if candidates:
        candidates.sort(reverse=True)
        return candidates[0][1]
    return path / "workflow"


def _session_has_artifacts(path):
    base = _latest_workflow_for(path)
    return (
        (base / "plan.json").exists()
        or (base / "evidence.jsonl").exists()
        or (base / "report.md").exists()
        or (path / "runs").exists()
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
        base = _latest_workflow_for(path)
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


def _describe_event(event, tool_names, max_chars=420):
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
            "content": _clip(message.get("content"), max_chars),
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
            "content": _clip(result.content, min(max_chars, 800)),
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

    def __init__(self, topic, session, resume, spec, user, run_id, llm=None):
        self.id = uuid.uuid4().hex[:10]
        self.topic = topic
        self.session = session
        self.resume = resume
        self.spec = spec
        self.user = user
        self.run_id = run_id
        self.llm = dict(llm or {})
        self.position = 0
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
            "run_id": self.run_id,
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
            "position": self.position,
        }


class JobManager:
    """FIFO 队列 + 单 worker；聊天请求不经过这里，避免被长任务阻塞。"""

    def __init__(self, max_pending=20):
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._jobs = {}
        self._pending = []
        self._current = None
        self._worker = None
        self.max_pending = max_pending

    def get(self, job_id):
        if not job_id:
            return None
        return self._jobs.get(job_id)

    def current(self):
        return self._current

    def position(self, job):
        with self._lock:
            if job is self._current:
                return 0
            for index, item in enumerate(self._pending, 1):
                if item is job:
                    return index
            return 0

    def start(self, topic, session, resume, spec, user, llm=None):
        with self._cond:
            if len(self._pending) >= self.max_pending:
                raise RuntimeError("排队任务已满，请稍后再试")
            if any(item.user == user for item in self._pending):
                raise RuntimeError("你已有一个排队中的任务")
            if (
                self._current is not None
                and not self._current.done
                and self._current.user == user
            ):
                raise RuntimeError("你已有一个运行中的任务")
            job = Job(
                topic, session, resume, spec, user, new_run_id(), llm=llm
            )
            self._jobs[job.id] = job
            self._pending.append(job)
            job.position = len(self._pending)
            job.push({"kind": "queued", "position": job.position})
            self._ensure_worker()
            # worker 空闲时正阻塞在 _cond.wait()，入队后必须唤醒它，
            # 否则只有第一个任务会被执行。
            self._cond.notify()
            return job

    def _ensure_worker(self):
        if self._worker is None or not self._worker.is_alive():
            self._worker = threading.Thread(target=self._worker_loop, daemon=True)
            self._worker.start()

    def _worker_loop(self):
        while True:
            with self._cond:
                while not self._pending:
                    self._cond.wait()
                job = self._pending.pop(0)
                self._current = job
                job.position = 0
                for index, item in enumerate(self._pending, 1):
                    item.position = index
            job.push({"kind": "started"})
            try:
                self._run(job)
            except Exception as exc:  # 兜底：任何未捕获异常都要收尾
                if not job.done:
                    job.push(
                        {
                            "kind": "finished",
                            "ok": False,
                            "error": "{}: {}".format(type(exc).__name__, exc),
                        }
                    )
            finally:
                with self._cond:
                    if self._current is job:
                        self._current = None
                    self._trim()
                    self._cond.notify_all()

    def _trim(self):
        if len(self._jobs) <= 200:
            return
        done = sorted(
            (item for item in self._jobs.values() if item.done),
            key=lambda item: item.created,
        )
        for item in done[: len(self._jobs) - 200]:
            self._jobs.pop(item.id, None)

    def _record(self, job, status, result=None):
        record = {
            "run_id": job.run_id,
            "mode": job.spec.mode,
            "level": job.spec.level,
            "topic": job.topic,
            "status": status,
            "created_at": datetime.now().isoformat(timespec="seconds"),
        }
        if result is not None:
            if result.survey:
                record["candidates"] = result.survey.get("count") or 0
            else:
                collect = next(
                    (item for item in result.stages if item.get("name") == "collect"),
                    {},
                )
                record["candidates"] = collect.get("candidates") or 0
            record["evidence"] = len(result.evidence or [])
            record["issues"] = len(result.issues or [])
            record["tokens"] = (result.usage or {}).get("total_tokens", 0)
        try:
            append_record(job.session, record)
        except Exception:
            pass

    def _run(self, job):
        with bind(user=job.user, session=job.session, run=job.run_id):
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
                if job.llm:
                    settings = replace(settings, **job.llm)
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
                    "run_id": job.run_id,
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
                        "steps": sum(
                            stage.get("steps", 0) for stage in result.stages
                        ),
                        "evidence": len(result.evidence),
                        "issues": len(result.issues),
                    },
                    "source": "run",
                    "stopped": bool(result.survey and result.survey.get("stopped")),
                }
                self._record(job, "done", result)
                job.push(
                    {
                        "kind": "finished",
                        "ok": True,
                        "run_id": job.run_id,
                        "stopped": job.result["stopped"],
                        "stats": job.result["stats"],
                    }
                )
            except WorkflowCancelled as exc:
                # 深度模式中途停止：已完成的阶段产物保留，当前阶段产物已在
                # run_workflow 里丢弃，这里只负责收尾事件。
                job.stopped = True
                self._record(job, "stopped")
                job.push(
                    {
                        "kind": "finished",
                        "ok": False,
                        "stopped": True,
                        "run_id": job.run_id,
                        "error": str(exc),
                    }
                )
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
                self._record(job, "failed")
                job.push({"kind": "error", "message": job.error})
                job.push(
                    {
                        "kind": "finished",
                        "ok": False,
                        "error": job.error,
                        "run_id": job.run_id,
                    }
                )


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

        record = self._authenticate()
        if record is None:
            return self._send_json({"ok": False, "error": "未登录"}, 401)
        with bind(user=record["name"]):
            return self._dispatch_get(route, query)

    def _dispatch_get(self, route, query):
        if route == "/api/me":
            return self._send_json(self._me())
        if route == "/api/status":
            return self._send_json(self._status())
        if route == "/api/settings":
            return self._send_json(self._settings_info())
        if route == "/api/sessions":
            return self._send_json({"ok": True, "sessions": list_sessions()})
        if route == "/api/surveys":
            session = safe_session(query.get("session") or self._default_session())
            return self._send_json(
                {"ok": True, "session": session, "surveys": list_surveys(session)}
            )
        if route == "/api/survey":
            session = safe_session(query.get("session") or self._default_session())
            try:
                entry, papers = read_survey(session, query.get("id"))
            except ValueError as exc:
                return self._send_json({"ok": False, "error": str(exc)}, 404)
            return self._send_json(
                {"ok": True, "session": session, "survey": entry, "papers": papers}
            )
        if route == "/api/timeline":
            return self._timeline(query)
        if route == "/api/artifacts":
            session = safe_session(query.get("session"))
            run_id = safe_run_id(query.get("run")) or None
            return self._send_json(
                {"ok": True, "result": read_artifacts(session, run_id)}
            )
        if route == "/api/result":
            return self._result(query)
        if route == "/api/file":
            return self._download(query)
        if route == "/api/events":
            return self._stream(query)
        return self._send_json({"ok": False, "error": "接口不存在"}, 404)

    def _discard_body(self):
        """未读取的请求体会污染 keep-alive 的下一帧，提前排空。"""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > 0:
            try:
                self.rfile.read(length)
            except Exception:
                pass

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/login":
            return self._login()
        record = self._authenticate()
        if record is None:
            self._discard_body()
            return self._send_json({"ok": False, "error": "未登录"}, 401)
        if self.headers.get("X-LitAgent") != "1":
            self._discard_body()
            return self._send_json({"ok": False, "error": "缺少请求标记"}, 403)
        with bind(user=record["name"]):
            return self._dispatch_post(parsed)

    def _dispatch_post(self, parsed):
        if parsed.path not in (
            "/api/run",
            "/api/chat",
            "/api/stop",
            "/api/logout",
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
        if parsed.path == "/api/logout":
            return self._logout()
        if parsed.path == "/api/chat":
            return self._chat(payload)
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
        try:
            llm = self._llm_override()
        except ValueError as exc:
            return self._send_json({"ok": False, "error": str(exc)}, 400)

        user = self._record["name"]
        if not llm and not quota.consume(user, "task", self._record):
            return self._send_json(
                {
                    "ok": False,
                    "error": "今日免费任务额度已用完，请在设置中填写自己的 API Key",
                },
                402,
            )
        if read_session_meta(session).get("temporary"):
            # 临时会话第一次发言：按内容生成主题，转为正常会话。
            write_session_meta(session, title=topic_label(topic), temporary=False)
        title = read_session_meta(session).get("title") or session
        try:
            job = self.manager.start(
                topic, session, resume, spec, user=user, llm=llm
            )
        except RuntimeError as exc:
            if not llm:
                quota.refund(user, "task")
            return self._send_json({"ok": False, "error": str(exc)}, 409)
        return self._send_json(
            {
                "ok": True,
                "job": {
                    "id": job.id,
                    "run_id": job.run_id,
                    "session": session,
                    "title": title,
                    "resume": resume,
                    "mode": job.spec.mode,
                    "level": job.spec.level,
                    "target_min": job.spec.target_min,
                    "survey_ids": list(job.spec.survey_ids),
                    "position": job.position,
                },
            }
        )

    # ---- 身份、会话与聊天 ----

    def _authenticate(self):
        name, token = auth.parse_cookie(self.headers.get("Cookie"))
        if not name or not token:
            self._record = None
            return None
        record = auth.verify(name, token)
        self._record = record
        return record

    def _client_ip(self):
        """反代后取真实来源 IP，避免所有用户共用 127.0.0.1 的登录限速桶。"""
        peer = self.client_address[0] if self.client_address else ""
        forwarded = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        if peer in ("127.0.0.1", "::1") and forwarded:
            return forwarded
        return peer or "-"

    def _login(self):
        ip = self._client_ip()
        if auth.login_rate_limited(ip):
            return self._send_json({"ok": False, "error": "尝试过于频繁，请稍后再试"}, 429)
        try:
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            return self._send_json({"ok": False, "error": "请求体不是合法 JSON"}, 400)
        name = str(payload.get("username") or "").strip()
        token = str(payload.get("token") or "").strip()
        record = auth.verify(name, token)
        if record is None:
            return self._send_json({"ok": False, "error": "用户名或访问令牌不正确"}, 401)
        secure = os.environ.get("LITAGENT_COOKIE_SECURE") == "1"
        self._record = record
        self._send_json(
            self._me_payload(record),
            headers=[("Set-Cookie", auth.auth_cookie(name, token, secure=secure))],
        )

    def _logout(self):
        self._send_json(
            {"ok": True},
            headers=[("Set-Cookie", auth.clear_cookie())],
        )

    def _me(self):
        return self._me_payload(self._record)

    def _me_payload(self, record):
        return {
            "ok": True,
            "user": {
                "name": record["name"],
                "admin": bool(record.get("admin")),
            },
            "quota": quota.remaining(record["name"], record),
        }

    def _default_session(self):
        job = self.manager.current()
        if job is not None and not job.done and job.user == self._record["name"]:
            return job.session
        return "default"

    def _llm_override(self):
        key = str(self.headers.get("X-LLM-Key") or "").strip()
        if not key:
            return {}
        if len(key) > 400:
            raise ValueError("API Key 过长")
        base = str(self.headers.get("X-LLM-Base") or "").strip().rstrip("/")
        model = str(self.headers.get("X-LLM-Model") or "").strip()
        if base and not re.match(r"^https?://[^\s]+$", base):
            raise ValueError("Base URL 必须是 http(s) 地址")
        if len(model) > 120:
            raise ValueError("模型名过长")
        data = {"api_key": key}
        if base:
            data["base_url"] = base
        if model:
            data["model"] = model
        return data

    def _timeline(self, query):
        session = safe_session(query.get("session"))
        messages = []
        with bind(session=session):
            for item in load_messages():
                role = item.get("role")
                if role not in ("user", "assistant"):
                    continue
                content = item.get("content") or ""
                if role == "assistant" and not content:
                    continue
                messages.append(
                    {
                        "role": role,
                        "content": _clip(content, 4000),
                        "tool_calls": [
                            (call.get("function") or {}).get("name", "")
                            for call in item.get("tool_calls") or []
                        ],
                    }
                )
        return self._send_json(
            {
                "ok": True,
                "session": session,
                "messages": messages,
                "runs": read_records(session, limit=50),
            }
        )

    def _chat(self, payload):
        message = " ".join(str(payload.get("message") or "").split())
        if not message:
            return self._send_json({"ok": False, "error": "消息不能为空"}, 400)
        if len(message) > 4000:
            return self._send_json({"ok": False, "error": "消息过长（上限 4000 字）"}, 400)
        session = safe_session(payload.get("session"))
        user = self._record["name"]
        try:
            llm = self._llm_override()
        except ValueError as exc:
            return self._send_json({"ok": False, "error": str(exc)}, 400)
        if not llm and not quota.consume(user, "chat", self._record):
            return self._send_json(
                {
                    "ok": False,
                    "error": "今日免费对话额度已用完，请在设置中填写自己的 API Key",
                },
                402,
            )
        if read_session_meta(session).get("temporary"):
            write_session_meta(session, title=topic_label(message), temporary=False)
        try:
            settings = load_settings()
            if llm:
                settings = replace(settings, **llm)
        except RuntimeError as exc:
            if not llm:
                quota.refund(user, "chat")
            return self._send_json({"ok": False, "error": str(exc)}, 400)

        client = OpenAICompatClient(settings)
        state = {"started": False, "broken": False}

        def on_event(event):
            if event.type == AgentEvent.MESSAGE:
                state["started"] = True
            payload = _describe_event(event, {}, max_chars=6000)
            self._write_sse(payload, state)

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True

        with bind(user=user, session=session):
            try:
                result = run_chat(
                    client,
                    session,
                    message,
                    on_event=on_event,
                    should_stop=lambda: state["broken"],
                    compact_threshold=settings.compact_threshold,
                    compactor=lambda history: compact_messages(history, client),
                )
                self._write_sse(
                    {
                        "kind": "done",
                        "stop_reason": result.stop_reason,
                        "usage": result.usage,
                        "steps": result.steps,
                    },
                    state,
                )
            except LLMError as exc:
                if not state["started"]:
                    quota.refund(user, "chat")
                self._write_sse({"kind": "error", "message": str(exc)}, state)
            except Exception as exc:
                if not state["started"]:
                    quota.refund(user, "chat")
                self._write_sse(
                    {
                        "kind": "error",
                        "message": "{}: {}".format(type(exc).__name__, exc),
                    },
                    state,
                )

    def _write_sse(self, payload, state):
        if state.get("broken"):
            return
        try:
            data = json.dumps(payload, ensure_ascii=False)
            self.wfile.write(("data: {}\n\n".format(data)).encode("utf-8"))
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            state["broken"] = True

    # ---- 各接口实现 ----

    def _status(self):
        model = None
        try:
            model = load_settings().model
        except RuntimeError:
            model = None
        job = self.manager.current()
        if job is not None and job.user != self._record["name"]:
            job = None
        session = job.session if job is not None and not job.done else "default"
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
        result = {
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
        if not self._record.get("admin"):
            # 普通用户看不到全局配置，只能使用浏览器本地保存的自有 key。
            result["profiles"] = []
            result["active"] = ""
            result["api_key_hint"] = ""
            result["fallback"]["api_key_hint"] = ""
            result["settings_file"] = ""
        return result

    def _save_settings(self, payload):
        if not self._record.get("admin"):
            return self._send_json({"ok": False, "error": "只有管理员可以修改服务端配置"}, 403)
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
        if (
            job is not None
            and not job.done
            and job.user == self._record["name"]
        ):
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
        if job.user != self._record["name"] and not self._record.get("admin"):
            return self._send_json({"ok": False, "error": "任务不存在"}, 404)
        if job.done:
            return self._send_json({"ok": False, "error": "任务已经结束"}, 409)
        job.request_stop()
        return self._send_json({"ok": True, "job": job.id})

    def _result(self, query):
        job = self.manager.get(query.get("job"))
        if job is None or (
            job.user != self._record["name"] and not self._record.get("admin")
        ):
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
        run_id = safe_run_id(query.get("run")) or None
        path = workflow_paths(session, run_id) / filename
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
        if job is None or (
            job.user != self._record["name"] and not self._record.get("admin")
        ):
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

    def _send_json(self, payload, status=200, headers=None):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in headers or []:
            self.send_header(key, value)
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
    # Windows 的 SO_REUSEADDR 允许重复绑定同一端口，容易起两个实例；
    # Linux 上保留该选项以便快速重启。
    allow_reuse_address = os.name != "nt"

    def __init__(self, address):
        super().__init__(address, Handler)
        self.manager = JobManager()


def serve(host=None, port=8000):
    """启动 Web 服务；默认只监听回环地址，可用 LITAGENT_HOST / --host 覆盖。"""
    # 先读 .env，避免下面两个默认值覆盖用户在 .env 里的配置
    _load_dotenv()
    os.environ.setdefault("LITAGENT_WORKSPACE", str(PROJECT_ROOT / "workspace"))
    # 报告阶段输出长，读超时默认放宽到 300 秒（.env 里显式设置可覆盖）
    os.environ.setdefault("LLM_TIMEOUT", "300")
    host = host or os.environ.get("LITAGENT_HOST", "127.0.0.1")

    auth.bootstrap()
    server = LitAgentServer((host, port))
    print("LitAgent Web 已启动: http://{}:{}".format(host, port))
    print("工作区: {}".format(workspace_root()))
    print("用户文件: {}".format(auth.users_file()))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止服务")
    finally:
        server.server_close()
