"""把用户请求归一成主题标签，用于清单名与报告名。

用户输入常带“帮我找几篇……的文献”这类指令，直接当标题会显得口语化。
这里只做确定性的轻量清洗：去掉常见指令前缀、检索动词与“的文献/论文”等尾缀，
清洗后仍为空则回退原文。真正的主题边界仍由规划阶段的提示词负责。
"""
from __future__ import annotations

import re

MAX_LABEL = 40

_PREFIXES = (
    "请帮我",
    "帮我",
    "帮忙",
    "麻烦",
    "请",
    "我想",
    "我需要",
    "我想要",
    "想要",
    "能不能",
    "可以",
)

# 仅当动词后面跟了量词/“一下”时才当作指令，避免误伤“检索增强生成……”这类主题。
_VERB_RE = re.compile(
    r"^(?:找|查|检索|搜集|收集|查找|调研|整理|汇总|推荐)"
    r"(?:一下|一些|几篇|几份|若干|点|些许)"
)
_LEAD_RE = re.compile(r"^(?:了解|看看|看一下|聊一聊|说说)")
_TAILS = (
    "的相关文献",
    "的相关论文",
    "相关文献",
    "相关论文",
    "的文献",
    "的论文",
    "的文章",
    "的资料",
    "文献",
    "论文",
    "文章",
    "资料",
)


def topic_label(raw):
    """从用户输入中提取主题短语；失败时返回原文（压缩空白）。"""
    original = " ".join(str(raw or "").split())
    text = original.strip("。！？!?，,；;：: ")

    changed = True
    while changed and text:
        changed = False
        for prefix in _PREFIXES:
            if text.startswith(prefix):
                text = text[len(prefix):].strip("，,。 的")
                changed = True
    text = _VERB_RE.sub("", text).strip("，,。 的")
    text = _LEAD_RE.sub("", text).strip("，,。 的")
    text = re.sub(r"^关于", "", text)

    changed = True
    while changed and text:
        changed = False
        for tail in _TAILS:
            if text.endswith(tail) and len(text) > len(tail):
                text = text[: -len(tail)].rstrip("的 ")
                changed = True

    text = text.strip("，,。 的")
    if len(text) > MAX_LABEL:
        text = text[:MAX_LABEL].rstrip() + "…"
    return text or original


def survey_title(raw):
    """清单名：<主题>文献搜集清单。"""
    label = topic_label(raw)
    return label if label.endswith("清单") else label + "文献搜集清单"


def report_title(raw):
    """报告名：<主题>调研报告。"""
    label = topic_label(raw)
    return label if label.endswith("报告") else label + "调研报告"


def apply_report_title(report, raw):
    """把报告首个一级标题替换成主题名；没有标题则补上。"""
    title = report_title(raw)
    text = (report or "").lstrip()
    lines = text.splitlines()
    if lines and lines[0].startswith("# "):
        lines[0] = "# {}".format(title)
        return "\n".join(lines)
    return "# {}\n\n{}".format(title, text).rstrip() + "\n"
