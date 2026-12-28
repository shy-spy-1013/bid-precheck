"""要点核查与可复核的证据定位。"""

import hashlib
import json
import logging
import re
import unicodedata
from collections import defaultdict
from concurrent.futures import FIRST_COMPLETED, CancelledError, ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from itertools import batched
from threading import Event, Lock
from typing import Callable, Literal, NamedTuple
from uuid import UUID

from pydantic import ValidationError

from .bm25_retrieval import is_toc_page
from .config import DEFAULT_LOW_RISK_BATCH_SIZE, DEFAULT_RED_BATCH_SIZE, DEFAULT_YELLOW_BATCH_SIZE
from .llm_client import (
    ModelClient, ModelError, ModelOutputError, ModelPermanentError, ModelRequest, ModelTransientError,
    wrap_untrusted_document,
)
from .quote_engine import wrap_bid_page
from .stage1_prompts import SourceRefDraft, TenderSwitchesDraft
from .stage3_prompts import (
    STAGE3_BATCH_CHECKPOINT_TAIL_PROMPT, STAGE3_BATCH_RECHECK_TAIL_PROMPT,
    STAGE3_CHECKPOINT_SYSTEM_PROMPT, STAGE3_RED_PASS_RECHECK_TAIL_PROMPT,
    CheckpointBatchReviewOutput, CheckpointReviewOutput,
)
from .worker import CheckpointReviewResult, FindingDraft

_QUOTE_SYMBOLS = str.maketrans({"≥": ">=", "≤": "<=", "×": "x", "％": "%"})
_QUOTE_PUNCTUATION = frozenset("《》（）()，,；;：:·•、。！？!?\"'[]【】|-—–“”〝〞‘’")


