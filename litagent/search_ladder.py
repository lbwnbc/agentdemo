"""逐级放宽检索（第 11 步）：L0 原式 → L1 拆词 → L2 同义词 → L3 分类浏览。

只用代码做确定性放宽，不调用模型：仅搜集模式的成本必须与篇数无关。
网络错误只记录、不终止；走完全部级别仍不足下限时返回 partial 与缺口。
"""
from __future__ import annotations

import re
import time

from litagent.tools.arxiv import search_arxiv
from litagent.venues import classify_paper

LEVELS = ("L0", "L1", "L2", "L3")
MAX_QUERIES_PER_GROUP = 3
MAX_QUERIES_PER_LEVEL = 12
PAGE_SIZE = 100
MAX_PAGES_PER_LEVEL = 5

STOPWORDS = {
    "a", "an", "the", "of", "for", "in", "on", "and", "or", "not", "to", "with",
    "via", "using", "based", "how", "what", "are", "is", "do", "does", "all",
}

# 小而可读的同义/上位词表；L2 只做替换，不做语义推断。
SYNONYMS = {
    "agent": ("agent", "assistant"),
    "agents": ("agents", "agent"),
    "memory": ("memory", "memories", "recall"),
    "memories": ("memories", "memory"),
    "llm": ("llm", "large language model"),
    "retrieval": ("retrieval", "retrieval-augmented"),
    "survey": ("survey", "review", "overview"),
    "benchmark": ("benchmark", "evaluation"),
    "evaluation": ("evaluation", "benchmark"),
    "poisoning": ("poisoning", "attack"),
    "compression": ("compression", "compaction"),
    "context": ("context", "long context"),
    "multimodal": ("multimodal", "vision language"),
    "reasoning": ("reasoning", "chain-of-thought"),
}

DEFAULT_CATEGORIES = ("cs.CL", "cs.AI", "cs.LG")


def normalise_id(arxiv_id):
    """去掉版本后缀并小写，用于跨检索式去重。"""
    value = str(arxiv_id or "").strip().lower()
    return re.sub(r"v\d+$", "", value)


def _unique(items):
    seen = set()
    ordered = []
    for item in items:
        key = item.strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        ordered.append(item)
    return ordered


_FIELD_CLAUSE_RE = re.compile(
    r"\b(?:submittedDate|lastUpdatedDate|sortBy|sortOrder)\s*[:=]\s*"
    r"(?:\[[^\]]*\]|\S+)",
    re.IGNORECASE,
)
_DATE_CLAUSE_RE = re.compile(r"submittedDate\s*:\s*(\[[^\]]*\])", re.IGNORECASE)


def _date_clause(query):
    """提取 arXiv 高级检索里的 submittedDate 子句，放宽时原样保留。"""
    match = _DATE_CLAUSE_RE.search(str(query or ""))
    return "submittedDate:{}".format(match.group(1)) if match else ""


def _with_date(query, clause):
    if not clause:
        return query
    return "({}) AND {}".format(query, clause)


def _terms(query):
    """从检索式里抽出关键词：先去字段子句，再去字段前缀、引号和布尔词。"""
    text = _FIELD_CLAUSE_RE.sub(" ", str(query or ""))
    text = re.sub(r"\b(?:all|ti|abs|au|cat|co|jr|rn|id):", " ", text)
    text = text.replace('"', " ")
    words = re.findall(r"[A-Za-z][A-Za-z0-9\-]+", text)
    return [word for word in words if word.lower() not in STOPWORDS and len(word) > 1]


def _groups(queries):
    """把 [q, ...] 或 [[q, ...], ...] 统一成按子问题分组的检索式列表。"""
    groups = []
    for item in queries or []:
        raw = item if isinstance(item, (list, tuple)) else [item]
        group = _unique([str(query).strip() for query in raw if str(query).strip()])
        if group:
            groups.append(group[:MAX_QUERIES_PER_GROUP])
    return groups


