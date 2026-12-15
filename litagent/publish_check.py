"""OpenAlex 发表核验：只保留确定已发表/已录用的候选。

规则：
- OpenAlex 严格匹配到会议/期刊来源 → 视为已发表，按现有字段展示；
- 没匹配到，但 comment/journal_ref 规则已经判定为已发表/已录用 → 保留，
  在会议或期刊名后加 `*`，表示未经 OpenAlex 确认；
- 其余（投稿中、预印本、workshop/其他、无法确认）→ 剔除。

匹配是正向证据：OpenAlex 查不到不代表论文未录用，所以只用于确认，不用来否定
comment 规则已经确认的论文。
"""
from __future__ import annotations

import difflib
import json
import os
import re
from pathlib import Path

from litagent.net import DiskCache, HttpClient, HttpError, RateLimiter
from litagent.search_ladder import digest, normalise_id
from litagent.venues import WITHDRAWN_RE, lookup_venue

OPENALEX_URL = "https://api.openalex.org/works"
USER_AGENT = "litagent-demo/0.1 (+https://github.com/lbwnbc/agentdemo)"
CACHE_TTL = 30 * 24 * 3600
MIN_TITLE_SCORE = 0.92
MAX_YEAR_DELTA = 1
PAGE_SIZE = 5

EXCLUDED_WORK_TYPES = {
    "preprint",
    "other",
    "dataset",
    "dissertation",
    "report",
    "peer-review",
    "paratext",
    "reference-entry",
    "standard",
    "supplementary-materials",
    "textbook",
    "withdrawn",
    "erratum",
    "libguides",
}

PREPRINT_SOURCE_RE = re.compile(
    r"\b(arxiv|corr|biorxiv|medrxiv|ssrn|research\s*square|preprints\.org|"
    r"techrxiv|chemrxiv|osf\s*preprints)\b",
    re.I,
)
WORKSHOP_RE = re.compile(r"\bworkshop\b", re.I)

_client = None


def get_client():
    global _client
    if _client is None:
        cache_root = Path(
            os.environ.get(
                "LITAGENT_CACHE_DIR",
                str(Path.cwd() / "workspace" / "cache"),
            )
        )
        _client = HttpClient(
            cache=DiskCache(cache_root / "openalex", ttl=CACHE_TTL),
            limiter=RateLimiter(1.0),
            timeout=20,
            retries=2,
            backoff=2.0,
        )
    return _client


def _clean(text):
    return " ".join(str(text or "").split())


def _normalise_title(text):
    text = str(text or "").lower()
    text = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", " ", text)
    return " ".join(text.split())


def _title_score(paper_title, work_title):
    if not paper_title or not work_title:
        return 0.0
    if paper_title == work_title:
        return 1.0
    return difflib.SequenceMatcher(None, paper_title, work_title).ratio()


def _surname(name):
    text = _clean(name)
    if not text:
        return ""
    if "," in text:
        return text.split(",", 1)[0].strip().lower()
    return text.split()[-1].lower()


def _paper_year(paper):
    year = paper.get("year")
    if year:
        try:
            return int(year)
        except (TypeError, ValueError):
            pass
    published = str(paper.get("published") or "")
    if published[:4].isdigit():
        return int(published[:4])
    return None


def _paper_surname(paper):
    authors = paper.get("authors") or []
    return _surname(authors[0]) if authors else ""


def _work_surnames(work):
    names = set()
    for item in work.get("authorships") or []:
        author = (item or {}).get("author") or {}
        surname = _surname(author.get("display_name"))
        if surname:
            names.add(surname)
    return names


def _work_sources(work):
    sources = []
    primary = (work.get("primary_location") or {}).get("source")
    if primary:
        sources.append(primary)
    for location in work.get("locations") or []:
        source = (location or {}).get("source")
        if source:
            sources.append(source)
    seen = set()
    unique = []
    for source in sources:
        key = source.get("id") or source.get("display_name")
        if not key or key in seen:
            continue
        seen.add(key)
        unique.append(source)
    return unique


def _published_source(work):
    """返回第一个会议/期刊来源；arXiv、机构库等 repository 不算。"""
    for source in _work_sources(work):
        name = _clean(source.get("display_name"))
        if not name or PREPRINT_SOURCE_RE.search(name) or WORKSHOP_RE.search(name):
            continue
        if source.get("type") not in ("conference", "journal"):
            continue
        return source
    return None


def _workshop_work(paper, work):
    paper_title = _normalise_title(paper.get("title"))
    work_title = _normalise_title(work.get("display_name") or work.get("title"))
    if _title_score(paper_title, work_title) < MIN_TITLE_SCORE:
        return False
    return any(
        WORKSHOP_RE.search(_clean(source.get("display_name")))
        for source in _work_sources(work)
    )