def compute_base_fingerprint(content_hash: str, evidence_refs: list[dict],
                             finding_type: str, level: str) -> str:
    hashes = sorted({r["page_content_sha256"] for r in evidence_refs if r.get("page_content_sha256")})
    payload = json.dumps([content_hash, hashes, finding_type, level], separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


_MANUAL_REASONS = {
    "manual_seal": "请在封装前人工自检签字、盖章及电子签章是否齐全。",
    "platform_external": "请登录投标平台，核对需在平台另交的材料是否已提交。",
}


def manual_reason(summary: str) -> str | None:
    if "【封装前人工自检】" in summary:
        return _MANUAL_REASONS["manual_seal"]
    if "【平台另交】" in summary:
        return _MANUAL_REASONS["platform_external"]
    return None


def manual_scope(checkpoint: dict) -> Literal["manual_seal", "platform_external"] | None:
    spec = checkpoint.get("structured_spec_json") or {}
    scope = spec.get("scope")
    if scope in ("manual_seal", "platform_external"):
        return scope
    if scope == "non_bid_rule":
        return None
    summary = checkpoint.get("summary") or ""
    reason = manual_reason(summary)
    if reason == _MANUAL_REASONS["manual_seal"]:
        return "manual_seal"
    if reason == _MANUAL_REASONS["platform_external"]:
        return "platform_external"
    text = f"{summary} {spec.get('requirement') or ''}"
    if (re.search(r"(?:上传|提交|递交|加密上传).*电子投标文件|电子投标文件.*(?:上传|加密)|按投标工具.*上传", text)
            and not re.search(r"营业执照|证书|声明函|承诺函|业绩|合同|参数|报价表|偏离表|方案|扫描件|复印件", text)):
        return "platform_external"
    return None


def build_manual_checklist_findings(checkpoints: list[dict]) -> list[FindingDraft]:
    groups = {"manual_seal": [], "platform_external": []}
    for cp in checkpoints:
        if kind := manual_scope(cp):
            groups[kind].append(cp)

    findings = []
    for kind, group in groups.items():
        if not group:
            continue
        group.sort(key=lambda cp: (cp.get("code") or "", cp.get("summary") or ""))
        if kind == "manual_seal":
            tag = "【封装前人工自检】"
            title = "【封装前签字盖章自检清单】"
            instruction = "请在封装前逐项人工自检签字、盖章、骑缝章及电子签章是否齐全"
        else:
            tag = "【平台另交】"
            title = "【电子投标平台另交材料自检清单】"
            instruction = "请登录电子投标平台，核对以下需在平台另交的材料是否已提交"
        count = f"（共 {len(group)} 项）"
        lines = [f"{instruction}{count}："]
        for cp in group[:30]:
            summary = (cp.get("summary") or "").strip().removeprefix(tag).strip()
            clean_summary = " ".join(summary.splitlines())[:48]
            lines.append(f"- {cp.get('code') or ''}：{clean_summary}")
        if len(group) > 30:
            lines.append(f"……其余 {len(group) - 30} 项请对照招标要点表逐一核对")
        # 指纹覆盖未展示的项目，且不受编号重排影响。
        hashes = sorted(cp.get("content_hash") or cp.get("summary") or "" for cp in group)
        payload = json.dumps([kind, hashes], ensure_ascii=False, separators=(",", ":"))
        group_hash = hashlib.sha256(payload.encode()).hexdigest()
        findings.append(FindingDraft(
            finding_type="compliance_gap", level="need_human",
            checkpoint_snapshot_text=title + count, diff_reason="\n".join(lines),
            base_fingerprint=compute_base_fingerprint(group_hash, [], "compliance_gap", "need_human"),
        ))
    return findings


def skip_retrieval(checkpoint: dict) -> bool:
    scope = (checkpoint.get("structured_spec_json") or {}).get("scope")
    return scope == "non_bid_rule" or manual_scope(checkpoint) is not None


def is_low_risk(checkpoint: dict) -> bool:
    spec = checkpoint.get("structured_spec_json") or {}
    return (checkpoint["severity"] in ("commercial", "format")
            and (spec.get("proof_required") or "none") == "none")


def _normalize_quote(text: str) -> tuple[str, list[int]]:
    # 先展开兼容字符并去空白，避免把跨行的「12. 5」当作「125」。
    parts, offsets = [], []
    for index, char in enumerate(text):
        normalized = unicodedata.normalize("NFKC", char).translate(_QUOTE_SYMBOLS).casefold()
        for part in normalized:
            if not part.isspace():
                parts.append(part)
                offsets.append(index)
    compact = "".join(parts)
    # 只忽略包围文本的尖括号，保留数值比较和等号。
    brackets = {i for m in re.finditer(r"<(?![.\d])[^<>=]*>(?![=\d])", compact)
                for i in (m.start(), m.end() - 1)}
    chars, indices = [], []
    for i, part in enumerate(compact):
        if part in _QUOTE_PUNCTUATION or i in brackets:
            continue
        if part == "." and not compact[i + 1:i + 2].isdigit():
            continue
        # 保留单位、分数中的斜杠，忽略表格分隔符。
        if part == "/" and not (compact[i - 1:i].isalnum() and compact[i + 1:i + 2].isalnum()):
            continue
        chars.append(part)
        indices.append(offsets[i])
    return "".join(chars), indices


def _one_char_match(quote: str, raw: str) -> int:
    if not 10 <= len(quote) <= 60:
        return -1
    mid = len(quote) // 2
    for offset, anchor in ((0, quote[:mid]), (mid, quote[mid:])):
        pos = raw.find(anchor)
        while pos >= 0:
            start = pos - offset
            if 0 <= start <= len(raw) - len(quote):
                window = raw[start:start + len(quote)]
                diffs = [(a, b) for a, b in zip(quote, window) if a != b]
                if len(diffs) == 1 and all(c.isalpha() and c not in "不无非未" for c in diffs[0]):
                    return start
            pos = raw.find(anchor, pos + 1)
    return -1


def _evidence(ref, page, *, exact_start=None):
    compact_quote = re.sub(r"\s+", "", ref.quote)
    if not page or (exact_start is None and not 8 <= len(compact_quote) <= 100):
        return None
    raw = page["extracted_text"] or ""
    # 规则直接截取原文，短声明也有精确坐标。模型引文仍须通过原长度及定位核验。
    if exact_start is not None and not raw.startswith(ref.quote, exact_start):
        return None
    start = exact_start if exact_start is not None else raw.find(ref.quote)
    if start >= 0:
        end = start + len(ref.quote)
    else:
        # 行框使用原文下标，去空白匹配后需分别还原两端。
        chars, orig_indices = [], []
        for index, char in enumerate(raw):
            if not char.isspace():
                chars.append(char)
                orig_indices.append(index)
        compact_raw = "".join(chars)
        c_start = compact_raw.find(compact_quote)
        if c_start >= 0:
            c_end = c_start + len(compact_quote)
            start, end = orig_indices[c_start], orig_indices[c_end - 1] + 1
        else:
            norm_quote, _ = _normalize_quote(ref.quote)
            if len(norm_quote) < 6:
                return None
            norm_raw, orig_indices = _normalize_quote(raw)
            pos = norm_raw.find(norm_quote)
            if pos < 0:
                pos = _one_char_match(norm_quote, norm_raw)
            if pos < 0:
                return None
            start = orig_indices[pos]
            end = orig_indices[pos + len(norm_quote) - 1] + 1
    boxes = None
    if page["parse_route"] == "native":
        boxes = [line["bbox"] for line in page.get("bbox_index_json") or []
                 if line["start"] < end and line["end"] > start] or None
    return {
        "bid_doc_id": str(ref.doc_id), "bid_page": ref.page,
        "page_content_sha256": page["page_content_sha256"], "bbox_json": boxes,
    }


def _deadline_date(value: datetime | date | str | None) -> str | None:
    try:
        if isinstance(value, str):
            value = datetime.fromisoformat(value.strip())
        if isinstance(value, datetime):
            if value.tzinfo is not None:
                value = value.astimezone(timezone(timedelta(hours=8)))
            value = value.date()
        return value.isoformat() if isinstance(value, date) else None
    except (ValueError, OverflowError):
        return None


_CERTIFICATE = re.compile(
    r"证书|许可证|认证|资质|营业执照|注册证|合格证|执业资格|安全生产许可|ISO|GB/T\s*19001|YY/T", re.I,
)
_CERTIFICATE_CODE = re.compile(
    r"(?:ISO/IEC\s*27001|ISO\s*(?:27001|9001|13485|14001|20000|45001)|GB/T\s*19001|YY/T\s*0287)(?!\d)", re.I,
)
_CERTIFICATE_TITLE = re.compile(
    r"质量管理体系认证证书|信息安全管理体系认证证书|信息技术服务管理体系认证证书|环境管理体系认证证书|"
    r"职业健康安全管理体系认证证书|医疗器械经营许可证|医疗器械生产许可证|医疗器械注册证|安全生产许可证|"
    r"建筑业企业资质证书|特种作业操作证|营业执照"
)
_CERTIFICATE_PREFIX = re.compile(
    r"提供|随标附|具备|持有|提交|出具|有效的|附件[一二三四五六七八九十\d]*|第\d+页"
)
_GENERIC_CERTIFICATE_TITLE = re.compile(
    r"[\u4e00-\u9fff]{2,14}(?:管理体系认证证书|体系认证证书|认证证书|许可证|注册证|资质证书|合格证|执业资格证|操作证)"
)
_OTHER_TERM = re.compile(
    r"长期|永久|投标有效期|合同(?:履行|期限?|有效期|起止)|服务期|质保期|维保|运维|业绩|竣工|验收|中标|"
    r"发证日|签发日|成立日|税款所属期|缴费|审计|开标|截标"
)
_EXPIRY_PREFIX = re.compile(r"(?:至|有效期限?截止|有效期届满|到期)(?:日期|时间|日)?[:为]*$")
_DATE_TEXT = re.compile(
    r"(?<!\d)(?:\d{4}年\d{1,2}月\d{1,2}日|\d{4}(?P<sep>[-./])\d{1,2}(?P=sep)\d{1,2})(?!\d)"
)
_EXPIRED = re.compile(r"过期|失效|届满|早于")


def _calendar_dates(text):
    for match in _DATE_TEXT.finditer(text):
        try:
            value = date(*map(int, re.findall(r"\d+", match[0])))
        except ValueError:
            continue
        yield match.start(), value


def _certificate_label(text: str, clause: str) -> str:
    """证名和代号分别优先取到期日所在短句，缺失时再查整页。"""
    code = title = ""
    for source in (clause, text):
        if not code and (match := _CERTIFICATE_CODE.search(source)):
            code = re.sub(r"\s*(\d+)$", r" \1", match[0].upper())
        if not title:
            match = _CERTIFICATE_TITLE.search(source)
            if not match:
                # 将套话替换为分隔符，避免正文与证名粘连。
                match = _GENERIC_CERTIFICATE_TITLE.search(_CERTIFICATE_PREFIX.sub(" ", source))
            if match:
                title = match[0]
        if title and code:
            break
    if not title:
        return f"{code}认证证书" if code else "证照或认证"
    if not code or code in title:
        return title
    # 超长通用名称保留开头和证照类型，标准代号完整显示。
    available = 32 - len(code) - 2
    if len(title) > available:
        title = title[:available - 9] + "…" + title[-8:]
    return f"{title}（{code}）"


def check_expired_certificates(
    pages: list[dict], bid_deadline: datetime | date | str | None,
    existing_findings: list[FindingDraft] | None = None,
) -> list[FindingDraft]:
    deadline = _deadline_date(bid_deadline)
    if not deadline:
        return []
    cutoff = date.fromisoformat(deadline)
    reported_pages = set()
    reported_dates = set()
    for finding in existing_findings or []:
        reason = re.sub(r"\s+", "", finding.diff_reason or "")
        if _EXPIRED.search(reason):
            for ref in finding.evidence_refs_json:
                doc = ref.get("bid_doc_id")
                reported_pages.add((str(doc) if doc else None, ref.get("bid_page")))
        if _EXPIRED.search(reason) or re.search(r"到期|有效期", reason):
            reported_dates.update(value for _, value in _calendar_dates(reason))

    findings = []
    seen = set()
    for page in pages:
        raw = page.get("extracted_text") or ""
        if (page.get("parse_status", "ok") != "ok" or page.get("readable") is False
                or not raw or is_toc_page(raw)):
            continue
        text = unicodedata.normalize("NFKC", raw)
        if not _CERTIFICATE.search(text):
            continue
        doc, number = str(page["document_id"]), page["page_no"]
        if (doc, number) in reported_pages or (None, number) in reported_pages:
            continue
        for clause in re.split(r"[,。;！!？?\r\n]", text):
            clause = re.sub(r"[\s|]+", "", clause)
            if _OTHER_TERM.search(clause):
                continue
            for start, expiry in _calendar_dates(clause):
                key = (doc, number, expiry)
                if (expiry >= cutoff or expiry in reported_dates or key in seen
                        or not _EXPIRY_PREFIX.search(clause[:start])):
                    continue
                seen.add(key)
                label = _certificate_label(text, clause)
                findings.append(FindingDraft(
                    finding_type="compliance_gap", level="yellow",
                    diff_reason=f"第{number}页{label}有效期至{expiry}，早于截标日{deadline}，请核对是否已续期。",
                    evidence_refs_json=[{"bid_doc_id": doc, "bid_page": number,
                                         "page_content_sha256": page["page_content_sha256"]}],
                ))
    return findings


def _verified_refs(parsed, by_key):
    refs = []
    has_body_quote = False
    for ref in parsed.evidence_refs:
        page = by_key.get((str(ref.doc_id), ref.page))
        if evidence := _evidence(ref, page):
            refs.append(evidence)
            has_body_quote |= not is_toc_page(page["extracted_text"])
    return refs, has_body_quote


_DAY_UNIT = r"日历天|日历日|自然日|工作日|天|日(?!历)"
_DURATION = rf"(?<![\d.年月])(?P<days>\d{{1,5}})\s*(?:个\s*)?(?P<unit>{_DAY_UNIT})"
_CHANGE = r"(?:更新|修改|调整|变更|改)为"
_REVISION = rf"(?:由\s*(?:原稿|原先|原来|之前)?\s*)?\d+\s*(?:个\s*)?(?:{_DAY_UNIT})\s*{_CHANGE}\s*"
_START = (r"(?:自|从)?(?:投标截止|递交投标文件截止|开标|合同签订|签订合同|合同生效|接到通知|收到通知|"
          r"\d{4}年\d{1,2}月\d{1,2}日)(?:时间|日期)?(?:之日|当日|日)?(?:起算|起|后)")
_MINIMUM = r"(?:不得短于|不得少于|不得低于|不少于|不低于|不短于|至少|须为|应为|须承诺)"
_VALIDITY_LIMIT = re.compile(
    rf"投标有效期限?[：:为]*(?:{_START})?[，,]?应?{_MINIMUM}为?(?:{_START})?{_DURATION}"
)
_DELIVERY_TOPIC = re.compile(r"交货|供货|履约期限|履约时间|实施工期|送达|到货|完工")
_EXCLUDED_REQUIREMENT = re.compile(r"质保|保修|维保|试运行|违约金|付款|结算|发票|响应时间|退还")
_DELIVERY_LIMIT = re.compile(_DURATION)
_LIMIT_PREFIX = re.compile(
    rf"(?:交货期?|供货期?|履约期限|履约时间|实施工期|送达|到货|完工)(?:限|时间)?[:：为]*"
    rf"(?:{_START})?(?:不得超过|不超过|最长为|须在|在|为)?$"
)
_MILESTONE = re.compile(
    r"(?:之?内)?(?:完成)?(?:全部|所有)?(?:设备|货物)?(?:的)?(?:交货|供货|送达|到货|完工|安装|调试|验收|交付)"
)
_EXCLUDED_CONTEXT = re.compile(r"试运行|质保|保修|维保|违约|响应|延迟")
# 只匹配声明紧跟的数字。修订前缀随原文一起匹配，取值只取“为”后面的新天数。
_DECLARATION = (rf"\s*(?:(?:承诺为?|共计|为|是)\s*)?(?:[:：|]\s*)?(?:{_START}\s*(?:为\s*)?)?"
                rf"(?:{_REVISION})*{_DURATION}(?!\s*{_CHANGE})")
_VALIDITY = re.compile(rf"(?P<label>投标有效期(?:限)?){_DECLARATION}")
_DELIVERY = re.compile(rf"(?P<label>总计划工期|总工期|计划工期|实施工期|履约工期|交货期){_DECLARATION}")


def _duration(match):
    unit = "workday" if match["unit"] == "工作日" else "calendar_day"
    return int(match["days"]), unit


def _numeric_rule(body):
    text = re.sub(r"\s+", "", body)
    if match := _VALIDITY_LIMIT.search(text):
        days, unit = _duration(match)
        if 15 <= days <= 365 and unit == "calendar_day":
            return _VALIDITY, days, unit
    if not _DELIVERY_TOPIC.search(text) or _EXCLUDED_REQUIREMENT.search(text):
        return None
    limits = []
    for match in _DELIVERY_LIMIT.finditer(text):
        before, after = text[max(0, match.start() - 48):match.start()], text[match.end():match.end() + 20]
        if re.search(r"(?:不少于|不得少于|不低于|至少|不短于|不得短于)$", before) or after.startswith("以上"):
            continue
        if _MILESTONE.match(after) or _LIMIT_PREFIX.search(before):
            limits.append(_duration(match))
    # 混用工作日和日历天时无法确定整体上限。
    if limits and len({unit for _, unit in limits}) == 1:
        days, unit = max(limits)
        return _DELIVERY, days, unit
    return None


def _check_cross_page_numeric_guardrail(body, scan_pages):
    rule = _numeric_rule(body)
    if not rule:
        return None
    pattern, limit, unit = rule
    validity = pattern is _VALIDITY
    for page in scan_pages:
        raw = page["extracted_text"] or ""
        if is_toc_page(raw):
            continue
        for match in pattern.finditer(raw):
            days, actual_unit = _duration(match)
            if actual_unit != unit or (days >= limit if validity else days <= limit):
                continue
            # 仅考察同一分句，避免独立的售后说明遮掉工期冲突。
            before = re.split(r"[，,。；;\n]", raw[max(0, match.start() - 32):match.start()])[-1]
            after = re.split(r"[，,。；;\n]", raw[match.end():match.end() + 32])[0]
            if re.search(r"(?:原稿|原先|原来|之前|原定|原)\s*[:：]?\s*$", before) or "已作废" in after:
                continue
            if not validity and _EXCLUDED_CONTEXT.search(before + after):
                continue
            ref = SourceRefDraft(doc_id=UUID(str(page["document_id"])), page=page["page_no"], quote=match[0])
            evidence = _evidence(ref, page, exact_start=match.start())
            if not evidence:
                continue
            label = "工作日" if unit == "workday" else "日历天"
            bound = "投标有效期至少" if validity else "交货或履约总工期最多"
            gap = "短于要求" if validity else "超过要求"
            reason = (f"招标要求{bound}{limit}个{label}，投标文件第{ref.page}页写明"
                      f"{match['label']}为{days}个{label}，{gap}。")
            return reason, [evidence]
    return None


_PAGE_NUMBER = re.compile(r"第\d+页|\d+|[-—–]+\d+[-—–]+")
_TABLE_SEPARATOR = re.compile(r"\|?:?-+:?(?:\|:?-+:?)*\|?")


def _readable_scan_titles(pool: list[dict]) -> str:
    headers = set()
    if len(pool) >= 3:
        # 同一页重复入池不能把自己的标题变成跨页页眉。
        first_seen = {}
        for page in pool:
            lines = (page.get("extracted_text") or "").splitlines()
            first = next(("".join(line.split()) for line in lines if line.strip()), "")
            if first and first_seen.setdefault(first, page["page_no"]) != page["page_no"]:
                headers.add(first)

    titles = {}
    for page in pool:
        number = page["page_no"]
        if page.get("parse_route") != "vlm" or number in titles:
            continue
        for line in (page.get("extracted_text") or "").splitlines():
            key = "".join(line.split())
            if not key or key in headers or key.endswith("投标文件"):
                continue
            if _PAGE_NUMBER.fullmatch(key) or _TABLE_SEPARATOR.fullmatch(key):
                continue
            clean = "".join(c for c in line if c.isspace() or (c.isprintable() and c not in "<>\"';&"))
            title = " ".join(clean.split())[:24].rstrip()
            if title:
                titles[number] = title
                break
    return ";".join(f"{n}:{titles[n]}" for n in sorted(titles)) or "none"


def _page_nos(numbers: set[int]) -> str:
    return ",".join(map(str, sorted(numbers))) or "none"


def _sent_attrs(pages: list[dict]) -> str:
    sent = {p["page_no"] for p in pages}
    return f'sent_pages="{len(pages)}" sent_page_nos="{_page_nos(sent)}"'


def _overview(pages, all_pages, unreadable_pages, *, include_sent: bool) -> str:
    pool = pages if all_pages is None else all_pages
    sent = _sent_attrs(pages) + " " if include_sent else ""
    scans = {p["page_no"] for p in pool if p.get("parse_route") == "vlm"}
    unreadable = set(unreadable_pages or ())
    readable_count = len(pages) if all_pages is None else len({p["page_no"] for p in pool})
    return (
        f'<bid_overview total_pages="{readable_count + len(unreadable)}" {sent}'
        f'readable_scan_pages="{_page_nos(scans)}" unreadable_pages="{_page_nos(unreadable)}" '
        f'readable_scan_titles="{_readable_scan_titles(pool) if scans else "none"}"/>'
    )


def _format_bid_overview(pages: list[dict], all_pages: list[dict] | None,
                         unreadable_pages: list[int] | None) -> str:
    return _overview(pages, all_pages, unreadable_pages, include_sent=True)


def _excluded_by_switch(condition: str, switches: TenderSwitchesDraft | None) -> bool:
    """只有项目约定本身能否定的单一前提，才无需另找投标方引文。"""
    if not switches:
        return False
    match = re.fullmatch(
        r"(?:若|如果|如|当)?(?:本项目|该项目)?(允许|接受|不允许|不接受|禁止)(进口产品|联合体)(?:投标)?(?:时)?[，。]?",
        re.sub(r"\s+", "", condition),
    )
    if not match:
        return False
    value = switches.allow_import if match[2] == "进口产品" else switches.allow_consortium
    return value == ("no" if match[1] in ("允许", "接受") else "yes")


Tier = Literal["red", "yellow", "low_risk"]


def _readable_pages(pages):
    return [p for p in pages if p.get("parse_status", "ok") == "ok" and (p.get("extracted_text") or "").strip()]


def should_use_full_bid_prefix(pages: list[dict], *, max_pages: int = 50, max_chars: int = 38000) -> bool:
    readable = _readable_pages(pages)
    return 0 < len(readable) <= max_pages and sum(len(p["extracted_text"]) for p in readable) <= max_chars


def _page_key(page):
    return str(page["document_id"]), int(page["page_no"])


def build_static_bid_cache_key(tenant_id, pages: list[dict], tender_switches: dict | None = None) -> str:
    identities = sorted((*_page_key(p), p.get("page_content_sha256") or p["extracted_text"]) for p in pages)
    payload = json.dumps([str(tenant_id), identities, tender_switches or {}],
                         ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()[:32]


@dataclass(frozen=True)
class CheckpointBatch:
    batch_id: str
    tier: Tier
    category: str
    checkpoints: tuple[dict, ...]
    pages: tuple[dict, ...] = ()


def checkpoint_tier(cp: dict) -> Tier:
    if cp["severity"] == "red":
        return "red"
    return "low_risk" if is_low_risk(cp) else "yellow"


def _checkpoint_key(cp):
    return cp.get("category") or "", cp.get("code") or "", str(cp["id"])


def _groups(checkpoints, red_batch_size, yellow_batch_size, low_risk_batch_size, *, by_category):
    groups = defaultdict(list)
    for cp in checkpoints:
        if not skip_retrieval(cp):
            category = (cp.get("category") or "") if by_category else ""
            groups[checkpoint_tier(cp), category].append(cp)
    for tier, size in (("red", red_batch_size), ("yellow", yellow_batch_size), ("low_risk", low_risk_batch_size)):
        if size < 1:
            raise ValueError("批次大小必须为正数")
        for t, category in sorted(groups):
            if tier == t:
                yield tier, category, size, sorted(groups[t, category], key=_checkpoint_key)


def plan_checkpoint_batches(
    checkpoints: list[dict], *, red_batch_size=DEFAULT_RED_BATCH_SIZE,
    yellow_batch_size=DEFAULT_YELLOW_BATCH_SIZE, low_risk_batch_size=DEFAULT_LOW_RISK_BATCH_SIZE,
) -> list[CheckpointBatch]:
    batches = []
    for tier, _, size, group in _groups(
        checkpoints, red_batch_size, yellow_batch_size, low_risk_batch_size, by_category=False,
    ):
        start = 0
        while start < len(group):
            end = min(start + size, len(group))
            # 档内最后两批能各放至少 4 条时，避免余下 1–3 条独占一批。
            if 0 < len(group) - end < 4 and len(group) - start >= 8:
                end = len(group) - 4
            items = tuple(group[start:end])
            categories = {cp.get("category") or "" for cp in items}
            category = categories.pop() if len(categories) == 1 else ""
            batches.append(CheckpointBatch(f"B{len(batches)+1:03}", tier, category, items))
            start = end
    return batches


def plan_page_cluster_batches(
    checkpoints: list[dict], pages_by_id: dict[str, list[dict]], *,
    red_batch_size=DEFAULT_RED_BATCH_SIZE, yellow_batch_size=DEFAULT_YELLOW_BATCH_SIZE,
    low_risk_batch_size=DEFAULT_LOW_RISK_BATCH_SIZE, max_cluster_pages=14,
) -> list[CheckpointBatch]:
    batches = []
    for tier, category, size, group in _groups(
        checkpoints, red_batch_size, yellow_batch_size, low_risk_batch_size, by_category=True,
    ):
        remaining = {str(cp["id"]): cp for cp in group}
        page_sets = {key: {_page_key(p): p for p in pages_by_id.get(key, [])} for key in remaining}
        while remaining:
            seed = next(iter(remaining))
            cluster = [remaining.pop(seed)]
            pages = page_sets[seed].copy()
            # 未召回页的要点不能借其他要点的页放行。并列时沿用 code、id 顺序。
            while len(cluster) < min(size, 6) and len(pages) <= max_cluster_pages:
                candidates = (k for k in remaining if bool(page_sets[k]) == bool(pages)
                              and len(pages.keys() | page_sets[k].keys()) <= max_cluster_pages)
                best = max(candidates, key=lambda k: len(pages.keys() & page_sets[k].keys()), default=None)
                if best is None:
                    break
                cluster.append(remaining.pop(best))
                pages.update(page_sets[best])
            batches.append(CheckpointBatch(
                f"B{len(batches)+1:03}", tier, category, tuple(sorted(cluster, key=_checkpoint_key)),
                tuple(pages[k] for k in sorted(pages)),
            ))
    return batches


@dataclass(frozen=True)
class BatchReviewResult:
    results: dict[str, CheckpointReviewResult]
    cost_cny: Decimal
    fallback_single_count: int = 0
    recheck_batch_calls: int = 0
    recheck_fallback_count: int = 0


def _check_stop(should_stop):
    if should_stop and should_stop():
        raise CancelledError()


@dataclass
class _ReviewCalls:
    client: ModelClient
    should_stop: Callable[[], bool] | None
    on_cost: Callable[[Decimal], None] | None
    cost: Decimal = Decimal(0)
    recheck_batch_calls: int = 0

    def charge(self, amount):
        self.cost += amount
        if self.on_cost:
            self.on_cost(amount)

    def call(self, request):
        for attempt in range(2):
            _check_stop(self.should_stop)
            if request.purpose == "stage3_checkpoint_batch_recheck":
                self.recheck_batch_calls += 1
            try:
                response = self.client.call(replace(request, should_stop=self.should_stop))
            except ModelOutputError as exc:
                self.charge(exc.cost_cny)
                _check_stop(self.should_stop)
                if attempt:
                    # 已由回调即时入账的费用不能在 Worker 异常处理中再收一次。
                    exc.cost_cny = Decimal(0) if self.on_cost else self.cost
                    raise
            else:
                self.charge(response.usage.cost_cny)
                _check_stop(self.should_stop)
                return response.parsed


def _review_prefix(pages, all_pages, unreadable_pages, tender_switches):
    context = []
    switches = None
    if tender_switches:
        try:
            switches = TenderSwitchesDraft.model_validate(tender_switches)
            context.append(switches.as_xml(compact=True))
        except ValidationError:
            logging.getLogger(__name__).warning("项目总开关格式异常，按未知继续核查")
    ordered = sorted(pages, key=_page_key)
    context.append(_overview(ordered, all_pages, unreadable_pages, include_sent=False))
    context.extend(map(wrap_bid_page, ordered))
    by_key = {_page_key(p): p for p in ordered}
    # 按文件和物理页去重；未读出文字的页不计入可送审范围。
    candidates = len(by_key) if all_pages is None else len({_page_key(p) for p in _readable_pages(all_pages)})
    truncated = "true" if len(by_key) < candidates else "false"
    context.append(f'<sent_scope {_sent_attrs(ordered)} candidate_pages="{candidates}" truncated="{truncated}"/>')
    return "\n".join(context), switches, by_key


def _requirement(cp):
    value = (cp.get("structured_spec_json") or {}).get("requirement")
    return value if isinstance(value, str) and value.strip() else cp["summary"]


def _checkpoint_xml(cp, bid_deadline, cid=None):
    attrs = {"cid": cid} if cid else {}
    attrs["severity"] = cp["severity"]
    if deadline := _deadline_date(bid_deadline):
        attrs["bid_deadline"] = deadline
    spec = cp.get("structured_spec_json") or {}
    for key, attr in (("condition", "condition"), ("proof_required", "proof_required"),
                      ("section_path", "section"), ("section_authority", "authority")):
        if isinstance(spec.get(key), str) and spec[key].strip():
            attrs[attr] = spec[key]
    return wrap_untrusted_document(_requirement(cp), tag="checkpoint", attrs=attrs)


def _build_checkpoint_finding(cp, reason, refs, level="need_human"):
    if not reason:
        return []
    return [FindingDraft(
        "compliance_gap", level, reason, cp["id"], cp["lineage_id"], cp["summary"], refs,
        compute_base_fingerprint(cp["content_hash"], refs, "compliance_gap", level),
    )]


def _is_quantitative_yellow(cp: dict) -> bool:
    if cp["severity"] != "yellow":
        return False
    spec = cp.get("structured_spec_json") or {}
    return any(
        isinstance(text, str) and re.search(r"[▲△]|\d+(?:\.\d+)?\s*(?:小时|分钟|天|日历天|工作日|个月|年|人|名|次)", text)
        for text in (cp.get("summary"), spec.get("requirement"))
    )


def _needs_recheck(cp, parsed, has_body_quote):
    spec = cp.get("structured_spec_json") or {}
    return (parsed.status == "pass" and has_body_quote and "前提不适用" not in parsed.diff_reason
            and (cp["severity"] == "red"
                 or (cp["severity"] == "yellow" and spec.get("proof_required") == "evidence_doc")
                 or _is_quantitative_yellow(cp)))


def _counter_refs(answer, by_key):
    # 反方推翻初审须有逐字依据，不沿用初审的单字容错。
    refs = []
    for ref in answer.evidence_refs:
        page = by_key.get((str(ref.doc_id), ref.page))
        if page and ref.quote in (page["extracted_text"] or ""):
            if location := _evidence(ref, page):
                refs.append(location)
    return refs


def _review_trace(initial, counter, fallback=None):
    if counter is None:
        return None
    trace = {"initial": initial.model_dump(mode="json")}
    if fallback is not None:
        trace["batch_counter"] = fallback.model_dump(mode="json")
    if isinstance(counter, ModelError):
        trace["error"] = type(counter).__name__
    else:
        trace["counter"] = counter.model_dump(mode="json")
    return trace


def _is_optional_non_red_condition(cp: dict, condition: str) -> bool:
    # 强制词优先，包括含有“强制”的“非强制”。
    if re.search(r"进口|联合体|专门面向|预留|强制", condition):
        return False
    return is_low_risk(cp) or bool(re.search(r"残疾人福利性单位|监狱企业|优先采购|可选加分|多包", condition))


def _is_star_checkpoint(cp: dict) -> bool:
    return bool(cp.get("is_star_clause")) or any(
        isinstance(ref, dict) and ref.get("is_star_clause") for ref in cp.get("source_refs_json") or []
    )


def _finalize_parsed_checkpoint(cp, parsed, verified, counter, *, by_key, switches, scan_pages):
    refs, has_body_quote = verified
    reason = None
    level = "need_human"
    inapplicable = "前提不适用" in parsed.diff_reason
    if parsed.status == "pass":
        spec = cp.get("structured_spec_json") or {}
        condition = spec.get("condition")
        authority = spec.get("section_authority")
        # 这两类区块单独把关，避免红灯或星号经通用前提豁免放行。
        section_check = not parsed.evidence_refs and authority in ("background_info", "general_template")
        if section_check:
            if cp["severity"] != "red" and not _is_star_checkpoint(cp):
                if authority == "background_info" and "不适用" in parsed.diff_reason:
                    return []
                if (authority == "general_template" and ("通用范本不适用" in parsed.diff_reason or inapplicable)
                        and (_excluded_by_switch(condition if isinstance(condition, str) else "", switches)
                             or is_low_risk(cp))):
                    return []
        elif inapplicable and not parsed.evidence_refs and isinstance(condition, str):
            if _excluded_by_switch(condition, switches):
                return []
            if (cp["severity"] != "red" and condition.strip() not in ("", "无前提")
                    and _is_optional_non_red_condition(cp, condition)):
                return []
        if not refs:
            if not section_check and is_low_risk(cp) and ((inapplicable and not condition) or any(
                (page := by_key.get((str(r.doc_id), r.page))) is not None
                and not is_toc_page(page["extracted_text"] or "")
                for r in parsed.evidence_refs
            )):
                return []
            reason = "未能核实投标文件引文，请人工核对原文。"
        elif not has_body_quote:
            reason = "引文只出现在目录中，请人工核对正文是否已响应。"
        elif counter is not None and not isinstance(counter, ModelError) and counter.status == "pass":
            inapplicable |= "前提不适用" in counter.diff_reason
        elif isinstance(counter, ModelError):
            level = "red" if cp["severity"] == "red" else "need_human"
            failed = FindingDraft(
                "check_failed", level, "系统未完成核查，请人工核对（初审通过，但反方复核未能完成）",
                cp["id"], cp["lineage_id"], cp["summary"], refs,
                compute_base_fingerprint(cp["content_hash"], refs, "check_failed", level),
            )
            # 独立的确定性数值冲突仍须报告，不将复核故障当作冲突依据。
            if level == "red" and (conflict := _check_cross_page_numeric_guardrail(_requirement(cp), scan_pages)):
                return [failed, *_build_checkpoint_finding(cp, *conflict, level="red")]
            return [failed]
        elif counter is not None and counter.status != "pass":
            counter_refs = _counter_refs(counter, by_key)
            if counter.status == "need_human" or (counter.evidence_refs and not counter_refs):
                reason = f"初审通过，反方异议：{counter.diff_reason}"
                if len(counter_refs) < len(counter.evidence_refs):
                    reason += "（引文未能自动核实，请人工核对原文）"
                return _build_checkpoint_finding(cp, reason, counter_refs)
            parsed, refs = counter, counter_refs
    if parsed.status == "gap" and parsed.evidence_refs and not refs:
        reason = f"{parsed.diff_reason}（注：引文未能自动核实，请人工核对原文）"
    elif parsed.status != "pass":
        reason = parsed.diff_reason
        if len(refs) < len(parsed.evidence_refs):
            reason += "（注：部分引文未能自动定位，请核对原文）"
        if parsed.status == "gap":
            level = "red" if cp["severity"] == "red" else "yellow"
    if cp["severity"] == "red" and level == "need_human" and not inapplicable:
        if conflict := _check_cross_page_numeric_guardrail(_requirement(cp), scan_pages):
            reason, refs = conflict
            level = "red"
    return _build_checkpoint_finding(cp, reason, refs, level)


def _single_counter(calls, request, *, propagate_errors=True):
    try:
        return calls.call(replace(
            request, purpose="stage3_checkpoint_recheck",
            user_prompt=request.user_prompt + "\n" + STAGE3_RED_PASS_RECHECK_TAIL_PROMPT,
        ))
    except ModelError as exc:
        if propagate_errors and isinstance(exc, ModelTransientError):
            raise
        return exc


def review_single_checkpoint(
    checkpoint: dict, pages: list[dict], *, tenant_id, model_client: ModelClient,
    bid_deadline: datetime | date | str | None = None, red_pass_recheck: bool = False,
    all_pages: list[dict] | None = None, unreadable_pages: list[int] | None = None,
    tender_switches: dict | None = None, emit_manual: bool = True,
    cache_key: str | None = None, reasoning_effort: str | None = None,
    should_stop=None, on_cost=None, propagate_recheck_errors: bool = False,
) -> CheckpointReviewResult:
    scope = (checkpoint.get("structured_spec_json") or {}).get("scope")
    manual = manual_scope(checkpoint)
    if scope == "non_bid_rule" or (not emit_manual and manual is not None):
        return CheckpointReviewResult([])
    reason = _MANUAL_REASONS.get(manual)
    if reason or not pages:
        return CheckpointReviewResult(_build_checkpoint_finding(
            checkpoint, reason or "未找到相关投标文件页面，请人工核对是否已响应。", [],
        ))
    calls = _ReviewCalls(model_client, should_stop, on_cost)
    prefix, switches, by_key = _review_prefix(pages, all_pages, unreadable_pages, tender_switches)
    request = ModelRequest(
        tenant_id, STAGE3_CHECKPOINT_SYSTEM_PROMPT, prefix + "\n" + _checkpoint_xml(checkpoint, bid_deadline),
        response_model=CheckpointReviewOutput, purpose="stage3_checkpoint",
        cache_key=cache_key, reasoning_effort=reasoning_effort,
    )
    parsed = calls.call(request)
    verified = _verified_refs(parsed, by_key)
    counter = None
    if red_pass_recheck and _needs_recheck(checkpoint, parsed, verified[1]):
        counter = _single_counter(calls, request, propagate_errors=propagate_recheck_errors)
    findings = _finalize_parsed_checkpoint(
        checkpoint, parsed, verified, counter, by_key=by_key, switches=switches,
        scan_pages=pages if all_pages is None else all_pages,
    )
    return CheckpointReviewResult(findings, calls.cost, _review_trace(parsed, counter))


def _batch_answers(calls, request, expected, *, recheck=False):
    try:
        parsed = calls.call(request)
    except ModelOutputError:
        if recheck:
            raise
        return {}
    rows = defaultdict(list)
    for row in parsed.results:
        if row.cid in expected:
            rows[row.cid].append(row)
    # 不按返回位置猜归属。无法识别的编号不抵扣任何应审条目。
    return {cid: items[0] for cid, items in rows.items()
            if len(items) == 1}


def review_checkpoint_batch(
    checkpoints: list[dict], pages: list[dict], *, tenant_id, model_client: ModelClient,
    bid_deadline: datetime | date | str | None = None, red_pass_recheck: bool = False,
    all_pages: list[dict] | None = None, unreadable_pages: list[int] | None = None,
    tender_switches: dict | None = None, emit_manual: bool = True,
    cache_key: str | None = None, reasoning_effort: str | None = None,
    should_stop=None, on_cost=None, propagate_recheck_errors: bool = True,
) -> BatchReviewResult:
    calls = _ReviewCalls(model_client, should_stop, on_cost)
    results = {}

    def single(cp):
        try:
            result = review_single_checkpoint(
                cp, pages, tenant_id=tenant_id, model_client=model_client, bid_deadline=bid_deadline,
                red_pass_recheck=red_pass_recheck, all_pages=all_pages, unreadable_pages=unreadable_pages,
                tender_switches=tender_switches, emit_manual=emit_manual, cache_key=cache_key,
                reasoning_effort=reasoning_effort, should_stop=should_stop, on_cost=calls.charge,
                propagate_recheck_errors=propagate_recheck_errors,
            )
        except ModelOutputError as exc:
            if not on_cost:
                exc.cost_cny = calls.cost
            raise
        results[str(cp["id"])] = replace(result, cost_cny=Decimal(0))

    active = []
    for cp in checkpoints:
        _check_stop(should_stop)
        if not pages or skip_retrieval(cp):
            single(cp)
        else:
            active.append(cp)
    if len(active) <= 1:
        if active:
            single(active[0])
        return BatchReviewResult(results, calls.cost)

    prefix, switches, by_key = _review_prefix(pages, all_pages, unreadable_pages, tender_switches)
    expected = {f"C{i:02}": cp for i, cp in enumerate(active, 1)}

    def batch_request(items, *, recheck=False):
        tail = STAGE3_BATCH_RECHECK_TAIL_PROMPT if recheck else STAGE3_BATCH_CHECKPOINT_TAIL_PROMPT
        prompts = [_checkpoint_xml(cp, bid_deadline, cid) for cid, cp in items.items()]
        return ModelRequest(
            tenant_id, STAGE3_CHECKPOINT_SYSTEM_PROMPT, "\n".join([prefix, tail, *prompts]),
            response_model=CheckpointBatchReviewOutput,
            purpose="stage3_checkpoint_batch_recheck" if recheck else "stage3_checkpoint_batch",
            cache_key=cache_key, reasoning_effort=reasoning_effort,
        )

    answers = _batch_answers(calls, batch_request(expected), expected)
    verified = {}
    candidates = {}
    for cid, cp in expected.items():
        if cid not in answers:
            single(cp)
            continue
        answer = answers[cid]
        verified[cid] = _verified_refs(answer, by_key)
        if answer.status == "gap" and answer.evidence_refs and not verified[cid][0]:
            del answers[cid]
            single(cp)
            continue
        if red_pass_recheck and _needs_recheck(cp, answer, verified[cid][1]):
            candidates[cid] = cp

    counters = {}
    unverified = {}
    recheck_fallback_count = 0
    for chunk in batched(candidates.items(), 3):
        if len(chunk) == 1:
            # 计划内的单条余项直接走下方单审，不计为批审失败回退。
            continue
        group = dict(chunk)
        try:
            rows = _batch_answers(calls, batch_request(group, recheck=True), group, recheck=True)
        except ModelError as exc:
            if propagate_recheck_errors and isinstance(exc, ModelTransientError):
                raise
            counters.update(dict.fromkeys(group, exc))
            continue
        for cid, row in list(rows.items()):
            if row.status == "gap" and row.evidence_refs and not _counter_refs(row, by_key):
                unverified[cid] = rows.pop(cid)
        counters.update(rows)
        recheck_fallback_count += len(group) - len(rows)
    for cid, cp in candidates.items():
        if cid not in counters:
            counters[cid] = _single_counter(calls, ModelRequest(
                tenant_id, STAGE3_CHECKPOINT_SYSTEM_PROMPT, prefix + "\n" + _checkpoint_xml(cp, bid_deadline),
                response_model=CheckpointReviewOutput, purpose="stage3_checkpoint",
                cache_key=cache_key, reasoning_effort=reasoning_effort,
            ), propagate_errors=propagate_recheck_errors)
    for cid, answer in answers.items():
        cp = expected[cid]
        findings = _finalize_parsed_checkpoint(
            cp, answer, verified[cid], counters.get(cid), by_key=by_key, switches=switches,
            scan_pages=pages if all_pages is None else all_pages,
        )
        results[str(cp["id"])] = CheckpointReviewResult(
            findings, review_trace=_review_trace(answer, counters.get(cid), unverified.get(cid)),
        )
    return BatchReviewResult(results, calls.cost, len(expected) - len(answers),
                             calls.recheck_batch_calls, recheck_fallback_count)


class BidReviewResult(NamedTuple):
    results_by_cp_id: dict[str, CheckpointReviewResult]
    total_cost_cny: Decimal
    stats: dict[str, int | bool]


def review_bid_checkpoints(
    checkpoints: list[dict], all_pages: list[dict], *, tenant_id, model_client: ModelClient,
    pages_by_cp_id: dict[str, list[dict]] | None = None, full_bid_prefix: bool = True,
    red_batch_size=DEFAULT_RED_BATCH_SIZE, yellow_batch_size=DEFAULT_YELLOW_BATCH_SIZE,
    low_risk_batch_size=DEFAULT_LOW_RISK_BATCH_SIZE, max_cluster_pages=14,
    low_risk_reasoning_effort: str | None = "none", max_workers: int = 3, cache_key: str | None = None,
    bid_deadline: datetime | date | str | None = None, red_pass_recheck: bool = True,
    unreadable_pages: list[int] | None = None, tender_switches: dict | None = None,
    emit_manual: bool = False, should_stop=None, on_cost=None,
) -> BidReviewResult:
    if max_workers < 1:
        raise ValueError("并发数必须为正数")
    _check_stop(should_stop)
    readable = _readable_pages(all_pages)
    if unreadable_pages is None:
        unreadable_pages = [p["page_no"] for p in all_pages if p.get("parse_status", "ok") != "ok"]
    sizes = dict(red_batch_size=red_batch_size, yellow_batch_size=yellow_batch_size,
                 low_risk_batch_size=low_risk_batch_size)
    if full_bid_prefix:
        batches = plan_checkpoint_batches(checkpoints, **sizes)
        if cache_key is None:
            cache_key = build_static_bid_cache_key(tenant_id, readable, tender_switches)
    else:
        batches = plan_page_cluster_batches(
            checkpoints, pages_by_cp_id or {}, max_cluster_pages=max_cluster_pages, **sizes,
        )
    results = {str(cp["id"]): review_single_checkpoint(
        cp, [], tenant_id=tenant_id, model_client=model_client, emit_manual=emit_manual,
    ) for cp in checkpoints if skip_retrieval(cp)}
    stats = dict(batch_count=len(batches), full_bid_prefix=full_bid_prefix, fallback_single_count=0,
                 recheck_batch_calls=0, recheck_fallback_count=0)
    total = Decimal(0)
    lock = Lock()
    abort = Event()

    def stopped():
        return abort.is_set() or (should_stop and should_stop())

    def charge(cost):
        nonlocal total
        with lock:
            total += cost
            if on_cost:
                on_cost(cost)

    def run(batch):
        for attempt in range(2):
            _check_stop(stopped)
            try:
                return review_checkpoint_batch(
                    list(batch.checkpoints), readable if full_bid_prefix else list(batch.pages),
                    tenant_id=tenant_id, model_client=model_client, bid_deadline=bid_deadline,
                    red_pass_recheck=red_pass_recheck, all_pages=readable, unreadable_pages=unreadable_pages,
                    tender_switches=tender_switches, emit_manual=emit_manual, cache_key=cache_key,
                    reasoning_effort=low_risk_reasoning_effort if batch.tier == "low_risk" else None,
                    should_stop=stopped, on_cost=charge, propagate_recheck_errors=attempt == 0,
                )
            except ModelTransientError:
                if attempt:
                    raise
            except ModelPermanentError:
                abort.set()
                raise

    def collect(result):
        results.update(result.results)
        for name in ("fallback_single_count", "recheck_batch_calls", "recheck_fallback_count"):
            stats[name] += getattr(result, name)

    # 先按档位串行预热，再按可用槽位提交，避免永久错误后继续发起整轮请求。
    if batches and (batches[0].tier != "low_risk" or low_risk_reasoning_effort is None):
        collect(run(batches.pop(0)))
    if low_risk_reasoning_effort is not None and sum(b.tier == "low_risk" for b in batches) >= 2:
        first_low = next(i for i, b in enumerate(batches) if b.tier == "low_risk")
        collect(run(batches.pop(first_low)))
    if batches:
        queue = iter(batches)
        pending = set()
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            try:
                while True:
                    while len(pending) < max_workers and not abort.is_set():
                        _check_stop(should_stop)
                        batch = next(queue, None)
                        if batch is None:
                            break
                        pending.add(pool.submit(run, batch))
                    if not pending:
                        break
                    done, pending = wait(pending, return_when=FIRST_COMPLETED)
                    for future in done:
                        try:
                            collect(future.result())
                        except CancelledError:
                            if not abort.is_set():
                                raise
            except BaseException:
                abort.set()
                for future in pending:
                    future.cancel()
                raise
    _check_stop(should_stop)
    return BidReviewResult(results, total, stats)
