"""自由会话的只读任务工具：列出本会话的任务、按需读取产物片段。"""
from __future__ import annotations

from litagent.runs import read_records
from litagent.tools.base import Tool
from litagent.workspace import run_dir, safe_run_id

ARTIFACTS = {
    "report": "report.md",
    "outline": "outline.md",
    "plan": "plan.json",
    "evidence": "evidence.jsonl",
    "candidates": "candidates.jsonl",
}


def list_runs():
    """列出当前会话最近的任务卡片。"""
    session = _session()
    records = read_records(session, limit=20)
    return {
        "status": "ok",
        "count": len(records),
        "runs": [
            {
                "run_id": item.get("run_id"),
                "mode": item.get("mode"),
                "level": item.get("level"),
                "topic": item.get("topic"),
                "status": item.get("status"),
                "candidates": item.get("candidates"),
                "evidence": item.get("evidence"),
                "issues": item.get("issues"),
                "tokens": item.get("tokens"),
                "created_at": item.get("created_at"),
            }
            for item in records
        ],
    }


def read_run_artifact(run_id, name, max_chars=4000):
    """读取某次任务的产物片段，避免整篇报告进入上下文。"""
    run_id = safe_run_id(run_id)
    if not run_id:
        return {"status": "error", "message": "run_id 不合法"}
    name = str(name or "").strip()
    if name not in ARTIFACTS:
        return {"status": "error", "message": "name 只能是 {}".format("、".join(ARTIFACTS))}
    path = run_dir(run_id) / "workflow" / ARTIFACTS[name]
    if not path.exists():
        return {
            "status": "error",
            "message": "产物不存在：{}（survey 任务没有 report/evidence；清单复用请用 propose_run 的 survey_ids）".format(name),
        }
    max_chars = max(500, min(int(max_chars or 4000), 8000))
    text = path.read_text(encoding="utf-8", errors="replace")
    truncated = len(text) > max_chars
    return {
        "status": "ok",
        "run_id": run_id,
        "name": name,
        "truncated": truncated,
        "content": text[:max_chars],
    }


def _session():
    from litagent.context import current_session

    return current_session() or "default"


LIST_RUNS_TOOL = Tool(
    name="list_runs",
    description=(
        "列出当前会话里已经完成的调研任务（survey/deep），返回 run_id 与摘要。"
        "survey 任务没有 report/evidence 等产物；要复用清单请用 propose_run 的 survey_ids。"
    ),
    parameters={"type": "object", "properties": {}},
    handler=list_runs,
    max_output_chars=4000,
)

READ_RUN_TOOL = Tool(
    name="read_run_artifact",
    description=(
        "读取某次任务的产物片段：report/outline/plan/evidence/candidates。"
        "先用 list_runs 拿 run_id；只读需要的片段，不要一次读完整篇报告。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "run_id": {"type": "string", "description": "任务 id，如 r_20261202_101500_ab12"},
            "name": {
                "type": "string",
                "enum": list(ARTIFACTS),
                "description": "产物名：report / outline / plan / evidence / candidates",
            },
            "max_chars": {
                "type": "integer",
                "description": "返回字符上限，500-8000，默认 4000",
            },
        },
        "required": ["run_id", "name"],
    },
    handler=read_run_artifact,
    max_output_chars=9000,
)

RUNS_TOOLS = [LIST_RUNS_TOOL, READ_RUN_TOOL]
