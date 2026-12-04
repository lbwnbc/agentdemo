"""自由会话：复用 Agent Loop，带工具调用预算与产物读取工具。"""
from __future__ import annotations

import os

from litagent.agent import run_loop
from litagent.prompt import load_workflow_prompt
from litagent.runs import summaries
from litagent.session import append_message, load_messages
from litagent.tools import build_default_registry
from litagent.tools.runs import RUNS_TOOLS
from litagent.types import AgentEvent

CHAT_TURNS = int(os.environ.get("LITAGENT_CHAT_MAX_TURNS", "6"))
CHAT_TOOL_CALLS = int(os.environ.get("LITAGENT_CHAT_MAX_TOOL_CALLS", "8"))
CHAT_TOKEN_BUDGET = int(os.environ.get("LITAGENT_CHAT_TOKEN_BUDGET", "120000"))


def build_registry():
    registry = build_default_registry()
    for tool in RUNS_TOOLS:
        registry.register(tool)
    return registry


def _system_messages(session):
    messages = [{"role": "system", "content": load_workflow_prompt("chat")}]
    lines = summaries(session)
    if lines:
        messages.append(
            {
                "role": "system",
                "content": "本会话最近的任务（可用 list_runs / read_run_artifact 查看细节）：\n"
                + "\n".join(lines),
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
    )