def level_queries(queries):
    """把检索式展开成 [(level, [query, ...]), ...]。

    输入可以按子问题分组（推荐）或直接给平铺列表；每个子问题最多保留 3 条
    原式，整个层级最多 12 条，避免只用第一个子问题的检索式。
    """
    groups = _groups(queries)
    l0 = []
    for group in groups:
        l0.extend(group)
    levels = [("L0", _unique(l0)[:MAX_QUERIES_PER_LEVEL])]

    l1 = []
    l2 = []
    group_terms = []
    for group in groups:
        terms = _unique([term for query in group for term in _terms(query)])
        group_terms.append(terms)
        clause = _date_clause(group[0])
        if terms:
            l1.append(
                _with_date(
                    " OR ".join('all:"{}"'.format(term) for term in terms[:6]),
                    clause,
                )
            )
        expanded = []
        for term in terms[:3]:
            aliases = SYNONYMS.get(term.lower(), (term,))
            expanded.extend('all:"{}"'.format(alias) for alias in aliases[:3])
        if expanded:
            l2.append(_with_date(" OR ".join(_unique(expanded)), clause))
    levels.append(("L1", _unique(l1)[:MAX_QUERIES_PER_LEVEL]))
    levels.append(("L2", _unique(l2)[:MAX_QUERIES_PER_LEVEL]))

    terms = _unique([term for group in group_terms for term in group])
    clause = next(
        (_date_clause(group[0]) for group in groups if _date_clause(group[0])), ""
    )
    # 分类浏览必须带主题词，否则会把主题无关的热门论文填进候选池；
    # 三个分类分别取不同子问题的首个关键词，避免全部集中在 q1。
    l3 = []
    for index, name in enumerate(DEFAULT_CATEGORIES):
        pool = group_terms[index] if index < len(group_terms) and group_terms[index] else terms
        if pool:
            l3.append(
                _with_date('cat:{} AND all:"{}"'.format(name, pool[0]), clause)
            )
    levels.append(("L3", _unique(l3)[:MAX_QUERIES_PER_LEVEL]))
    return levels


class PaperPool:
    """按 arXiv ID 去重的候选池，保留首次命中的级别与全部命中检索式。"""

    def __init__(self):
        self._records = {}
        self._order = []

    def __len__(self):
        return len(self._order)

    def add(self, entries, level, query_label):
        added = 0
        for entry in entries:
            key = normalise_id(entry.get("arxiv_id"))
            if not key:
                continue
            record = self._records.get(key)
            if record is None:
                published = str(entry.get("published") or "")
                record = {
                    "arxiv_id": key,
                    "title": entry.get("title") or "",
                    "authors": list(entry.get("authors") or []),
                    "year": int(published[:4]) if published[:4].isdigit() else None,
                    "abstract": entry.get("abstract") or "",
                    "categories": list(entry.get("categories") or []),
                    "url": "https://arxiv.org/abs/{}".format(key),
                    "matched_queries": [],
                    "query_level": level,
                    "published": published,
                    "journal_ref": entry.get("journal_ref"),
                    "comment": entry.get("comment"),
                    "doi": entry.get("doi"),
                    "venue": entry.get("venue"),
                    "venue_type": entry.get("venue_type"),
                    "venue_rank": entry.get("venue_rank"),
                    "venue_track": entry.get("venue_track"),
                    "pub_status": entry.get("pub_status"),
                    "is_recent": bool(entry.get("is_recent")),
                }
                self._records[key] = record
                self._order.append(key)
                added += 1
            if query_label not in record["matched_queries"]:
                record["matched_queries"].append(query_label)
        return added

    def papers(self):
        return [self._records[key] for key in self._order]


def digest(papers, abstract_limit=1200):
    """代码归集：排序、截断摘要、编号，不逐条过模型。"""
    for rank, paper in enumerate(papers, 1):
        paper["rank"] = rank
        paper["abstract"] = " ".join(paper["abstract"].split())[:abstract_limit]
    return papers


def plan_query_groups(plan):
    """按子问题分组返回检索式，供逐级放宽时分别保留各自的时间约束。"""
    groups = []
    for item in (plan or {}).get("sub_questions") or []:
        queries = [" ".join(str(query).split()) for query in item.get("queries") or []]
        queries = _unique([query for query in queries if query])[:MAX_QUERIES_PER_GROUP]
        if queries:
            groups.append(queries)
    return groups


def plan_queries(plan):
    """把计划里的检索式按子问题顺序展开成平铺列表（用于展示与索引）。"""
    return [query for group in plan_query_groups(plan) for query in group]


