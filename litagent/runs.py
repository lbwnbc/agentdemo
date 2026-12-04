"""任务运行记录：run_id、runs.jsonl 与最新产物定位。"""
from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime

from litagent.workspace import run_dir, safe_run_id, session_path

RUNS_FILE = "runs.jsonl"
_lock = threading.Lock()


def new_run_id():
    return "r_{}_{}".format(
        datetime.now().strftime("%Y%m%d%H%M%S"), uuid.uuid4().hex[:4]
    )


def create_run(run_id=None):
    run_id = safe_run_id(run_id) or new_run_id()
    path = run_dir(run_id)
    return run_id, path


def append_record(session, record):
    path = session_path(session) / RUNS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    with _lock:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def read_records(session, limit=None):
    path = session_path(session) / RUNS_FILE
    if not path.exists():
        return []
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            records.append(item)
    if limit:
        return records[-limit:]
    return records


def latest_workflow_dir(session):
    """找到该会话最近一次运行的 workflow 目录；兼容旧的 <session>/workflow。"""
    base = session_path(session)
    root = base / "runs"
    candidates = []
    if root.exists():
        for path in root.iterdir():
            if not path.is_dir():
                continue
            workflow = path / "workflow"
            report = workflow / "report.md"
            if report.exists():
                candidates.append((report.stat().st_mtime, workflow))
    if candidates:
        candidates.sort(reverse=True)
        return candidates[0][1]
    return base / "workflow"


def summaries(session, limit=5):
    """给聊天上下文用的任务摘要行。"""
    lines = []
    for item in read_records(session, limit=limit):
        lines.append(
            "- {run_id} | {mode}/{level} | {status} | 候选 {candidates} | "
            "证据 {evidence} | tokens {tokens} | 主题：{topic}".format(
                run_id=item.get("run_id", "?"),
                mode=item.get("mode", "?"),
                level=item.get("level", "?"),
                status=item.get("status", "?"),
                candidates=item.get("candidates") or 0,
                evidence=item.get("evidence") or 0,
                tokens=item.get("tokens") or 0,
                topic=item.get("topic") or "",
            )
        )
    return lines
