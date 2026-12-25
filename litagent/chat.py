"""自由会话：复用 Agent Loop，带工具调用预算与产物读取工具。"""
from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime

from litagent.agent import run_loop
from litagent.prompt import load_workflow_prompt
from litagent.runs import summaries
from litagent.session import append_message, latest_suggestion_state, load_messages
from litagent.tools import build_default_registry
from litagent.tools.propose import PROPOSE_TOOLS, propose_run
from litagent.tools.runs import RUNS_TOOLS
from litagent.types import AgentEvent, Event, ToolCall, ToolResult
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
    suggestion_state = latest_suggestion_state()
    if suggestion_state == "dismissed":
        messages.append(
            {
                "role": "system",
                "content": (
                    "上一张建议卡片已被用户取消并从界面移除。不要再让用户确认旧卡片；"
                    "如果用户再次提出调研或搜集需求，请重新调用 propose_run 生成新的建议卡片。"
                ),
            }
        )
    elif suggestion_state == "pending":
        messages.append(
            {
                "role": "system",
                "content": (
                    "当前会话有一张待确认的建议卡片，刷新或切换会话后仍会恢复显示；"
                    "请等待用户确认。若用户要求调整方向或明确取消后重新提案，"
                    "再调用 propose_run 生成新的建议卡片。"
                ),
            }
        )
    return messages


JUDGE_SYSTEM_PROMPT = (
    "你是 LitAgent 的建议卡片判定器。唯一任务：判断“助手回复”是否已经明确向用户"
    "展示了一张调研建议卡片（即 propose_run 的结果），并在需要时提取卡片参数。\n"
    "判为 claimed=false 的情况：\n"
    "- 只是在介绍能力，例如“我会/可以生成一张调研建议卡片”；\n"
    "- 只是询问用户是否需要调研，或给出使用说明；\n"
    "- 用户只是问候、闲聊，助手并未展示卡片；\n"
    "- 只是文字描述方案，明确说尚未创建或需要用户确认后再创建。\n"
    "判为 claimed=true 的情况：\n"
    "- 助手明确表示已经生成/准备好/附上/展示了建议卡片，或出现“建议卡片如下”等。\n"
    "只输出一个 JSON 对象，不要 Markdown 代码块或额外解释：\n"
    '{"claimed": false}\n'
    "若 claimed 为 true，输出：\n"
    '{"claimed": true, "mode": "survey 或 deep", '
    '"topic": "从用户需求提炼的一句话研究主题，不能照搬问候语", '
    '"level": "low/mid/high", "reason": "不超过 60 字的中文理由"}'
)


def _extract_json(content):
    text = str(content or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[A-Za-z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        try:
            return json.loads(text[start : end + 1])
        except (TypeError, ValueError):
            return None
    return None


def _judge_suggestion_claim(client, message, content):
    """独立调用一次 LLM，判断助手回复是否已展示建议卡片并返回提议参数。"""
    if not str(content or "").strip():
        return None
    judge_messages = [
        {"role": "system", "content": JUDGE_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": "用户消息：\n{}\n\n助手回复：\n{}".format(message, content),
        },
    ]
    try:
        response = client.chat(judge_messages)
    except Exception:
        return None
    data = _extract_json(response.content)
    if not isinstance(data, dict):
        return None
    claimed = data.get("claimed")
    if not (claimed is True or str(claimed).strip().lower() == "true"):
        return None
    mode = str(data.get("mode") or "").strip().lower()
    topic = " ".join(str(data.get("topic") or "").split())
    if mode not in ("survey", "deep") or not topic:
        return None
    return propose_run(
        mode=mode,
        topic=topic,
        level=str(data.get("level") or "mid").strip().lower(),
        reason=str(data.get("reason") or "根据对话内容生成调研建议"),
        survey_ids=[],
    )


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
    proposal_called = [False]

    def relay(event):
        if on_event is not None:
            on_event(event)
        if event.type == AgentEvent.TOOL_START:
            call = event.data.get("call")
            if call is not None and call.name == "propose_run":
                proposal_called[0] = True
        if event.type == AgentEvent.MESSAGE:
            append_message(event.data.get("message") or {})
        elif event.type == AgentEvent.TOOL_END:
            result = event.data.get("result")
            if result is not None:
                append_message(result.to_message())

    result = run_loop(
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
    if not proposal_called[0]:
        payload = _judge_suggestion_claim(client, message, result.content)
        if payload and payload.get("status") == "ok":
            call_id = "auto_propose_{}".format(uuid.uuid4().hex[:8])
            call = ToolCall(
                id=call_id,
                name="propose_run",
                arguments=json.dumps(
                    {"mode": payload["suggestion"]["mode"], "topic": payload["suggestion"]["topic"]},
                    ensure_ascii=False,
                ),
            )
            tool_result = ToolResult(
                tool_call_id=call_id,
                content=json.dumps(payload, ensure_ascii=False),
            )
            # 与真实工具调用保持一致：先写入带 tool_calls 的 assistant 消息，
            # 再写入 tool 结果，避免后续请求出现无对应 tool_call_id 的孤立 tool 消息。
            append_message(
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {"name": "propose_run", "arguments": call.arguments},
                        }
                    ],
                }
            )
            relay(Event(AgentEvent.TOOL_START, {"call": call}))
            relay(Event(AgentEvent.TOOL_END, {"result": tool_result}))
    return result
