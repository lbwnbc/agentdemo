"""候选论文的时间范围：从用户主题里解析年份窗口。

覆盖规则由 venues.keep_candidate 实现：CCF A/B 会论文，或近半年有更新且尚未
正式发表的预印本。用户显式写出时间范围时，该范围同时作用于两类条件；未写出
时不做统一回溯，A/B 会论文按近若干年、预印本按近半年分别判断。
时间范围与会议等级优先由模型判断（extract_scope），不可用时退回默认规则。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from litagent.venues import (
    AB_RECENT_YEARS,
    RankScope,
    default_rank_scope,
    keep_candidate,
    rank_scope_from_values,
)

MAX_YEARS = 20

_RANGE_RE = re.compile(r"(\d{4})\s*(?:-|–|—|~|～|至|到)\s*(\d{4})")
# "2024 年至今 / 2024 年以来 / since 2024" 都表示开放区间，不能退化成"仅 2024 全年"
_SINCE_RE = re.compile(
    r"(?:自|从|since|from)\s*(\d{4})"
    r"|(\d{4})\s*年?\s*(?:以来|之后|以后|至今|迄今|起到|起|开始)"
    r"|(\d{4})\s*(?:-|–|—|~|～)\s*(?:至今|现在|now|present)",
    re.IGNORECASE,
)
_LAST_RE = re.compile(
    r"(?:近|最近|近期|过去|仅)\s*(\d+|[一二两三四五六七八九十]+)\s*年(?:内|以内)?"
    r"|(?:last|past|recent)\s+(\d+)\s+years?",
    re.IGNORECASE,
)
_YEAR_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")

_CN_DIGITS = {
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}


def _to_int(raw):
    text = str(raw or "").strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    if "十" in text:
        head, _, tail = text.partition("十")
        tens = _CN_DIGITS.get(head, 1) if head else 1
        ones = _CN_DIGITS.get(tail, 0) if tail else 0
        return tens * 10 + ones
    return _CN_DIGITS.get(text)


@dataclass(frozen=True)
class TimeFrame:
    start: date
    end: date
    label: str
    explicit: bool = False

    def describe(self):
        if not self.explicit:
            return self.label
        return "{}（{} 至 {}）".format(
            self.label, self.start.isoformat(), self.end.isoformat()
        )

    def keep(self, paper, ranks=None):
        """按覆盖规则判断候选是否纳入；默认窗口只作用在 A/B 会论文上。"""
        return keep_candidate(
            paper,
            window=self if self.explicit else None,
            ranks=ranks,
        )


def parse_timeframe(text, now=None):
    """解析主题里的时间范围；未写明时返回默认窗口（仅约束 A/B 会论文）。

    支持 "2020-2023"、"2021 年以来"、"近三年"、"last 5 years" 等写法。
    """
    now = now or datetime.now()
    today = now.date()
    raw = str(text or "")

    match = _RANGE_RE.search(raw)
    if match:
        first, second = sorted((int(match.group(1)), int(match.group(2))))
        start = date(first, 1, 1)
        end = min(date(second, 12, 31), today)
        if start <= end:
            return TimeFrame(start, end, "{}-{}".format(first, second), True)

    match = _SINCE_RE.search(raw)
    if match:
        year = int(next(group for group in match.groups() if group))
        start = date(year, 1, 1)
        if start <= today:
            return TimeFrame(start, today, "{} 年至今".format(year), True)

    match = _LAST_RE.search(raw)
    if match:
        years = _to_int(match.group(1) or match.group(2))
        if years and years > 0:
            years = min(years, MAX_YEARS)
            return TimeFrame(
                today - timedelta(days=365 * years),
                today,
                "近 {} 年".format(years),
                True,
            )

    match = _YEAR_RE.search(raw)
    if match:
        year = int(match.group(1))
        start = date(year, 1, 1)
        end = min(date(year, 12, 31), today)
        if start <= end:
            return TimeFrame(start, end, "{} 年".format(year), True)

    return default_timeframe(now)


DEFAULT_LABEL = "A/B 会近 {} 年 + 预印本近半年（默认）".format(AB_RECENT_YEARS)


def default_timeframe(now=None):
    """用户没有指定范围时的兜底：A/B 会近若干年、预印本近半年。"""
    now = now or datetime.now()
    today = now.date()
    return TimeFrame(
        today - timedelta(days=365 * AB_RECENT_YEARS),
        today,
        DEFAULT_LABEL,
        False,
    )


def frame_from_parts(start=None, end=None, label="", now=None):
    """把模型或前端给的起止日期校验成 TimeFrame；不合法返回 None。

    只接受 YYYY-MM-DD；end 不超过今天，区间不超过 MAX_YEARS 年。
    """
    now = now or datetime.now()
    today = now.date()
    try:
        first = date.fromisoformat(str(start or "").strip())
        last = date.fromisoformat(str(end or "").strip())
    except ValueError:
        return None
    last = min(last, today)
    if first > last:
        return None
    if (last - first).days > 365 * MAX_YEARS:
        return None
    label = " ".join(str(label or "").split())
    if not label:
        label = "{} 至 {}".format(first.isoformat(), last.isoformat())
    return TimeFrame(first, last, label, True)


def timeframe_payload(frame):
    """给前端卡片/接口用的可序列化结构。"""
    frame = frame or default_timeframe()
    return {
        "start": frame.start.isoformat(),
        "end": frame.end.isoformat(),
        "label": frame.label,
        "explicit": bool(frame.explicit),
    }


EXTRACT_PROMPT = """你只负责从研究主题里提取「时间范围」和「会议等级」两个要求，不做其他判断，也不改写主题。

