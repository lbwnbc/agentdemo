"""论文发表状态与会议/期刊等级（CCF）。

arXiv 的 Atom API 不提供 venue 等级，只能从 journal_ref / doi / comment
三个字段推断；等级来自内置的 CCF 常用子集，未收录一律标为 None。
没有任何外部依赖，也不额外发网络请求。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

RECENT_DAYS = 183
ELIGIBLE_RANKS = ("A", "B")
VALID_RANKS = ("A", "B", "C")
AB_RECENT_YEARS = 5
_YEAR_RE = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
ACCEPTED_RE = re.compile(
    r"\b(accepted|to\s+appear|camera[-\s]?ready|forthcoming|published)\b", re.I
)
# 投稿中、预印本等字样：出现时不能按「已录用」算。
SUBMITTED_RE = re.compile(
    r"\b(submitted|under\s+review|in\s+submission|in\s+preparation|preprint)\b", re.I
)
WITHDRAWN_RE = re.compile(r"\b(withdrawn|withdrawal|retracted|retraction)\b", re.I)
WORKSHOP_RE = re.compile(r"\bworkshop\b", re.I)
FINDINGS_RE = re.compile(r"\bfindings\b", re.I)
ARXIV_DOI_PREFIX = "10.48550/"

# (展示名, 类型, CCF 等级, 别名)
VENUES = [
    # ---- 会议 A ----
    ("NeurIPS", "conference", "A", ["neurips", "nips", "neural information processing systems"]),
    ("ICML", "conference", "A", ["icml", "international conference on machine learning"]),
    ("ICLR", "conference", "A", ["iclr", "international conference on learning representations"]),
    ("AAAI", "conference", "A", ["aaai"]),
    ("IJCAI", "conference", "A", ["ijcai"]),
    ("ACL", "conference", "A", ["acl", "annual meeting of the association for computational linguistics"]),
    ("CVPR", "conference", "A", ["cvpr"]),
    ("ICCV", "conference", "A", ["iccv"]),
    ("ICRA", "conference", "A", ["icra"]),
    ("KDD", "conference", "A", ["kdd", "knowledge discovery and data mining"]),
    ("SIGIR", "conference", "A", ["sigir"]),
    ("WWW", "conference", "A", ["www", "the web conference"]),
    ("SIGMOD", "conference", "A", ["sigmod"]),
    ("VLDB", "conference", "A", ["vldb", "pvldb"]),
    ("ICDE", "conference", "A", ["icde"]),
    ("PODS", "conference", "A", ["pods", "symposium on principles of database systems"]),
    ("OSDI", "conference", "A", ["osdi"]),
    ("SOSP", "conference", "A", ["sosp"]),
    ("EuroSys", "conference", "A", ["eurosys"]),
    ("FAST", "conference", "A", ["usenix fast", "file and storage technologies"]),
    ("NSDI", "conference", "A", ["nsdi"]),
    ("SIGCOMM", "conference", "A", ["sigcomm"]),
    ("MobiCom", "conference", "A", ["mobicom"]),
    ("INFOCOM", "conference", "A", ["infocom"]),
    ("CCS", "conference", "A", ["acm ccs", "computer and communications security"]),
    ("IEEE S&P", "conference", "A", ["ieee symposium on security and privacy", "oakland"]),
    ("USENIX Security", "conference", "A", ["usenix security"]),
    ("NDSS", "conference", "A", ["ndss"]),
    ("PLDI", "conference", "A", ["pldi"]),
    ("POPL", "conference", "A", ["popl"]),
    ("OOPSLA", "conference", "A", ["oopsla"]),
    ("ICSE", "conference", "A", ["icse", "international conference on software engineering"]),
    ("ESEC/FSE", "conference", "A", ["esec/fse", "fse", "foundations of software engineering"]),
    ("ASE", "conference", "A", ["ase", "automated software engineering"]),
    ("ISSTA", "conference", "A", ["issta"]),
    ("STOC", "conference", "A", ["stoc"]),
    ("FOCS", "conference", "A", ["focs"]),
    ("SODA", "conference", "A", ["soda", "symposium on discrete algorithms"]),
    ("COLT", "conference", "A", ["colt", "conference on learning theory"]),
    ("CAV", "conference", "A", ["cav", "computer aided verification"]),
    ("LICS", "conference", "A", ["lics"]),
    ("ICALP", "conference", "A", ["icalp"]),
    ("SIGGRAPH", "conference", "A", ["siggraph"]),
    ("CHI", "conference", "A", ["chi", "human factors in computing systems"]),
    ("UIST", "conference", "A", ["uist"]),
    ("CSCW", "conference", "A", ["cscw"]),
    ("UbiComp", "conference", "A", ["ubicomp"]),
    ("ACM MM", "conference", "A", ["acm multimedia", "acm mm"]),
    ("ASPLOS", "conference", "A", ["asplos"]),
    ("ISCA", "conference", "A", ["isca"]),
    ("MICRO", "conference", "A", ["international symposium on microarchitecture"]),
    ("HPCA", "conference", "A", ["hpca"]),
    ("SC", "conference", "A", ["supercomputing"]),
    ("RSS", "conference", "A", ["robotics: science and systems"]),
    # ---- 会议 B ----
    ("ECCV", "conference", "B", ["eccv"]),
    ("BMVC", "conference", "B", ["bmvc"]),
    ("EMNLP", "conference", "B", ["emnlp"]),
    ("NAACL", "conference", "B", ["naacl"]),
    ("COLING", "conference", "B", ["coling"]),
    ("ECAI", "conference", "B", ["ecai"]),
    ("AAMAS", "conference", "B", ["aamas"]),
    ("ICASSP", "conference", "B", ["icassp"]),
    ("INTERSPEECH", "conference", "B", ["interspeech"]),
    ("CIKM", "conference", "B", ["cikm"]),
    ("WSDM", "conference", "B", ["wsdm"]),
    ("RecSys", "conference", "B", ["recsys"]),
    ("ICDM", "conference", "B", ["icdm"]),
    ("SDM", "conference", "B", ["siam international conference on data mining", "siam sdm"]),
    ("ECML-PKDD", "conference", "B", ["ecml-pkdd", "ecml/pkdd"]),
    ("ICDCS", "conference", "B", ["icdcs"]),
    ("DSN", "conference", "B", ["dsn", "dependable systems and networks"]),
    ("IROS", "conference", "B", ["iros"]),
    ("ICAPS", "conference", "B", ["icaps"]),
    ("AISTATS", "conference", "B", ["aistats"]),
    ("SIGGRAPH Asia", "conference", "B", ["siggraph asia"]),
    ("Eurographics", "conference", "B", ["eurographics"]),
    # ---- 期刊 A ----
    ("TPAMI", "journal", "A", ["tpami", "pattern analysis and machine intelligence"]),
    ("JMLR", "journal", "A", ["jmlr", "journal of machine learning research"]),
    ("AI", "journal", "A", ["artificial intelligence journal"]),
    ("TKDE", "journal", "A", ["tkde", "knowledge and data engineering"]),
    ("TOIS", "journal", "A", ["tois", "transactions on information systems"]),
    ("TOCS", "journal", "A", ["tocs", "transactions on computer systems"]),
    ("TOS", "journal", "A", ["acm transactions on storage"]),
    ("JSAC", "journal", "A", ["jsac", "selected areas in communications"]),
    ("SICOMP", "journal", "A", ["siam journal on computing", "siam j. comput"]),
    ("JACM", "journal", "A", ["jacm", "journal of the acm"]),
    ("TOG", "journal", "A", ["acm transactions on graphics"]),
    ("TIP", "journal", "A", ["tip", "transactions on image processing"]),
    ("Proc. IEEE", "journal", "A", ["proceedings of the ieee"]),
    ("VLDBJ", "journal", "A", ["vldb journal", "the vldb journal"]),
    ("TSE", "journal", "A", ["tse", "transactions on software engineering"]),
    ("TIFS", "journal", "A", ["tifs", "transactions on information forensics and security"]),
    ("TDSC", "journal", "A", ["tdsc", "transactions on dependable and secure computing"]),
    # ---- 期刊 B ----
    ("TACL", "journal", "B", ["tacl", "transactions of the association for computational linguistics"]),
    ("TNNLS", "journal", "B", ["tnnls", "transactions on neural networks and learning systems"]),
    ("TASLP", "journal", "B", ["taslp", "transactions on audio, speech"]),
    ("TMM", "journal", "B", ["tmm", "transactions on multimedia"]),
    ("TCSVT", "journal", "B", ["tcsvt", "transactions on circuits and systems for video technology"]),
    ("Neural Networks", "journal", "B", ["neural networks"]),
    ("Pattern Recognition", "journal", "B", ["pattern recognition"]),
]

RANK_ORDER = {"A": 0, "B": 1, "C": 2, None: 3}

_ALIASES = sorted(
    (
        (
            re.compile(
                r"(?<![a-z0-9]){}(?![a-z0-9])".format(re.escape(alias.lower()))
            ),
            name,
            kind,
            rank,
        )
        for name, kind, rank, aliases in VENUES
        for alias in aliases
    ),
    key=lambda item: -len(item[0].pattern),
)


def _match(text):
    if not text:
        return None
    lowered = " ".join(str(text).lower().split())
    for pattern, name, kind, rank in _ALIASES:
        if pattern.search(lowered):
            # Workshop 不能按主会等级计算。
            if kind == "conference" and WORKSHOP_RE.search(lowered):
                continue
            return {"venue": name, "venue_type": kind, "venue_rank": rank}
    return None


def lookup_venue(name):
    """把模型/清单给出的会议或期刊名映射到内置等级表；未收录返回 None。"""
    return _match(name)


def _parse_date(raw):
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d")
    except ValueError:
        return None


def _venue_claim(text):
    """comment 提到内置会议别名即视作已录用。

    arXiv 的作者常把 comment 写成 "EMNLP 2025"、"ICLR 2025; 41 pages"、
    "49th International Conference on Software Engineering" 这类形态，不含
    accepted / to appear 等关键词，也未必带年份；只要命中会议别名就按已录用
    处理。出现 submitted / under review / preprint 等字样时说明尚未录用，
    仍按预印本处理。
    """
    if not text or SUBMITTED_RE.search(text):
        return False
    if WITHDRAWN_RE.search(text):
        return False
    return _match(text) is not None


def _venue_track(journal_ref, comment, venue):
    """标注 Findings 等非主会 track；等级仍按所属主会计算。"""
    if not venue:
        return None
    if FINDINGS_RE.search(journal_ref) or FINDINGS_RE.search(comment):
        return "Findings"
    return None


def classify_paper(paper, now=None):
    """原地写入 venue / venue_rank / venue_track / pub_status / is_recent，返回同一个 dict。"""
    now = now or datetime.now()
    journal_ref = str(paper.get("journal_ref") or "").strip()
    comment = str(paper.get("comment") or "").strip()
    doi = str(paper.get("doi") or "").strip()

    venue = _match(journal_ref) or _match(comment)
    paper["venue"] = venue["venue"] if venue else None
    paper["venue_type"] = venue["venue_type"] if venue else None
    paper["venue_rank"] = venue["venue_rank"] if venue else None
    paper["venue_track"] = _venue_track(journal_ref, comment, venue)

    published_doi = bool(doi) and not doi.startswith(ARXIV_DOI_PREFIX)
    if journal_ref or published_doi:
        status = "published"
    elif WITHDRAWN_RE.search(comment):
        status = "preprint"
    elif ACCEPTED_RE.search(comment):
        status = "accepted"
    elif _venue_claim(comment):
        status = "accepted"
    else:
        status = "preprint"
    paper["pub_status"] = status

    # 预印本的“新近”按 arXiv 最后更新（updated）判断，缺失时回退首次提交。
    stamp = _parse_date(paper.get("updated")) or _parse_date(paper.get("published"))
    paper["is_recent"] = bool(
        stamp and now - timedelta(days=RECENT_DAYS) <= stamp <= now
    )
    return paper


def _venue_year(paper):
    """从 journal_ref / comment 里解析会议或期刊年份；取不到返回 None。"""
    for field in ("journal_ref", "comment"):
        years = [int(match.group()) for match in _YEAR_RE.finditer(str(paper.get(field) or ""))]
        if years:
            return max(years)
    return None


@dataclass(frozen=True)
class RankScope:
    """候选论文的会议等级范围。

    ranks 是允许的正式论文等级（空元组表示不收正式论文）；
    preprints 表示是否纳入近半年预印本；
    explicit=True 表示由用户/模型明确指定，而非默认覆盖规则。
    """

    ranks: tuple = ELIGIBLE_RANKS
    label: str = "A/B 会（默认）"
    explicit: bool = False
    preprints: bool = True


def default_rank_scope():
    """用户没有提等级要求时的默认：A/B 会 + 近半年预印本。"""
    return RankScope(ELIGIBLE_RANKS, "A/B 会（默认）", False, True)


def rank_scope_values(scope):
    """序列化成前端/模型用的 values 列表；含预印本时附加 "preprint"。"""
    values = list(scope.ranks)
    if scope.preprints:
        values.append("preprint")
    return values


def rank_scope_from_values(values):
    """把模型/前端给的等级列表校验成 RankScope；空或非法返回 None。

    取值既可以是 "A"/"B"/"C"，也可以包含 "preprint" 表示纳入预印本。
    """
    if isinstance(values, str):
        values = [values]
    picked = []
    preprints = False
    for raw in values or []:
        token = str(raw or "").strip()
        rank = token.upper()
        if token.lower() in ("preprint", "预印本"):
            preprints = True
            continue
        if rank in VALID_RANKS and rank not in picked:
            picked.append(rank)
    if not picked and not preprints:
        return None
    picked.sort()
    if preprints and not picked:
        label = "仅预印本"
    elif preprints:
        if picked == ["A", "B"]:
            label = "A+B 会+预印本"
        else:
            label = "{} 会+预印本".format("+".join(picked))
    elif picked == ["A"]:
        label = "仅 A 会"
    elif picked == ["A", "B"]:
        label = "仅 A 和 B 会"
    else:
        label = "仅 {} 会".format("、".join(picked))
    return RankScope(tuple(picked), label, True, preprints)


def keep_candidate(paper, window=None, now=None, ranks=None):
    """当前覆盖规则：CCF A/B 会论文，或近半年有更新且尚未正式发表的预印本。

    - 两条准入条件相互独立：A/B 会论文不受半年限制，预印本不看会议等级；
    - window 为用户显式指定的时间范围（date 起止），对两条条件同时生效；
    - ranks 为 RankScope（或旧的等级列表）；RankScope 同时表达允许的正式
      论文等级与是否纳入预印本，例如「仅 A 会」只收 A 会、「仅预印本」只收
      预印本、「A+B 会+预印本」两者都收；
    - 未指定 window 时，A/B 会论文按近 AB_RECENT_YEARS 年判断，预印本按近
      RECENT_DAYS 天判断；
    - 已发表但不在 CCF A/B 名单、以及“已录用但未见刊”的论文都排除。
    """
    now = now or datetime.now()
    today = now.date()
    if isinstance(ranks, RankScope):
        scope = ranks
    elif ranks:
        scope = rank_scope_from_values(list(ranks)) or default_rank_scope()
    else:
        scope = default_rank_scope()
    allowed = scope.ranks

    def covered(day):
        if window is None:
            return True
        return window.start <= day <= window.end

    if allowed and paper.get("venue_rank") in allowed:
        year = _venue_year(paper)
        if year is not None:
            day = date(year, 1, 1)
        else:
            stamp = _parse_date(paper.get("published"))
            if stamp is None:
                # 日期不可判定时保留：已经满足会议等级，不必因缺日期误杀。
                return True
            day = stamp.date()
        if window is None:
            return today - timedelta(days=365 * AB_RECENT_YEARS) <= day <= today
        return covered(day)

    if not scope.preprints:
        # 未选择预印本：只收上面指定等级的正式论文
        return False

    if paper.get("pub_status") != "preprint":
        return False

    stamp = _parse_date(paper.get("updated")) or _parse_date(paper.get("published"))
    if stamp is None:
        return False
    day = stamp.date()
    if not (today - timedelta(days=RECENT_DAYS) <= day <= today):
        return False
    return covered(day)


def rank_label(paper):
    rank = paper.get("venue_rank")
    if rank and paper.get("venue"):
        label = "{} · {}".format(rank, paper["venue"])
        track = paper.get("venue_track")
        return "{}（{}）".format(label, track) if track else label
    if paper.get("is_recent"):
        return "未正式发表"
    return "-"


STATUS_LABEL = {
    "published": "已发表",
    "accepted": "已录用",
    "preprint": "预印本",
}


def appendix_markdown(evidence, title="文献分级附录"):
    """按证据顺序生成确定性的等级附录；没有可标注记录时返回空串。"""
    seen = set()
    rows = []
    has_starred = False
    for record in evidence or []:
        arxiv_id = str(record.get("arxiv_id") or "").strip()
        if not arxiv_id or arxiv_id in seen:
            continue
        seen.add(arxiv_id)
        venue = record.get("venue") or "-"
        rank = record.get("venue_rank") or "-"
        track = record.get("venue_track")
        starred = bool(record.get("pub_starred"))
        has_starred = has_starred or starred
        venue_text = "{}{}".format(venue, "*" if starred else "")
        if track:
            venue_text = "{} {}".format(venue_text, track)
        if rank != "-":
            venue_text = "{}（{}）".format(venue_text, rank)
        status = STATUS_LABEL.get(record.get("pub_status"), "-")
        paper_title = " ".join(str(record.get("title") or "").split())[:48] or "-"
        rows.append(
            "| {} | {} | {} | {} | {} |".format(
                record.get("id") or "-",
                arxiv_id,
                paper_title.replace("|", "/"),
                status,
                venue_text,
            )
        )
    if not rows:
        return ""
    text = (
        "\n\n## {}\n\n"
        "| 证据 | arXiv | 标题 | 状态 | 发表处（CCF） |\n"
        "| --- | --- | --- | --- | --- |\n{}\n"
    ).format(title, "\n".join(rows))
    if has_starred:
        text += (
            "\n`*` 表示 comment 显示已发表/已录用，但 OpenAlex 未检索到对应记录，"
            "状态待确认。\n"
        )
    return text
