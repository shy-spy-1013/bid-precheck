"""要点核查与可复核的证据定位。"""

import hashlib
import json
import logging
import re
import unicodedata
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import ValidationError

from .bm25_retrieval import is_toc_page
from .llm_client import ModelClient, ModelError, ModelOutputError, ModelRequest, wrap_untrusted_document
from .quote_engine import wrap_bid_page
from .stage1_prompts import SourceRefDraft, TenderSwitchesDraft
from .stage3_prompts import (
    STAGE3_CHECKPOINT_SYSTEM_PROMPT, STAGE3_RED_PASS_RECHECK_SYSTEM_PROMPT, CheckpointReviewOutput,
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
    scope = (checkpoint.get("structured_spec_json") or {}).get("scope")
    if scope in ("manual_seal", "platform_external"):
        return scope
    reason = manual_reason(checkpoint.get("summary") or "")
    if reason == _MANUAL_REASONS["manual_seal"]:
        return "manual_seal"
    if reason == _MANUAL_REASONS["platform_external"]:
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
    return scope in ("non_bid_rule", "manual_seal", "platform_external") or bool(manual_reason(checkpoint["summary"]))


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


def _format_bid_overview(pages: list[dict], all_pages: list[dict] | None,
                         unreadable_pages: list[int] | None) -> str:
    def page_nos(numbers: set[int]) -> str:
        return ",".join(map(str, sorted(numbers))) or "none"

    pool = pages if all_pages is None else all_pages
    sent = {p["page_no"] for p in pages}
    scans = {p["page_no"] for p in pool if p.get("parse_route") == "vlm"}
    unreadable = set(unreadable_pages or ())
    readable_count = len(pages) if all_pages is None else len({p["page_no"] for p in pool})
    return (
        f'<bid_overview total_pages="{readable_count + len(unreadable)}" sent_pages="{len(pages)}" '
        f'sent_page_nos="{page_nos(sent)}" readable_scan_pages="{page_nos(scans)}" '
        f'unreadable_pages="{page_nos(unreadable)}" '
        f'readable_scan_titles="{_readable_scan_titles(pool) if scans else "none"}"/>'
    )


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


def review_single_checkpoint(
    checkpoint: dict, pages: list[dict], *, tenant_id, model_client: ModelClient,
    bid_deadline: datetime | date | str | None = None, red_pass_recheck: bool = False,
    all_pages: list[dict] | None = None, unreadable_pages: list[int] | None = None,
    tender_switches: dict | None = None, emit_manual: bool = True,
) -> CheckpointReviewResult:
    summary = checkpoint["summary"]
    spec = checkpoint.get("structured_spec_json") or {}
    scope = spec.get("scope")
    cost = Decimal(0)
    if scope == "non_bid_rule" or (not emit_manual and manual_scope(checkpoint) is not None):
        return CheckpointReviewResult([], cost)
    reason = _MANUAL_REASONS.get(scope) if isinstance(scope, str) and scope else manual_reason(summary)
    refs = []
    level = "need_human"

    def call(request):
        nonlocal cost
        for attempt in range(2):
            try:
                response = model_client.call(request)
            except ModelOutputError as exc:
                cost += exc.cost_cny
                if attempt == 1:
                    exc.cost_cny = cost
                    raise
            else:
                cost += response.usage.cost_cny
                return response.parsed

    if not reason and not pages:
        reason = "未找到相关投标文件页面，请人工核对是否已响应。"
    if not reason:
        attrs = {"severity": checkpoint["severity"]}
        if deadline := _deadline_date(bid_deadline):
            attrs["bid_deadline"] = deadline
        for key in ("condition", "proof_required"):
            if isinstance(spec.get(key), str) and spec[key].strip():
                attrs[key] = spec[key]
        requirement = spec.get("requirement")
        body = requirement if isinstance(requirement, str) and requirement.strip() else summary
        prompt = wrap_untrusted_document(body, tag="checkpoint", attrs=attrs)
        overview = _format_bid_overview(pages, all_pages, unreadable_pages)
        context = [prompt, overview]
        switches = None
        if tender_switches:
            try:
                switches = TenderSwitchesDraft.model_validate(tender_switches)
                context.append(switches.as_xml(compact=True))
            except ValidationError:
                logging.getLogger(__name__).warning("项目总开关格式异常，按未知继续核查")
        request = ModelRequest(
            tenant_id, STAGE3_CHECKPOINT_SYSTEM_PROMPT,
            "\n".join([*context, *map(wrap_bid_page, pages)]),
            response_model=CheckpointReviewOutput, purpose="stage3_checkpoint",
        )
        parsed = call(request)
        by_key = {(str(p["document_id"]), p["page_no"]): p for p in pages}
        refs, has_body_quote = _verified_refs(parsed, by_key)
        inapplicable = "前提不适用" in parsed.diff_reason
        if parsed.status == "pass":
            if (inapplicable and not parsed.evidence_refs
                    and _excluded_by_switch(attrs.get("condition", ""), switches)):
                return CheckpointReviewResult([], cost)
            needs_recheck = checkpoint["severity"] == "red" or (
                checkpoint["severity"] == "yellow" and spec.get("proof_required") == "evidence_doc"
            )
            if not refs:
                low_risk = (checkpoint["severity"] in ("commercial", "format")
                            and (spec.get("proof_required") or "none") == "none")
                if low_risk and (inapplicable or any(
                    (page := by_key.get((str(r.doc_id), r.page))) is not None
                    and not is_toc_page(page["extracted_text"] or "")
                    for r in parsed.evidence_refs
                )):
                    return CheckpointReviewResult([], cost)
                reason = "未能核实投标文件引文，请人工核对原文。"
            elif not has_body_quote:
                reason = "引文只出现在目录中，请人工核对正文是否已响应。"
            elif red_pass_recheck and needs_recheck and not inapplicable:
                try:
                    counter = call(replace(request, system_prompt=STAGE3_RED_PASS_RECHECK_SYSTEM_PROMPT,
                                           purpose="stage3_checkpoint_recheck"))
                except ModelError as exc:
                    logging.getLogger(__name__).warning("反方复核不可用，保留初审结果（%s）", type(exc).__name__)
                else:
                    inapplicable |= "前提不适用" in counter.diff_reason
                    if counter.status == "gap":
                        counter_refs, _ = _verified_refs(counter, by_key)
                        if not counter.evidence_refs or counter_refs:
                            parsed, refs = counter, counter_refs
        if parsed.status == "gap" and parsed.evidence_refs and not refs:
            reason = f"{parsed.diff_reason}（注：引文未能自动核实，请人工核对原文）"
        elif parsed.status != "pass":
            reason = parsed.diff_reason
            if len(refs) < len(parsed.evidence_refs):
                reason += "（注：部分引文未能自动定位，请核对原文）"
            if parsed.status == "gap":
                level = "red" if checkpoint["severity"] == "red" else "yellow"
        # 通过时 reason 为空，待人工时保留原理由。已有明确缺口时不覆盖模型证据。
        if checkpoint["severity"] == "red" and level == "need_human" and not inapplicable:
            conflict = _check_cross_page_numeric_guardrail(body, pages if all_pages is None else all_pages)
            if conflict:
                reason, refs = conflict
                level = "red"
        if not reason:
            return CheckpointReviewResult([], cost)
    finding = FindingDraft(
        "compliance_gap", level, reason, checkpoint["id"], checkpoint["lineage_id"], summary, refs,
        compute_base_fingerprint(checkpoint["content_hash"], refs, "compliance_gap", level),
    )
    return CheckpointReviewResult([finding], cost)