def run_ladder(
    queries,
    target_min,
    target_max,
    search=None,
    should_stop=None,
    keep=None,
    now=None,
    on_progress=None,
):
    """逐级检索直到达到上限或走完 L3，返回 (papers, provenance)。

    keep 为论文级过滤器（如时间范围），被过滤的计入 filtered；
    should_stop 为真时立即停止，已检索到的论文照常返回并标记 stopped。
    on_progress 接收 {"event": ...} 形式的细粒度进度（哪条检索式、第几页）。
    """
    search = search or search_arxiv

    def emit(**payload):
        if on_progress is not None:
            on_progress(payload)

    pool = PaperPool()
    provenance = {
        "status": "done",
        "count": 0,
        "shortfall": 0,
        "max_level": None,
        "queries": [],
        "levels": [],
        "errors": [],
        "filtered": 0,
        "stopped": False,
    }

    levels = list(level_queries(queries))
    total_queries = sum(len(items) for _, items in levels)
    done_queries = 0

    for level, level_queries_ in levels:
        if not level_queries_:
            continue
        level_total = len(level_queries_)
        emit(event="level", level=level, level_total=level_total, total=total_queries)
        stats = {"level": level, "queries": 0, "requests": 0, "added": 0}
        for level_index, query in enumerate(level_queries_, 1):
            if len(pool) >= target_max:
                break
            if should_stop is not None and should_stop():
                provenance["stopped"] = True
                break
            done_queries += 1
            stats["queries"] += 1
            query_added = 0
            filtered_before = provenance["filtered"]
            query_started = time.monotonic()
            provenance["queries"].append({"level": level, "query": query})
            emit(
                event="query_start",
                level=level,
                level_index=level_index,
                level_total=level_total,
                query=query,
                index=done_queries,
                total=total_queries,
            )
            start = 0
            pages = 0
            while pages < MAX_PAGES_PER_LEVEL and len(pool) < target_max:
                if should_stop is not None and should_stop():
                    provenance["stopped"] = True
                    break
                wanted = min(PAGE_SIZE, target_max - len(pool))
                emit(
                    event="request",
                    level=level,
                    level_index=level_index,
                    level_total=level_total,
                    query=query,
                    index=done_queries,
                    total=total_queries,
                    page=pages + 1,
                    start=start,
                    wanted=wanted,
                )
                result = search(query, max_results=wanted, start=start)
                stats["requests"] += 1
                pages += 1
                if result.get("status") != "ok":
                    error_text = result.get("error", "检索失败")
                    provenance["errors"].append(
                        {
                            "level": level,
                            "query": query,
                            "error": error_text,
                            "retryable": bool(result.get("retryable", True)),
                        }
                    )
                    emit(
                        event="error",
                        level=level,
                        level_index=level_index,
                        level_total=level_total,
                        query=query,
                        index=done_queries,
                        total=total_queries,
                        error=error_text,
                        duration=round(time.monotonic() - query_started, 1),
                    )
                    break
                entries = result.get("results") or []
                accepted = []
                for entry in entries:
                    classify_paper(entry, now=now)
                    if keep is not None and not keep(entry):
                        provenance["filtered"] += 1
                        continue
                    accepted.append(entry)
                added = pool.add(accepted, level, "{}:{}".format(level, query))
                query_added += added
                stats["added"] += added
                start += len(entries)
                if not entries or start >= int(result.get("total") or 0):
                    break
            emit(
                event="query_done",
                level=level,
                level_index=level_index,
                level_total=level_total,
                query=query,
                index=done_queries,
                total=total_queries,
                added=query_added,
                count=len(pool),
                filtered=provenance["filtered"] - filtered_before,
                duration=round(time.monotonic() - query_started, 1),
            )
        provenance["levels"].append(stats)
        if provenance["stopped"]:
            break
        if len(pool) >= target_max:
            break
        if len(pool) >= target_min:
            break

    provenance["max_level"] = provenance["levels"][-1]["level"] if provenance["levels"] else None
    provenance["count"] = len(pool)
    if provenance["stopped"]:
        # 手动停止按「已完成」归档，不标 partial。
        return digest(pool.papers()), provenance
    if len(pool) < target_min:
        provenance["status"] = "partial"
        provenance["shortfall"] = target_min - len(pool)
    return digest(pool.papers()), provenance
