"""自由会话：复用 Agent Loop，带工具调用预算与产物读取工具。"""
from __future__ import annotations

import json
import os
from datetime import datetime

from litagent.agent import run_loop
from litagent.prompt import load_workflow_prompt
from litagent.runs import summaries
from litagent.session import append_message, load_messages
from litagent.tools import build_default_registry
from litagent.tools.propose import PROPOSE_TOOLS
from litagent.tools.runs import RUNS_TOOLS
from litagent.types import AgentEvent
from litagent.workspace import session_path

CHAT_TURNS = int(os.environ.get("LITAGENT_CHAT_MAX_TURNS", "6"))
CHAT_TOOL_CALLS = int(os.environ.get("LITAGENT_CHAT_MAX_TOOL_CALLS", "8"))
CHAT_TOKEN_BUDGET = int(os.environ.get("LITAGENT_CHAT_TOKEN_BUDGET", "120000"))


def build_registry():
    registry = build_default_registry()
    for tool in RUNS_TOOLS + PROPOSE_TOOLS:
        registry.register(tool)
    return registry


def _survey_lines(session):
    """把本会话可复用的仅搜集清单压成几行，供模型挑 survey_ids。"""
    path = session_path(session) / "surveys" / "index.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    surveys = data.get("surveys") if isinstance(data, dict) else data
    usable = [
        item
        for item in (surveys or [])
        if isinstance(item, dict)
        and item.get("survey_id")
        and item.get("status") in ("done", "partial")
    ]
    usable.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
    lines = []
    for item in usable[:6]:
        topic = " ".join(str(item.get("topic") or item.get("title") or "").split())
        if len(topic) > 60:
            topic = topic[:60] + "…"
        lines.append(
            "- {} | {} 篇 | {} | {}".format(
                item["survey_id"], item.get("count") or 0, item.get("status"), topic
            )
        )
    return lines


def _system_messages(session):
    messages = [
        {"role": "system", "content": load_workflow_prompt("chat")},
        {
            "role": "system",
            "content": "今天是 {}。用户说「至今」「近 N 年」时以此为准。".format(
                datetime.now().strftime("%Y-%m-%d")
            ),
        },
    ]
    lines = summaries(session)
    if lines:
        messages.append(
            {
                "role": "system",
                "content": "本会话最近的任务（可用 list_runs / read_run_artifact 查看细节）：\n"
                + "\n".join(lines),
            }
        )
    surveys = _survey_lines(session)
    if surveys:
        messages.append(
            {
                "role": "system",
                "content": (
                    "本会话已有的仅搜集清单（用户要求复用清单时，把 survey_id 填进 "
                    "propose_run 的 survey_ids，最多 3 份，仅 deep 生效）：\n"
                    + "\n".join(surveys)
                ),
            }
        )
    return messages


def run_chat(
    client,
    session,
    message,
    on_event=None,
    should_stop=None,
    compact_threshold=None,
    compactor=None,
    on_delta=None,
):
    """执行一条用户消息，返回 LoopResult；消息会同步写入 session.jsonl。"""
    append_message({"role": "user", "content": message})
    messages = _system_messages(session) + load_messages()

    def relay(event):
        if on_event is not None:
            on_event(event)
        if event.type == AgentEvent.MESSAGE:
            append_message(event.data.get("message") or {})
        elif event.type == AgentEvent.TOOL_END:
            result = event.data.get("result")
            if result is not None:
                append_message(result.to_message())

    return run_loop(
        client,
        build_registry(),
        messages,
        max_turns=CHAT_TURNS,
        max_tool_calls=CHAT_TOOL_CALLS,
        token_budget=CHAT_TOKEN_BUDGET,
        on_event=relay,
        should_stop=should_stop,
        compact_threshold=compact_threshold,
        compactor=compactor,
        on_delta=on_delta,
    )