def _best_match(paper, works):
    paper_title = _normalise_title(paper.get("title"))
    if not paper_title:
        return None
    paper_year = _paper_year(paper)
    paper_surname = _paper_surname(paper)
    best = None

    for work in works or []:
        if not isinstance(work, dict):
            continue
        if work.get("type") in EXCLUDED_WORK_TYPES:
            continue
        work_title = _normalise_title(work.get("display_name") or work.get("title"))
        score = _title_score(paper_title, work_title)
        if score < MIN_TITLE_SCORE:
            continue

        source = _published_source(work)
        if source is None:
            continue

        work_year = work.get("publication_year")
        if paper_year and work_year:
            try:
                if abs(int(paper_year) - int(work_year)) > MAX_YEAR_DELTA:
                    continue
            except (TypeError, ValueError):
                pass

        surnames = _work_surnames(work)
        if paper_surname and surnames and paper_surname not in surnames:
            continue

        source_name = _clean(source.get("display_name"))
        venue = lookup_venue(source_name)
        source_type = source.get("type") or ""
        type_rank = {
            "conference-paper": 0,
            "article": 1,
            "book-chapter": 2,
            "review": 3,
        }.get(work.get("type"), 4)
        key = (
            type_rank,
            -score,
            abs((paper_year or 0) - (int(work_year) if work_year else 0)),
        )
        candidate = {
            "venue": source_name,
            "venue_type": "conference" if source_type == "conference" else "journal",
            "venue_rank": venue["venue_rank"] if venue else None,
            "canonical_venue": venue["venue"] if venue else None,
            "track": "Findings"
            if "findings" in source_name.lower()
            else paper.get("venue_track"),
            "year": work_year,
            "doi": _clean(work.get("doi")).replace("https://doi.org/", ""),
            "id": work.get("id"),
            "score": round(score, 3),
            "work_type": work.get("type"),
            "source_type": source_type,
        }
        if best is None or key < best[0]:
            best = (key, candidate)
    return best[1] if best else None


def lookup_paper(paper, client=None):
    """查询单篇论文；返回 matched/no_match/error 三种结果。"""
    title = _clean(paper.get("title"))
    if not title:
        return {"status": "no_match", "reason": "empty_title"}
    params = {"search": title, "per-page": PAGE_SIZE}
    mailto = os.environ.get("LITAGENT_OPENALEX_MAILTO")
    if mailto:
        params["mailto"] = mailto
    try:
        data = (client or get_client()).get_json(
            OPENALEX_URL,
            params=params,
            headers={"User-Agent": USER_AGENT},
        )
    except HttpError as exc:
        return {"status": "error", "error": str(exc)}

    works = (data or {}).get("results") or []
    match = _best_match(paper, works)
    if match is None:
        workshop_only = any(_workshop_work(paper, work) for work in works)
        return {
            "status": "workshop" if workshop_only else "no_match",
            "reason": "workshop_only" if workshop_only else "no_strict_match",
            "queried": len(works),
        }
    match["status"] = "matched"
    return match


def is_comment_published(paper):
    """comment 规则已确认的已录用/已发表。"""
    if paper.get("pub_status") == "published":
        return True
    comment = _clean(paper.get("comment"))
    if WORKSHOP_RE.search(comment) or WITHDRAWN_RE.search(comment):
        return False
    return paper.get("pub_status") == "accepted" and bool(paper.get("venue"))


def apply_check(paper, result):
    paper["pub_checked"] = True
    paper["openalex_status"] = result.get("status")
    paper["openalex_venue"] = result.get("venue")
    paper["openalex_year"] = result.get("year")
    paper["openalex_doi"] = result.get("doi")
    paper["openalex_id"] = result.get("id")
    paper["openalex_score"] = result.get("score")
    paper["openalex_error"] = result.get("error") or ""

    if result.get("status") == "workshop":
        paper["pub_verified"] = False
        paper["pub_source"] = "workshop"
        paper["pub_starred"] = False
        paper["pub_drop_reason"] = "workshop"
        return paper

    if result.get("status") == "matched":
        paper["pub_verified"] = True
        paper["pub_source"] = "openalex"
        paper["pub_starred"] = False
        paper["pub_status"] = "published"
        existing_venue = paper.get("venue")
        existing_match = lookup_venue(existing_venue) if existing_venue else None
        if result.get("venue_rank") is None and is_comment_published(paper):
            # OpenAlex 的来源名没进 CCF 表（如 ACL 的完整会议名）：沿用 comment
            # 已识别的短名与等级，避免把 A 类降成无等级。
            if existing_match:
                paper["venue"] = existing_match["venue"]
                paper["venue_type"] = existing_match["venue_type"]
                paper["venue_rank"] = existing_match["venue_rank"]
            elif existing_venue:
                paper["venue"] = existing_venue
                paper["venue_type"] = paper.get("venue_type")
                paper["venue_rank"] = paper.get("venue_rank")
            else:
                paper["venue"] = result.get("canonical_venue") or result.get("venue")
                paper["venue_type"] = result.get("venue_type")
                paper["venue_rank"] = result.get("venue_rank")
            paper["venue_track"] = result.get("track") or paper.get("venue_track")
        else:
            paper["venue"] = result.get("canonical_venue") or result.get("venue")
            paper["venue_type"] = result.get("venue_type")
            paper["venue_rank"] = result.get("venue_rank")
            paper["venue_track"] = result.get("track")
        paper.pop("pub_drop_reason", None)
        return paper

    if is_comment_published(paper):
        paper["pub_verified"] = False
        if paper.get("pub_status") == "published":
            paper["pub_source"] = "metadata"
            paper["pub_starred"] = False
        else:
            paper["pub_source"] = "comment"
            paper["pub_starred"] = True
        paper.pop("pub_drop_reason", None)
        return paper

    paper["pub_verified"] = False
    paper["pub_source"] = "none"
    paper["pub_starred"] = False
    paper["pub_drop_reason"] = "not_published"
    return paper


