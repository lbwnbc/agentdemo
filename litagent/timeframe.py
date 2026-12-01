"""候选论文的时间范围：从用户主题里解析年份窗口。

覆盖规则由 venues.keep_candidate 实现：CCF A/B 会论文，或近半年有更新且尚未
正式发表的预印本。用户显式写出时间范围时，该范围同时作用于两类条件；未写出
时不做统一回溯，A/B 会论文按近若干年、预印本按近半年分别判断。
只做确定性解析，不调用模型。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from litagent.venues import AB_RECENT_YEARS, keep_candidate

MAX_YEARS = 20

_RANGE_RE = re.compile(r"(\d{4})\s*(?:-|–|—|~|～|至|到)\s*(\d{4})")
_SINCE_RE = re.compile(
    r"(?:自|从|since|from)\s*(\d{4})|(\d{4})\s*年?\s*(?:以来|之后|以后)",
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

    def keep(self, paper):
        """按覆盖规则判断候选是否纳入；默认窗口只作用在 A/B 会论文上。"""
        return keep_candidate(paper, window=self if self.explicit else None)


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
        year = int(match.group(1) or match.group(2))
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

    return TimeFrame(
        today - timedelta(days=365 * AB_RECENT_YEARS),
        today,
        "A/B 会限近 {} 年、预印本限近半年（默认）".format(AB_RECENT_YEARS),
        False,
    )