输出一个 JSON 对象，字段：
- explicit: true/false，主题是否明确限定了时间
- start: "YYYY-MM-DD"，未限定时间时为空字符串
- end: "YYYY-MM-DD"，未限定时间时为空字符串
- label: 时间范围的简短中文描述，如「2024 年至今」
- ranks: 会议等级与预印本要求数组，取值 "A"/"B"/"C"/"preprint"；用户没提等级时为空数组
- reason: 一句话依据

判定规则：
1. 只有主题明确写了时间要求才设 explicit=true；没写就 explicit=false，start/end 留空。
2. 「2024年至今」「2024 年以来」「自 2024 起」→ start=2024-01-01，end=今天。
3. 「2024 年」→ 2024-01-01 至 2024-12-31；「2024-2025」→ 2024-01-01 至 2025-12-31。
4. 「近三年」→ 今天往前推 3 年的日期至今天。
5. 「只要 A 会 / 仅 A 类」→ ranks=["A"]；「A 和 B 会」→ ranks=["A","B"]；
   「只要 C 会」→ ranks=["C"]；「只要预印本」→ ranks=["preprint"]；
   「A/B 会加预印本」→ ranks=["A","B","preprint"]；没提等级就留空数组。
6. 只填等级时表示只收这些等级的正式论文，不含预印本；要收预印本必须加 "preprint"。
7. 不要扩大或缩小主题给出的范围，也不要补充主题没写的年份或等级。
只输出 JSON，不要解释、不要代码块。"""


@dataclass(frozen=True)
class Scope:
    """一次调研的检索范围：时间窗口 + 会议等级。"""

    timeframe: TimeFrame
    ranks: RankScope



def _loads_json(text):
    """容忍 ```json 包裹或前后多余文字，取出第一个 JSON 对象。"""
    raw = str(text or "").strip()
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        return json.loads(raw[start : end + 1])
    except ValueError:
        return None


def _frame_from_payload(payload, today):
    """把模型返回的 JSON 转成 TimeFrame；字段不合法时返回 None 交给正则兜底。"""
    if not isinstance(payload, dict):
        return None
    if not payload.get("explicit"):
        return default_timeframe(datetime.combine(today, datetime.min.time()))
    try:
        start = date.fromisoformat(str(payload.get("start") or "").strip())
        end = date.fromisoformat(str(payload.get("end") or "").strip())
    except ValueError:
        return None
    end = min(end, today)
    if start > end:
        return None
    label = " ".join(str(payload.get("label") or "").split())
    if not label:
        label = "{} 至 {}".format(start.isoformat(), end.isoformat())
    return TimeFrame(start, end, label, True)


def extract_scope(client, text, now=None):
    """由模型一次性判断主题的时间范围与会议等级；失败时退回正则与默认等级。

    相比 parse_timeframe 的固定规则，这里能正确处理「2024 年至今」这类
    开放区间，也能识别「只要 A 会」这类等级要求。
    """
    now = now or datetime.now()
    today = now.date()
    try:
        response = client.chat(
            [
                {"role": "system", "content": EXTRACT_PROMPT},
                {
                    "role": "user",
                    "content": "研究主题：{}\n今天是：{}".format(
                        str(text or ""), today.isoformat()
                    ),
                },
            ]
        )
        payload = _loads_json(response.content)
        frame = _frame_from_payload(payload, today)
        if frame is not None:
            ranks = rank_scope_from_values(payload.get("ranks")) or default_rank_scope()
            return Scope(frame, ranks)
    except Exception:
        # 解析失败不应影响主流程：直接使用正则结果（含默认窗口）与默认等级
        pass
    return Scope(parse_timeframe(text, now=now), default_rank_scope())
