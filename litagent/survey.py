"""仅搜集模式（第 11 步）：Plan 出检索式 → 代码逐级检索 → Digest → 写清单。

这个模式不做任何推断：模型只负责把主题拆成检索式，
篇数、去重、排序、摘要截断全部由代码完成，因此模型调用次数与篇数无关。
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime

from litagent.timeframe import parse_timeframe

from litagent.naming import survey_title
from litagent.prompt import load_workflow_prompt
from litagent.publish_check import verify_papers, write_artifacts as write_publish_check
from litagent.search_ladder import digest, normalise_id, plan_query_groups, run_ladder
from litagent.tools.registry import ToolRegistry
from litagent.tools.workflow_tools import StageStore, build_plan_tool
from litagent.venues import classify_paper
from litagent.workspace import session_dir
from litagent.workflow import (
    WorkflowCancelled,
    WorkflowResult,
    _merge_usage,
    _phase,
    _phase_with_meta,
    _run_stage,
)

SURVEY_PLAN_TURNS = 2


def surveys_dir():
    path = session_dir() / "surveys"
    path.mkdir(parents=True, exist_ok=True)
    return path


def new_survey_id(topic):
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return "sv_{}_{}".format(stamp, uuid.uuid4().hex[:6])


def _validate_survey_plan(store):
    if not store.plan:
        return ["还没有调用 submit_plan"]
    queries = [
        str(query).strip()
        for item in store.plan.get("sub_questions") or []
        for query in (item.get("queries") or [])
        if str(query).strip()
    ]
    if not queries:
        return ["子问题里没有任何检索式，仅搜集模式无法开始检索"]
    return []


def read_index(root):
    path = root / "index.json"
    if not path.exists():
        return {"surveys": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"surveys": []}
    if isinstance(data, list):
        return {"surveys": data}
    if not isinstance(data.get("surveys"), list):
        data["surveys"] = []
    return data


def write_papers(path, papers):
    lines = [json.dumps(paper, ensure_ascii=False) for paper in papers]
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def write_index(root, entry):
    index = read_index(root)
    others = [item for item in index["surveys"] if item.get("survey_id") != entry["survey_id"]]
    index["surveys"] = others + [entry]
    (root / "index.json").write_text(
        json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _read_papers(path):
    papers = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            paper = json.loads(line)
        except ValueError:
            continue
        if isinstance(paper, dict) and normalise_id(paper.get("arxiv_id")):
            papers.append(paper)
    return papers


def load_survey_papers(survey_ids, target_min=None, root=None):
    """读取 1–3 份清单的并集（第 13 步），按 arXiv ID 去重。

    返回 (papers, provenance)；provenance 的 status 为 imported，
    并集篇数低于 target_min 时改为 partial 且带 shortfall——按设计不补检。
    """
    root = root or surveys_dir()
    index = read_index(root)
    known = {
        item.get("survey_id"): item
        for item in index["surveys"]
        if item.get("survey_id")
    }

    ids = []
    for raw in survey_ids or []:
        survey_id = str(raw).strip()
        if survey_id and survey_id not in ids:
            ids.append(survey_id)
    if not ids:
        raise ValueError("没有指定要导入的清单")
    if len(ids) > 3:
        raise ValueError("一次最多导入 3 份清单，当前给了 {} 份".format(len(ids)))

    merged = {}
    order = []
    sources = []
    for survey_id in ids:
        entry = known.get(survey_id)
        if entry is None:
            raise ValueError(
                "清单 {} 不存在，请检查 {}".format(survey_id, root / "index.json")
            )
        if entry.get("status") not in ("done", "partial"):
            raise ValueError(
                "清单 {} 状态为 {}，无法导入".format(survey_id, entry.get("status"))
            )
        path = root / survey_id / "papers.jsonl"
        if not path.exists():
            raise ValueError("清单 {} 缺少 papers.jsonl".format(survey_id))
        papers = _read_papers(path)
        sources.append(
            {
                "survey_id": survey_id,
                "topic": entry.get("topic"),
                "status": entry.get("status"),
                "count": len(papers),
            }
        )
        for paper in papers:
            key = normalise_id(paper.get("arxiv_id"))
            record = merged.get(key)
            if record is None:
                record = dict(paper)
                record["arxiv_id"] = key
                record["matched_queries"] = list(paper.get("matched_queries") or [])
                record["from_surveys"] = [survey_id]
                merged[key] = record
                order.append(key)
            else:
                for query in paper.get("matched_queries") or []:
                    if query not in record["matched_queries"]:
                        record["matched_queries"].append(query)
                if survey_id not in record["from_surveys"]:
                    record["from_surveys"].append(survey_id)

    papers = digest([merged[key] for key in order])
    for paper in papers:
        classify_paper(paper)
    provenance = {
        "status": "imported",
        "source": "survey",
        "count": len(papers),
        "shortfall": 0,
        "max_level": None,
        "queries": [],
        "levels": [],
        "errors": [],
        "survey_ids": ids,
        "sources": sources,
    }
    if target_min and len(papers) < target_min:
        provenance["status"] = "partial"
        provenance["shortfall"] = int(target_min) - len(papers)
    return papers, provenance


def run_survey(
    client,
    registry,
    spec,
    on_event=None,
    on_phase=None,
    should_stop=None,
    on_progress=None,
):
    """执行仅搜集流程，返回带 survey 字段的 WorkflowResult。

    用户手动停止时：已经检索到的论文按「正常完成」归档（status=done，
    另记 stopped=true）；如果一篇都还没检索到，则直接取消、不写清单。
    """
    on_phase = _phase_with_meta(on_phase, spec)
    root = surveys_dir()
    survey_id = new_survey_id(spec.topic)
    target = root / survey_id
    target.mkdir(parents=True, exist_ok=True)

    store = StageStore()
    result = WorkflowResult(
        topic=spec.topic,
        mode=spec.mode,
        level=spec.level,
        target_min=spec.target_min,
        target_max=spec.target_max,
        read_k=spec.read_k,
    )

    def persist(extra_usage=None, extra_steps=0):
        """阶段结束即落盘用量，失败或中断时也保住已消耗的 token。"""
        usage = dict(result.usage or {})
        _merge_usage(usage, extra_usage or {})
        (target / "usage.json").write_text(
            json.dumps(usage, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    # 1) Plan：只产出检索式
    plan_registry = ToolRegistry()
    plan_registry.register(build_plan_tool(store))
    _phase(on_phase, "plan", "start")
    steps, usage = _run_stage(
        client,
        plan_registry,
        "plan",
        load_workflow_prompt("survey_plan"),
        "研究主题：{}\n\n本轮目标：{}".format(spec.topic, spec.describe()),
        lambda: _validate_survey_plan(store),
        SURVEY_PLAN_TURNS,
        on_event,
        on_phase,
        should_stop=should_stop,
        on_failure=persist,
    )
    result.stages.append({"name": "plan", "steps": steps, "usage": usage})
    _merge_usage(result.usage, usage)
    persist()
    result.plan = store.plan
    query_groups = plan_query_groups(store.plan)
    queries = [query for group in query_groups for query in group]

    # 2) 检索 + 逐级放宽（纯代码，不消耗模型额度）
    _phase(on_phase, "collect", "start", queries=len(queries))
    window = spec.timeframe or parse_timeframe(spec.topic)
    rank_ranks = (
        spec.ranks.ranks
        if spec.ranks is not None and spec.ranks.explicit
        else None
    )
    papers, provenance = run_ladder(
        query_groups,
        spec.target_min,
        spec.target_max,
        should_stop=should_stop,
        keep=lambda paper: window.keep(paper, ranks=rank_ranks),
        on_progress=on_progress,
    )
    raw_papers = [dict(paper) for paper in papers]
    publish_summary = None
    all_papers = papers
    if papers:
        papers, publish_summary = verify_papers(
            all_papers,
            on_progress=on_progress,
            should_stop=should_stop,
        )
        result.publish_check = publish_summary
        provenance["raw_count"] = publish_summary["raw_count"]
        provenance["publish_check"] = publish_summary
        provenance["count"] = len(papers)
        if publish_summary.get("stopped"):
            provenance["stopped"] = True
        if provenance.get("stopped"):
            provenance["status"] = "done"
            provenance["shortfall"] = 0
        elif len(papers) < spec.target_min:
            provenance["status"] = "partial"
            provenance["shortfall"] = spec.target_min - len(papers)
        else:
            provenance["status"] = "done"
            provenance["shortfall"] = 0
    else:
        provenance["raw_count"] = len(papers)

    stopped = bool(provenance.get("stopped"))
    if stopped and not papers:
        _phase(on_phase, "collect", "stopped", count=0)
        usage_path = target / "usage.json"
        if usage_path.exists():
            usage_path.unlink()
        try:
            target.rmdir()
        except OSError:
            pass
        raise WorkflowCancelled("collect")

    if publish_summary is not None:
        write_papers(target / "papers_raw.jsonl", raw_papers)

    if provenance["status"] == "partial":
        problems = [
            "OpenAlex/comment 核验后保留 {} 篇，低于档位下限 {} 篇（已走完 {}）".format(
                provenance["count"], spec.target_min, provenance["max_level"]
            )
        ]
        if publish_summary and publish_summary.get("dropped"):
            problems.append(
                "共剔除 {} 篇未确认已发表的论文（原始 {} 篇）".format(
                    publish_summary["dropped"], publish_summary["raw_count"]
                )
            )
        _phase(
            on_phase,
            "collect",
            "degraded",
            count=provenance["count"],
            raw_count=provenance.get("raw_count"),
            shortfall=provenance["shortfall"],
            max_level=provenance["max_level"],
            publish_check=publish_summary,
            problems=problems,
        )
    else:
        _phase(
            on_phase,
            "collect",
            "stopped" if stopped else "done",
            count=provenance["count"],
            raw_count=provenance.get("raw_count"),
            steps=0,
            usage={},
            max_level=provenance["max_level"],
            publish_check=publish_summary,
        )
    result.stages.append({"name": "collect", "steps": 0, "usage": {}})
    if publish_summary is not None:
        result.stages.append(
            {"name": "publish_check", "steps": 0, "usage": {}}
        )

    # 3) Digest：清单落盘 + 注册表（停止时按已完成成果归档）
    papers_path = target / "papers.jsonl"
    write_papers(papers_path, papers)
    if publish_summary is not None:
        write_publish_check(target, all_papers, publish_summary)
    entry = {
        "survey_id": survey_id,
        "topic": spec.topic,
        "title": survey_title(spec.topic),
        "mode": spec.mode,
        "level": spec.level,
        "count": len(papers),
        "raw_count": provenance.get("raw_count", len(papers)),
        "status": "done" if stopped else provenance["status"],
        "shortfall": 0 if stopped else provenance["shortfall"],
        "stopped": stopped,
        "target_min": spec.target_min,
        "target_max": spec.target_max,
        "max_level": provenance["max_level"],
        "queries": queries,
        "levels": provenance["levels"],
        "errors": provenance["errors"],
        "filtered": provenance.get("filtered", 0),
        "publish_check": publish_summary,
        "usage": result.usage,
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }
    write_index(root, entry)
    persist()

    result.survey = entry
    result.paths = {
        "survey_id": survey_id,
        "papers": str(papers_path),
        "index": str(root / "index.json"),
    }
    if publish_summary is not None:
        result.paths["papers_raw"] = str(target / "papers_raw.jsonl")
        result.paths["publish_check"] = str(target / "publish_check.jsonl")
        result.paths["publish_check_summary"] = str(target / "publish_check.json")
    return result
