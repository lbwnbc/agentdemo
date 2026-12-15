"""研究工作流编排（第 8 步）：Plan → Collect → Synthesize。

与自由模式的 Agent Loop 不同，这里把"想做什么"和"怎么做"分开：

- Plan：拆子问题、生成检索式，产物 plan.json；
- Collect：检索 + 按需精读 + 提交证据卡，产物 evidence.jsonl；
- Synthesize：先出大纲 outline.md，再写报告 report.md，最后做引用校验。

每个阶段的产物都由"提交工具"写入 StageStore，而不是解析模型自由文本，
因此阶段之间传递的是结构化数据，报告里的 [eN] 也能直接回溯到证据卡。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from datetime import datetime

from litagent.agent import run_loop
from litagent.context import current_run
from litagent.naming import apply_report_title
from litagent.prompt import load_workflow_prompt
from litagent.publish_check import (
    has_coverage as has_publish_coverage,
    load_summary as load_publish_summary,
    verify_papers,
    write_artifacts as write_publish_check,
)
from litagent.run_spec import RunSpec, resolve
from litagent.search_ladder import normalise_id, plan_query_groups, run_ladder
from litagent.select import select_top_k
from litagent.tools.registry import ToolRegistry
from litagent.tools.workflow_tools import (
    StageStore,
    build_outline_tool,
    build_plan_tool,
    build_report_tool,
)
from litagent.timeframe import extract_scope
from litagent.venues import appendix_markdown
from litagent.workspace import session_dir

PLAN_TURNS = 2
SYNTHESIS_TURNS = 2

EVIDENCE_REF = re.compile(r"\[e(\d+)\]")
ARXIV_REF = re.compile(r"arXiv:\s*(\d{4}\.\d{4,5})(?:v\d+)?", re.IGNORECASE)
DOI_REF = re.compile(r"10\.\d{4,}/[^\s，。；、）)\]】*`|<>]+")


class WorkflowError(Exception):
    """某个阶段连续两次没有产出结构化结果。"""


class WorkflowCancelled(Exception):
    """用户手动停止：已完成的阶段产物保留，当前阶段中途的产物丢弃。"""

    def __init__(self, phase):
        self.phase = phase
        super().__init__("已在 {} 阶段手动停止".format(phase))


def _discard_stage_files(target, name):
    """停止时清理当前阶段写了一半的文件，避免留下半成品。"""
    files = {
        "plan": ("plan.json",),
        "collect": (
            "candidates.jsonl",
            "candidates_raw.jsonl",
            "selected.json",
            "evidence.jsonl",
            "publish_check.jsonl",
            "publish_check.json",
        ),
        "outline": ("outline.md",),
        "report": ("report.md",),
    }.get(name, ())
    for filename in files:
        path = target / filename
        if path.exists():
            path.unlink()


@dataclass
class WorkflowResult:
    topic: str
    mode: str = "deep"
    level: str = "low"
    target_min: int = 10
    target_max: int = 15
    read_k: int = 8
    plan: dict = None
    evidence: list = field(default_factory=list)
    outline: str = ""
    report: str = ""
    issues: list = field(default_factory=list)
    usage: dict = field(default_factory=dict)
    paths: dict = field(default_factory=dict)
    stages: list = field(default_factory=list)
    survey: dict = None
    publish_check: dict = None
    partial: dict = None


def workflow_dir():
    """有 run 上下文时写入 <session>/runs/<run_id>/workflow，否则沿用旧目录。"""
    run_id = current_run()
    if run_id:
        path = session_dir() / "runs" / run_id / "workflow"
    else:
        path = session_dir() / "workflow"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _normalise_arxiv_id(value):
    return re.sub(r"v\d+$", "", str(value or "").strip().lower())


def _normalise_doi(value):
    return str(value or "").strip().rstrip(".,;:）)]】*`").lower()


def validate_citations(report, evidence):
    """检查报告里的证据 id、arXiv 号、DOI 是否都能回溯到可引用的证据库。

    只有全文级证据（source=fulltext，缺省视为 fulltext）可被引用；
    摘要级证据只作背景，不允许出现在报告引用里。
    """
    issues = []
    citable = [
        record
        for record in evidence
        if str(record.get("source") or "fulltext") == "fulltext"
    ]
    known_ids = set(record["id"] for record in citable)

    used_ids = ["e{}".format(raw) for raw in EVIDENCE_REF.findall(report)]
    for evidence_id in used_ids:
        if evidence_id not in known_ids:
            issues.append("引用了不存在的证据 id [{}]".format(evidence_id))
    if citable and not used_ids:
        issues.append("报告没有任何 [eN] 证据引用，无法回溯")

    known_arxiv = set(_normalise_arxiv_id(record["arxiv_id"]) for record in citable)
    for found in ARXIV_REF.findall(report):
        if _normalise_arxiv_id(found) not in known_arxiv:
            issues.append(
                "引用了证据库之外的 arXiv 号 {}，请先补交证据卡或删除该引用".format(found)
            )

    known_dois = set(
        _normalise_doi(record.get("doi")) for record in citable if record.get("doi")
    )
    for found in DOI_REF.findall(report):
        if _normalise_doi(found) not in known_dois:
            issues.append("引用了证据库之外的 DOI {}".format(found))

    return issues


def _sub_question_covered(card_text, sub_id, question):
    """证据卡的 sub_question 字段填子问题 id 或问题原文都算覆盖。"""
    card_text = " ".join(str(card_text or "").split()).lower()
    if not card_text:
        return False
    sub_id = str(sub_id or "").strip().lower()
    if sub_id and sub_id in card_text:
        return True
    snippet = " ".join(str(question or "").split()).lower()[:12]
    return bool(snippet) and snippet in card_text


def _validate_collect(store, plan, target_min, papers=None):
    """Collect 阶段校验：论文数、子问题覆盖、证据总量都是硬约束。

    papers 传可计入的 arXiv 号集合（精读后只统计全文级证据）；缺省统计全部。
    """
    if not store.evidence:
        return ["还没有调用 submit_evidence"]

    problems = []
    if papers is None:
        records = list(store.evidence)
        papers = set(normalise_id(record["arxiv_id"]) for record in records) - {""}
    else:
        papers = set(papers)
        records = [
            record
            for record in store.evidence
            if normalise_id(record["arxiv_id"]) in papers
        ]
    if len(papers) < target_min:
        problems.append(
            "证据库只覆盖 {} 篇论文，要求至少 {} 篇不同论文（按 arXiv 编号去重，"
            "同一篇的多条证据只算一篇）".format(len(papers), target_min)
        )

    sub_questions = (plan or {}).get("sub_questions") or []
    if sub_questions:
        cards = [record.get("sub_question") for record in records]
        uncovered = []
        for sub in sub_questions:
            sub_id = sub.get("id")
            question = sub.get("question")
            if not any(_sub_question_covered(card, sub_id, question) for card in cards):
                uncovered.append(sub_id or question)
        if uncovered:
            problems.append(
                "子问题 {} 没有任何证据卡，请补充对应证据（sub_question 填子问题 id）".format(
                    "、".join(str(item) for item in uncovered)
                )
            )

        floor = 2 * len(sub_questions)
        if len(records) < floor:
            problems.append(
                "证据卡共 {} 条，要求至少 {} 条（每个子问题约 2 条起步，目标 10-16 条）".format(
                    len(records), floor
                )
            )
    return problems


def _allowed_failures(total):
    """精读允许失败篇数：不超过选中篇数的 1/3；单篇时零容忍。"""
    return max(1, total // 3) if total > 1 else 0


def _resume_collect_problems(target, store):
    """恢复会话时校验已落盘证据；不合格则清空，让 Collect 重新跑。

    没有 selected.json（老版本产物）时无法对照，放行交给后续流程。
    """
    selected = _read_json(target / "selected.json", []) or []
    if not selected:
        return []
    fulltext_ids = {
        normalise_id(record["arxiv_id"])
        for record in store.evidence
        if record.get("source", "fulltext") == "fulltext"
    }
    required = max(1, (len(selected) + 1) // 2)
    return _validate_collect(store, store.plan, required, papers=fulltext_ids)


def _merge_usage(total, usage):
    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        total[key] = total.get(key, 0) + (usage or {}).get(key, 0)
    return total


def _phase(on_phase, name, status, **info):
    if on_phase is not None:
        on_phase(name, status, info)


def _phase_with_meta(on_phase, spec):
    """给每个阶段事件附上档位信息，日志与 Web 都据此展示本轮参数。"""
    if on_phase is None:
        return None

    def wrapper(name, status, info):
        payload = dict(info or {})
        payload.setdefault("mode", spec.mode)
        payload.setdefault("level", spec.level)
        payload.setdefault("target_min", spec.target_min)
        on_phase(name, status, payload)

    return wrapper


def _evidence_text(evidence, fulltext_only=False):
    records = evidence
    if fulltext_only:
        records = [
            record
            for record in evidence
            if str(record.get("source") or "fulltext") == "fulltext"
        ]
    return "\n".join(json.dumps(record, ensure_ascii=False) for record in records)


def _write_jsonl(path, records):
    lines = [json.dumps(record, ensure_ascii=False) for record in records]
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def _write_usage(target, result, base=None, extra_usage=None, extra_steps=0):
    """落盘本轮用量，供 Web 读取历史会话的 token 统计。

    base 是运行开始时的历史累计，重复调用不会重复累加；
    extra_usage/extra_steps 用于失败或中断阶段未并入 result 的消耗。
    """
    base = base or {}
    usage = dict(result.usage or {})
    _merge_usage(usage, extra_usage or {})
    payload = {
        "mode": result.mode,
        "level": result.level,
        "topic": result.topic,
        "prompt_tokens": int(base.get("prompt_tokens") or 0)
        + int(usage.get("prompt_tokens") or 0),
        "completion_tokens": int(base.get("completion_tokens") or 0)
        + int(usage.get("completion_tokens") or 0),
        "total_tokens": int(base.get("total_tokens") or 0)
        + int(usage.get("total_tokens") or 0),
        "steps": int(base.get("steps") or 0)
        + sum(int(stage.get("steps") or 0) for stage in result.stages)
        + int(extra_steps or 0),
        "finished_at": datetime.now().isoformat(timespec="seconds"),
    }
    path = target / "usage.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _read_json(path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return default


def _read_jsonl(path):
    if not path.exists():
        return []
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("id"):
            records.append(record)
    return records


def _read_text(path):
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8").strip()


def _candidate_source(spec, provenance=None):
    """候选池来源（第 13 步）：写进 plan.json，便于审计本轮是检索还是导入清单。"""
    if spec.survey_ids:
        data = {"type": "survey", "survey_ids": list(spec.survey_ids)}
        if provenance:
            data["count"] = provenance.get("count")
            data["status"] = provenance.get("status")
            data["sources"] = provenance.get("sources") or []
            if provenance.get("raw_count") is not None:
                data["raw_count"] = provenance.get("raw_count")
            if provenance.get("publish_check") is not None:
                data["publish_check"] = provenance.get("publish_check")
        return data
    data = {"type": "search"}
    if provenance:
        data["count"] = provenance.get("count")
        data["status"] = provenance.get("status")
        data["max_level"] = provenance.get("max_level")
        if provenance.get("raw_count") is not None:
            data["raw_count"] = provenance.get("raw_count")
        if provenance.get("publish_check") is not None:
            data["publish_check"] = provenance.get("publish_check")
    return data


def _write_plan(target, plan):
    (target / "plan.json").write_text(
        json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _retry_message(name, problems):
    lines = ["你还没有完成 {} 阶段，原因：".format(name)]
    lines.extend("- {}".format(problem) for problem in problems)
    lines.append("请按系统提示修正后重新提交。")
    return "\n".join(lines)


def _run_stage(
    client,
    registry,
    name,
    system_prompt,
    user_prompt,
    validator,
    max_turns,
    on_event,
    on_phase,
    attempts=2,
    should_stop=None,
    on_failure=None,
):
    """跑一个阶段；validator 返回问题列表，空列表表示产物合格。"""
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    usage_total = {}
    steps_total = 0
    problems = ["未提交产物"]

    for attempt in range(1, attempts + 1):
        result = run_loop(
            client,
            registry,
            messages,
            max_turns=max_turns,
            on_event=on_event,
            should_stop=should_stop,
        )
        steps_total += result.steps
        _merge_usage(usage_total, result.usage)

        if result.stop_reason == "interrupted":
            _phase(on_phase, name, "stopped")
            if on_failure is not None:
                on_failure(usage_total, steps_total)
            raise WorkflowCancelled(name)

        problems = validator()
        if not problems:
            _phase(
                on_phase,
                name,
                "done",
                attempt=attempt,
                steps=steps_total,
                usage=usage_total,
            )
            return steps_total, usage_total

        _phase(on_phase, name, "retry", attempt=attempt, problems=problems)
        messages.append({"role": "user", "content": _retry_message(name, problems)})

    _phase(on_phase, name, "failed", problems=problems)
    if on_failure is not None:
        on_failure(usage_total, steps_total)
    raise WorkflowError(
        "阶段 {} 连续 {} 次没有产出合格结果：{}".format(
            name, attempts, "；".join(problems)
        )
    )


def _run_report_stage(
    client,
    registry,
    store,
    system_prompt,
    user_prompt,
    on_event,
    on_phase,
    attempts=2,
    should_stop=None,
    on_failure=None,
):
    """报告阶段允许降级：两次校验都失败时保留报告并把问题写进文件。"""
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    usage_total = {}
    steps_total = 0
    issues = []

    for attempt in range(1, attempts + 1):
        result = run_loop(
            client,
            registry,
            messages,
            max_turns=SYNTHESIS_TURNS,
            on_event=on_event,
            should_stop=should_stop,
        )
        steps_total += result.steps
        _merge_usage(usage_total, result.usage)

        if result.stop_reason == "interrupted":
            _phase(on_phase, "report", "stopped")
            if on_failure is not None:
                on_failure(usage_total, steps_total)
            raise WorkflowCancelled("report")

        if not store.report:
            issues = ["未提交报告"]
        else:
            issues = validate_citations(store.report, store.evidence)
            if not issues:
                _phase(
                    on_phase,
                    "report",
                    "done",
                    attempt=attempt,
                    steps=steps_total,
                    usage=usage_total,
                )
                return steps_total, usage_total, []

        _phase(on_phase, "report", "retry", attempt=attempt, problems=issues)
        messages.append(
            {"role": "user", "content": _retry_message("report", issues)}
        )

    _phase(on_phase, "report", "degraded", problems=issues)
    return steps_total, usage_total, issues


def run_workflow(
    client,
    registry,
    spec,
    on_event=None,
    on_phase=None,
    resume=False,
    should_stop=None,
    on_progress=None,
):
    """执行一次完整的三阶段调研，产物写入 workspace/<session>/workflow/。

    spec 传 RunSpec，或直接传主题字符串（等价于 deep/low）。
    resume=True 时读取已落盘的 plan.json / evidence.jsonl / outline.md，
    跳过对应阶段，用于阶段失败后接着跑而不重烧 token。
    should_stop 是用户手动停止的判定函数：一旦为真，已完成阶段的产物保留，
    当前阶段中途的产物丢弃（见 _discard_stage_files）。
    """
    if not isinstance(spec, RunSpec):
        spec = resolve(spec)
    # 时间范围与会议等级优先用建议卡片里模型判断的结果；缺失的才在这里
    # 用一次模型调用补齐（正则/默认等级兜底），避免「2024 年至今」被误判。
    if spec.timeframe is None or spec.ranks is None:
        scope = extract_scope(client, spec.topic)
        spec = replace(
            spec,
            timeframe=spec.timeframe or scope.timeframe,
            ranks=spec.ranks or scope.ranks,
        )
    if spec.mode == "survey":
        from litagent.survey import run_survey

        return run_survey(
            client,
            registry,
            spec,
            on_event=on_event,
            on_phase=on_phase,
            should_stop=should_stop,
            on_progress=on_progress,
        )
    on_phase = _phase_with_meta(on_phase, spec)

    def stop_now(name):
        if should_stop is not None and should_stop():
            _phase(on_phase, name, "stopped")
            raise WorkflowCancelled(name)

    # 清单导入（第 13 步）：候选池在 Plan 之前就确定，清单无效时立即失败。
    imported = None
    if spec.survey_ids:
        from litagent.survey import load_survey_papers

        imported = load_survey_papers(spec.survey_ids, spec.target_min)

    topic = spec.topic
    store = StageStore()
    result = WorkflowResult(
        topic=topic,
        mode=spec.mode,
        level=spec.level,
        target_min=spec.target_min,
        target_max=spec.target_max,
        read_k=spec.read_k,
    )
    target = workflow_dir()
    if not resume:
        for filename in (
            "plan.json",
            "candidates.jsonl",
            "candidates_raw.jsonl",
            "selected.json",
            "evidence.jsonl",
            "publish_check.jsonl",
            "publish_check.json",
            "outline.md",
            "report.md",
            "usage.json",
        ):
            stale = target / filename
            if stale.exists():
                stale.unlink()
    else:
        store.plan = _read_json(target / "plan.json", None)
        store.evidence = _read_jsonl(target / "evidence.jsonl")
        store.outline = _read_text(target / "outline.md") or None

    # 运行开始时记下历史累计；之后每个阶段结束都落盘一次，失败或中断也能保住
    # 已消耗的 token（重复调用不会重复累加）。
    base_usage = _read_json(target / "usage.json", {}) or {}

    def persist(extra_usage=None, extra_steps=0):
        _write_usage(target, result, base_usage, extra_usage, extra_steps)

    # 1) Plan
    stop_now("plan")
    if store.plan:
        _phase(on_phase, "plan", "skipped")
        result.stages.append({"name": "plan", "steps": 0, "usage": {}})
    else:
        plan_registry = ToolRegistry()
        plan_registry.register(build_plan_tool(store))
        _phase(on_phase, "plan", "start")
        steps, usage = _run_stage(
            client,
            plan_registry,
            "plan",
            load_workflow_prompt("plan"),
            "研究主题：{}\n\n本轮要求：{}".format(topic, spec.describe()),
            lambda: [] if store.plan else ["还没有调用 submit_plan"],
            PLAN_TURNS,
            on_event,
            on_phase,
            should_stop=should_stop,
            on_failure=persist,
        )
        result.stages.append({"name": "plan", "steps": steps, "usage": usage})
        _merge_usage(result.usage, usage)
        persist()
    result.plan = store.plan
    if isinstance(store.plan, dict):
        store.plan["candidate_source"] = _candidate_source(spec)
        _write_plan(target, store.plan)

    # 2) Collect（deep：候选集 → Select Top-K → 逐篇精读）
    stop_now("collect")
    candidates_path = target / "candidates.jsonl"
    selected_path = target / "selected.json"
    publish_summary = None
    if store.evidence:
        resumed_problems = _resume_collect_problems(target, store)
        if resumed_problems:
            _phase(
                on_phase,
                "collect",
                "retry",
                attempt=0,
                problems=["复用产物未通过校验，重新检索："] + resumed_problems,
            )
            store.evidence = []
            stale_evidence = target / "evidence.jsonl"
            if stale_evidence.exists():
                stale_evidence.unlink()
    if store.evidence:
        _phase(on_phase, "collect", "skipped", count=len(store.evidence))
        result.stages.append({"name": "collect", "steps": 0, "usage": {}})
    else:
        from litagent.deep_read import read_papers

        _phase(on_phase, "collect", "start", read_k=spec.read_k)
        publish_summary = None
        if imported is not None:
            # 导入模式：候选池来自清单并集，不检索、不补检；随后仍做发表核验。
            candidates, provenance = imported
        else:
            candidates = _read_jsonl(candidates_path) if resume else []
            if candidates:
                provenance = {"status": "resumed", "count": len(candidates)}
            else:
                window = spec.timeframe
                rank_ranks = (
                    spec.ranks.ranks
                    if spec.ranks is not None and spec.ranks.explicit
                    else None
                )
                candidates, provenance = run_ladder(
                    plan_query_groups(store.plan),
                    spec.target_min,
                    spec.target_max,
                    should_stop=should_stop,
                    keep=lambda paper: window.keep(paper, ranks=rank_ranks),
                    on_progress=on_progress,
                )
                if provenance.get("stopped"):
                    _phase(on_phase, "collect", "stopped")
                    _discard_stage_files(target, "collect")
                    raise WorkflowCancelled("collect")

        reuse_existing = bool(
            resume and candidates and has_publish_coverage(candidates)
        )
        if reuse_existing:
            # 续跑时 candidates.jsonl 已经是核验后的保留列表，不再重复请求 OpenAlex。
            publish_summary = load_publish_summary(target / "publish_check.json") or {}
            result.publish_check = publish_summary
            result.stages.append({"name": "publish_check", "steps": 0, "usage": {}})
            _write_jsonl(candidates_path, candidates)
        else:
            all_candidates = candidates
            raw_candidates = [dict(paper) for paper in candidates]
            _write_jsonl(target / "candidates_raw.jsonl", raw_candidates)
            candidates, publish_summary = verify_papers(
                all_candidates,
                on_progress=on_progress,
                should_stop=should_stop,
            )
            _write_jsonl(candidates_path, candidates)
            result.publish_check = publish_summary
            result.stages.append({"name": "publish_check", "steps": 0, "usage": {}})
            write_publish_check(target, all_candidates, publish_summary)
            persist()

        if publish_summary.get("stopped"):
            _phase(on_phase, "collect", "stopped")
            _discard_stage_files(target, "collect")
            raise WorkflowCancelled("collect")

        provenance["raw_count"] = publish_summary.get(
            "raw_count", provenance.get("count")
        )
        provenance["publish_check"] = publish_summary
        provenance["count"] = len(candidates)
        if len(candidates) < spec.target_min:
            provenance["status"] = "partial"
            provenance["shortfall"] = spec.target_min - len(candidates)
        else:
            provenance["status"] = "done"
            provenance["shortfall"] = 0

        if provenance.get("status") == "partial":
            result.partial = {
                "source": (
                    "publish_check"
                    if publish_summary and publish_summary.get("dropped")
                    else ("survey" if spec.survey_ids else "search")
                ),
                "candidate_count": provenance["count"],
                "target_min": spec.target_min,
                "shortfall": provenance["shortfall"],
                "survey_ids": list(spec.survey_ids),
                "publish_check": publish_summary,
            }
        if isinstance(store.plan, dict):
            store.plan["candidate_source"] = _candidate_source(spec, provenance)
            _write_plan(target, store.plan)

        selected = _read_json(selected_path, []) if resume else []
        if not selected:
            selected = select_top_k(candidates, store.plan, spec.read_k)
            selected_path.write_text(
                json.dumps(selected, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        if not selected:
            _phase(
                on_phase,
                "collect",
                "failed",
                problems=["候选集为空，没有可精读的论文"],
            )
            raise WorkflowError("候选集为空，没有可精读的论文；请检查检索式或网络")

        outcome = read_papers(
            client,
            registry,
            selected,
            store.plan,
            store,
            on_event,
            on_phase,
            should_stop=should_stop,
        )
        if outcome.get("stopped"):
            _phase(on_phase, "collect", "stopped")
            persist(outcome["usage"], outcome["steps"])
            _discard_stage_files(target, "collect")
            raise WorkflowCancelled("collect")
        result.stages.append(
            {
                "name": "collect",
                "steps": outcome["steps"],
                "usage": outcome["usage"],
                "candidates": provenance.get("count"),
                "raw_candidates": provenance.get("raw_count"),
                "selected": [paper["arxiv_id"] for paper in selected],
                "failed": outcome["failed"],
                "publish_check": publish_summary,
            }
        )
        _merge_usage(result.usage, outcome["usage"])
        persist()

        fulltext_ids = {
            normalise_id(record["arxiv_id"])
            for record in store.evidence
            if record.get("source", "fulltext") == "fulltext"
        }
        # 单篇精读失败不终止整轮：失败篇数不超过 1/3 时降级继续，
        # 失败篇目没有证据卡，自然退出大纲与报告；超过阈值才判失败。
        allowed_failures = _allowed_failures(len(selected))
        failed = list(outcome["failed"])
        required_fulltext = max(1, (len(selected) + 1) // 2)
        problems = []
        if len(failed) > allowed_failures:
            problems.append(
                "精读失败 {}/{} 篇，超过允许的 {} 篇：{}".format(
                    len(failed), len(selected), allowed_failures, "、".join(failed)
                )
            )
        if len(fulltext_ids) < required_fulltext:
            problems.append(
                "可引用（全文级）证据只覆盖 {} 篇，要求至少 {} 篇（本轮选中 {} 篇）".format(
                    len(fulltext_ids), required_fulltext, len(selected)
                )
            )
        # 失败篇目没有证据卡，证据库覆盖数按实际成功的篇数校验。
        expected_papers = max(0, len(selected) - len(failed))
        problems.extend(_validate_collect(store, store.plan, expected_papers))
        if problems:
            _phase(on_phase, "collect", "failed", problems=problems)
            raise WorkflowError(
                "精读完成度不足：{}".format("；".join(problems))
            )

        degraded = bool(failed or outcome["abstract"] or result.partial)
        degraded_problems = []
        if failed:
            degraded_problems.append(
                "{} 篇精读失败已排除：{}".format(len(failed), "、".join(failed))
            )
        _phase(
            on_phase,
            "collect",
            "degraded" if degraded else "done",
            count=len(fulltext_ids),
            candidates=provenance.get("count"),
            raw_candidates=provenance.get("raw_count"),
            selected=len(selected),
            failed=failed,
            abstract=outcome["abstract"],
            partial=result.partial,
            publish_check=publish_summary,
            problems=degraded_problems,
            steps=outcome["steps"],
            usage=outcome["usage"],
        )
        _write_jsonl(target / "evidence.jsonl", store.evidence)
    result.evidence = list(store.evidence)

    # 3) Synthesize：大纲
    stop_now("outline")
    if store.outline:
        _phase(on_phase, "outline", "skipped")
        result.stages.append({"name": "outline", "steps": 0, "usage": {}})
    else:
        outline_registry = ToolRegistry()
        outline_registry.register(build_outline_tool(store))
        _phase(on_phase, "outline", "start")
        outline_prompt = "{}\n\n计划：\n{}\n\n证据库（仅全文级）：\n{}".format(
            load_workflow_prompt("outline"),
            json.dumps(store.plan, ensure_ascii=False, indent=2),
            _evidence_text(store.evidence, fulltext_only=True),
        )
        steps, usage = _run_stage(
            client,
            outline_registry,
            "outline",
            outline_prompt,
            "请基于计划与证据库提交综述大纲。",
            lambda: [] if store.outline else ["还没有调用 submit_outline"],
            SYNTHESIS_TURNS,
            on_event,
            on_phase,
            should_stop=should_stop,
            on_failure=persist,
        )
        result.stages.append({"name": "outline", "steps": steps, "usage": usage})
        _merge_usage(result.usage, usage)
        (target / "outline.md").write_text(store.outline, encoding="utf-8")
        persist()
    result.outline = store.outline

    # 3) Synthesize：报告 + 引用校验
    stop_now("report")
    report_registry = ToolRegistry()
    report_registry.register(build_report_tool(store))
    _phase(on_phase, "report", "start")
    report_prompt = "{}\n\n计划：\n{}\n\n大纲：\n{}\n\n证据库（仅全文级）：\n{}".format(
        load_workflow_prompt("report"),
        json.dumps(store.plan, ensure_ascii=False, indent=2),
        store.outline,
        _evidence_text(store.evidence, fulltext_only=True),
    )
    steps, usage, issues = _run_report_stage(
        client,
        report_registry,
        store,
        report_prompt,
        "请基于大纲与证据库提交最终报告。",
        on_event,
        on_phase,
        should_stop=should_stop,
        on_failure=persist,
    )
    result.issues = issues
    result.report = apply_report_title(store.report or "", topic)
    if issues:
        result.report = "{}\n\n## 自检未通过\n\n{}\n".format(
            result.report,
            "\n".join("- {}".format(issue) for issue in issues),
        )
    if result.partial:
        if result.partial.get("source") == "survey":
            note = (
                "本轮候选池来自 {} 份清单，共 {} 篇，低于档位下限 {} 篇（差 {} 篇）；"
                "按清单导入约定不做补充检索。"
            ).format(
                len(result.partial["survey_ids"]),
                result.partial["candidate_count"],
                result.partial["target_min"],
                result.partial["shortfall"],
            )
        elif result.partial.get("source") == "publish_check":
            publish_check = result.partial.get("publish_check") or {}
            note = (
                "核验前候选 {} 篇，OpenAlex/comment 核验后保留 {} 篇"
                "（剔除 {} 篇未确认已发表的论文），低于档位下限 {} 篇（差 {} 篇）；"
                "本轮不自动补充检索。"
            ).format(
                publish_check.get("raw_count", result.partial["candidate_count"]),
                result.partial["candidate_count"],
                publish_check.get("dropped", 0),
                result.partial["target_min"],
                result.partial["shortfall"],
            )
        else:
            note = (
                "本轮检索只得到 {} 篇候选，低于档位下限 {} 篇（差 {} 篇）；"
                "本轮不自动补充检索。"
            ).format(
                result.partial["candidate_count"],
                result.partial["target_min"],
                result.partial["shortfall"],
            )
        result.report = "{}\n\n## 候选池未达档位下限\n\n{}\n".format(
            result.report, note
        )
    result.report += appendix_markdown(store.evidence)
    (target / "report.md").write_text(result.report, encoding="utf-8")
    result.stages.append({"name": "report", "steps": steps, "usage": usage})
    _merge_usage(result.usage, usage)

    persist()
    result.paths = {
        "plan": str(target / "plan.json"),
        "evidence": str(target / "evidence.jsonl"),
        "outline": str(target / "outline.md"),
        "report": str(target / "report.md"),
    }
    if publish_summary is not None and (target / "publish_check.json").exists():
        result.paths["candidates_raw"] = str(target / "candidates_raw.jsonl")
        result.paths["publish_check"] = str(target / "publish_check.jsonl")
        result.paths["publish_check_summary"] = str(target / "publish_check.json")
    return result
