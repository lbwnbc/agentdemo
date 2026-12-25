"""自由会话的调研建议工具：只向用户提案，不直接执行任务。"""
from __future__ import annotations

import json

from litagent.timeframe import (
    default_timeframe,
    frame_from_parts,
    timeframe_payload,
)
from litagent.tools.base import Tool
from litagent.venues import (
    default_rank_scope,
    rank_scope_from_values,
    rank_scope_values,
)
from litagent.workspace import session_dir

MODES = ("survey", "deep")
LEVELS = ("low", "mid", "high")
MAX_SURVEY_IDS = 3


def _available_surveys():
    """当前会话已有的仅搜集清单，用于校验 survey_ids。"""
    path = session_dir() / "surveys" / "index.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    surveys = data.get("surveys") if isinstance(data, dict) else data
    items = {}
    for item in surveys or []:
        if isinstance(item, dict) and item.get("survey_id"):
            items[str(item["survey_id"])] = item
    return items


def _resolve_survey_ids(raw):
    """校验并去重；返回 (ids, error)。清单复用只对 deep 生效。"""
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return [], "survey_ids 必须是清单 id 数组"
    known = _available_surveys()
    ids = []
    for value in raw:
        survey_id = str(value or "").strip()
        if not survey_id or survey_id in ids:
            continue
        entry = known.get(survey_id)
        if entry is None:
            return [], "清单 {} 不存在。本会话可用清单：{}".format(
                survey_id, "、".join(sorted(known)) or "无"
            )
        if entry.get("status") not in ("done", "partial"):
            return [], "清单 {} 状态为 {}，无法复用".format(
                survey_id, entry.get("status")
            )
        ids.append(survey_id)
    if len(ids) > MAX_SURVEY_IDS:
        return [], "一次最多复用 {} 份清单".format(MAX_SURVEY_IDS)
    return ids, ""


def propose_run(
    mode,
    topic,
    level="mid",
    reason="",
    time_start="",
    time_end="",
    time_label="",
    venue_ranks=None,
    survey_ids=None,
):
    mode = str(mode or "").strip().lower()
    if mode not in MODES:
        return {"status": "error", "message": "mode 只能是 survey 或 deep"}
    level = str(level or "mid").strip().lower()
    if level not in LEVELS:
        level = "mid"
    topic = " ".join(str(topic or "").split())
    if not topic:
        return {"status": "error", "message": "topic 不能为空"}
    if len(topic) > 200:
        topic = topic[:200]
    # 复用清单只对 deep 生效；survey 任务本身就是在生成新清单
    ids = []
    if mode == "deep":
        ids, error = _resolve_survey_ids(survey_ids)
        if error:
            return {"status": "error", "message": error}
    # 用户明确给了时间范围 / 会议等级就用用户的；没给或给的不完整则用默认规则
    frame = frame_from_parts(time_start, time_end, time_label) or default_timeframe()
    ranks = rank_scope_from_values(venue_ranks) or default_rank_scope()
    return {
        "status": "ok",
        "suggestion": {
            "mode": mode,
            "level": level,
            "topic": topic,
            "reason": " ".join(str(reason or "").split())[:200],
            "timeframe": timeframe_payload(frame),
            "ranks": {
                "values": rank_scope_values(ranks),
                "label": ranks.label,
                "explicit": bool(ranks.explicit),
            },
            "survey_ids": ids,
        },
        "note": "建议已展示给用户，需用户点击确认后才会开始任务。",
    }


PROPOSE_TOOL = Tool(
    name="propose_run",
    description=(
        "向用户提议发起调研任务（批量检索或成稿）。只生成一张建议卡片，"
        "不会自动开始；用户确认后才入队。闲聊、单篇解读不要调用。"
        "调用前先把用户原话里的时间范围填进 time_start/time_end/time_label、"
        "会议等级填进 venue_ranks；用户没有明确要求时这些字段都留空，卡片会展示默认范围。"
        "用户要求复用之前的检索清单时，把清单 id 填进 survey_ids（最多 3 份，仅 deep 生效）。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "mode": {
                "type": "string",
                "enum": list(MODES),
                "description": "survey=仅搜集候选；deep=精读多篇并成稿",
            },
            "topic": {
                "type": "string",
                "description": "一句话研究主题，包含范围与时间限定",
            },
            "level": {
                "type": "string",
                "enum": list(LEVELS),
                "description": "档位，默认 mid；low 更快、high 更全。用户可在卡片上自行调整",
            },
            "reason": {
                "type": "string",
                "description": "为什么需要发起任务，一句话给用户看",
            },
            "time_start": {
                "type": "string",
                "description": (
                    "用户指定的时间范围起始日期，格式 YYYY-MM-DD；"
                    "如「2024年至今」填 2024-01-01。用户没提时间要求时留空字符串。"
                ),
            },
            "time_end": {
                "type": "string",
                "description": (
                    "用户指定的时间范围结束日期，格式 YYYY-MM-DD；"
                    "「至今」填今天。用户没提时间要求时留空字符串。"
                ),
            },
            "time_label": {
                "type": "string",
                "description": "时间范围的中文描述，如「2024 年至今」；没提时间要求时留空",
            },
            "venue_ranks": {
                "type": "array",
                "items": {"type": "string", "enum": ["A", "B", "C", "preprint"]},
                "description": (
                    "用户指定的会议等级与预印本要求：如「只要 A 会」填 [\"A\"]、"
                    "「A 和 B 会」填 [\"A\",\"B\"]、「只要预印本」填 [\"preprint\"]、"
                    "「A/B 会加预印本」填 [\"A\",\"B\",\"preprint\"]；没提等级时留空数组。"
                    "只填等级时只收这些等级的正式论文；加 \"preprint\" 才收预印本。"
                ),
            },
            "survey_ids": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "要复用的仅搜集清单 id（sv_ 开头，最多 3 份），取自系统给出的清单摘要；"
                    "只有 deep 模式生效，复用时候选池等于清单并集、不重新检索。"
                ),
            },
        },
        "required": ["mode", "topic"],
    },
    handler=propose_run,
    max_output_chars=700,
)

PROPOSE_TOOLS = [PROPOSE_TOOL]