def _empty_summary(raw_count):
    return {
        "raw_count": raw_count,
        "count": raw_count,
        "dropped": 0,
        "openalex_matched": 0,
        "comment_only": 0,
        "metadata_only": 0,
        "workshop_only": 0,
        "starred": 0,
        "checked": 0,
        "errors": [],
        "stopped": False,
    }


def _update_counts(summary, papers):
    summary["openalex_matched"] = sum(
        1 for paper in papers if paper.get("pub_source") == "openalex"
    )
    summary["comment_only"] = sum(
        1 for paper in papers if paper.get("pub_source") == "comment"
    )
    summary["metadata_only"] = sum(
        1 for paper in papers if paper.get("pub_source") == "metadata"
    )
    summary["workshop_only"] = sum(
        1 for paper in papers if paper.get("pub_source") == "workshop"
    )
    summary["starred"] = sum(1 for paper in papers if paper.get("pub_starred"))
    summary["checked"] = sum(1 for paper in papers if paper.get("pub_checked"))
    return summary


def verify_papers(papers, on_progress=None, should_stop=None, client=None):
    """逐篇做 OpenAlex 核验，返回 (保留的已发表论文, 汇总)。

    只有 OpenAlex 确认或 comment/元数据已确认的论文会保留；未被确认的剔除。
    """
    papers = list(papers or [])
    summary = _empty_summary(len(papers))
    kept = []

    if on_progress is not None:
        on_progress(
            {"event": "publish_check_start", "total": len(papers), "count": len(papers)}
        )

    for index, paper in enumerate(papers, 1):
        if should_stop is not None and should_stop():
            summary["stopped"] = True
            break
        result = lookup_paper(paper, client=client)
        apply_check(paper, result)
        if result.get("status") == "error":
            summary["errors"].append(
                {
                    "arxiv_id": paper.get("arxiv_id"),
                    "error": result.get("error") or "OpenAlex 请求失败",
                }
            )
        if paper.get("pub_source") in ("openalex", "comment", "metadata"):
            kept.append(paper)
        if on_progress is not None:
            on_progress(
                {
                    "event": "publish_check_item",
                    "index": index,
                    "total": len(papers),
                    "arxiv_id": paper.get("arxiv_id"),
                    "matched": bool(paper.get("pub_verified")),
                    "starred": bool(paper.get("pub_starred")),
                    "kept": len(kept),
                }
            )

    digest(kept)
    summary["count"] = len(kept)
    summary["dropped"] = len(papers) - len(kept)
    _update_counts(summary, papers)
    if on_progress is not None:
        on_progress(
            {
                "event": "publish_check_done",
                "count": summary["count"],
                "raw_count": summary["raw_count"],
                "dropped": summary["dropped"],
                "openalex_matched": summary["openalex_matched"],
                "starred": summary["starred"],
                "errors": len(summary["errors"]),
                "stopped": summary["stopped"],
            }
        )
    return kept, summary


def check_record(paper):
    return {
        "arxiv_id": normalise_id(paper.get("arxiv_id")),
        "title": paper.get("title") or "",
        "openalex_status": paper.get("openalex_status"),
        "openalex_venue": paper.get("openalex_venue"),
        "openalex_year": paper.get("openalex_year"),
        "openalex_doi": paper.get("openalex_doi"),
        "openalex_id": paper.get("openalex_id"),
        "openalex_score": paper.get("openalex_score"),
        "openalex_error": paper.get("openalex_error"),
        "pub_verified": bool(paper.get("pub_verified")),
        "pub_source": paper.get("pub_source"),
        "pub_starred": bool(paper.get("pub_starred")),
        "pub_status": paper.get("pub_status"),
        "venue": paper.get("venue"),
        "venue_rank": paper.get("venue_rank"),
    }


def write_artifacts(target, papers, summary):
    """写 publish_check.jsonl（逐篇）与 publish_check.json（汇总）。"""
    target = Path(target)
    target.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps(check_record(paper), ensure_ascii=False) for paper in papers
    ]
    (target / "publish_check.jsonl").write_text(
        "\n".join(lines) + ("\n" if lines else ""), encoding="utf-8"
    )
    (target / "publish_check.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def load_summary(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def has_coverage(papers):
    return bool(papers) and all(paper.get("pub_checked") for paper in papers)
